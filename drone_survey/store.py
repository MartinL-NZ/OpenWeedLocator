"""SQLite store for fields, saved missions, flights, images and dated uploads.

Hierarchy (one-to-many all the way down)::

    field (permanent Field ID)
      └── flight (one execution of the saved mission, own flight_id + date)
            ├── images (sha256-keyed, so one photo can never be counted twice)
            └── upload (the dated Antonie upload for that flight:
                        frozen metadata snapshot, transfer status, model status)
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .fieldid import to_suffix

SCHEMA = """
CREATE TABLE IF NOT EXISTS fields (
    field_id     TEXT PRIMARY KEY,
    suffix       TEXT NOT NULL UNIQUE,
    farm         TEXT NOT NULL,
    crop_type    TEXT NOT NULL,
    parent_line  TEXT NOT NULL,
    job_number   TEXT NOT NULL,
    models       TEXT NOT NULL,          -- JSON list
    active       INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS missions (
    mission_ref  TEXT PRIMARY KEY,
    field_id     TEXT NOT NULL REFERENCES fields(field_id),
    kmz_path     TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS flights (
    flight_id    TEXT PRIMARY KEY,
    field_id     TEXT REFERENCES fields(field_id),   -- NULL while unmatched
    mission_ref  TEXT,
    source_dir   TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    ended_at     TEXT NOT NULL,
    flight_date  TEXT NOT NULL,                       -- YYYY-MM-DD (local capture date)
    match_status TEXT NOT NULL,                       -- matched | unmatched | assigned | rejected
    match_note   TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    sha256          TEXT PRIMARY KEY,
    flight_id       TEXT NOT NULL REFERENCES flights(flight_id),
    path            TEXT NOT NULL,
    filename        TEXT NOT NULL,
    size            INTEGER NOT NULL,
    captured_at     TEXT,
    lat             REAL,
    lon             REAL,
    abs_alt         REAL,
    rel_alt         REAL,
    transfer_status TEXT NOT NULL DEFAULT 'pending',  -- pending | uploaded | failed | late
    remote_image_id TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS images_flight ON images(flight_id);
CREATE TABLE IF NOT EXISTS uploads (
    flight_id        TEXT PRIMARY KEY REFERENCES flights(flight_id),
    field_id         TEXT NOT NULL REFERENCES fields(field_id),
    idempotency_key  TEXT NOT NULL UNIQUE,
    remote_upload_id TEXT,
    metadata         TEXT NOT NULL,         -- JSON snapshot used for this dated upload
    transfer_status  TEXT NOT NULL,         -- not_started | in_progress | complete | blocked | failed
    completed_at     TEXT,
    model_status     TEXT NOT NULL,         -- not_started | queued | running | complete | failed
    model_run_id     TEXT,
    model_version    TEXT,
    results_ref      TEXT,
    last_error       TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
"""

MODEL_TERMINAL = {"complete", "failed"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FieldRecord:
    field_id: str
    farm: str
    crop_type: str
    parent_line: str
    job_number: str
    models: list[str] = field(default_factory=list)
    active: bool = True

    @property
    def suffix(self) -> str:
        return to_suffix(self.field_id)


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.conn:
            yield self.conn

    # ------------------------------------------------------------ fields
    def upsert_field(self, f: FieldRecord) -> None:
        if not f.models:
            raise ValueError(f"Field {f.field_id!r} needs at least one model")
        clash = self.conn.execute(
            "SELECT field_id FROM fields WHERE suffix = ? AND field_id != ?", (f.suffix, f.field_id)
        ).fetchone()
        if clash:
            raise ValueError(
                f"Field ID {f.field_id!r} produces the same photo suffix as {clash['field_id']!r}; "
                "photos could not be told apart"
            )
        ts = now_iso()
        with self.tx() as c:
            c.execute(
                """INSERT INTO fields (field_id, suffix, farm, crop_type, parent_line, job_number,
                                       models, active, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(field_id) DO UPDATE SET
                     farm=excluded.farm, crop_type=excluded.crop_type,
                     parent_line=excluded.parent_line, job_number=excluded.job_number,
                     models=excluded.models, active=excluded.active, updated_at=excluded.updated_at""",
                (f.field_id, f.suffix, f.farm, f.crop_type, f.parent_line, f.job_number,
                 json.dumps(f.models), int(f.active), ts, ts),
            )

    def get_field(self, field_id: str) -> FieldRecord | None:
        r = self.conn.execute("SELECT * FROM fields WHERE field_id = ?", (field_id,)).fetchone()
        return _field(r) if r else None

    def list_fields(self, active_only: bool = False) -> list[FieldRecord]:
        q = "SELECT * FROM fields" + (" WHERE active = 1" if active_only else "") + " ORDER BY field_id"
        return [_field(r) for r in self.conn.execute(q)]

    def suffix_map(self) -> dict[str, str]:
        """suffix -> field_id for active fields."""
        return {r["suffix"]: r["field_id"] for r in self.conn.execute("SELECT suffix, field_id FROM fields WHERE active = 1")}

    # ---------------------------------------------------------- missions
    def add_mission(self, mission_ref: str, field_id: str, kmz_path: str | None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO missions (mission_ref, field_id, kmz_path, created_at) VALUES (?,?,?,?)",
                (mission_ref, field_id, kmz_path, now_iso()),
            )

    def mission_for_field(self, field_id: str) -> str | None:
        r = self.conn.execute(
            "SELECT mission_ref FROM missions WHERE field_id = ? ORDER BY created_at DESC LIMIT 1", (field_id,)
        ).fetchone()
        return r["mission_ref"] if r else None

    # ----------------------------------------------------------- flights
    def get_flight(self, flight_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM flights WHERE flight_id = ?", (flight_id,)).fetchone()

    def flights(self, field_id: str | None = None, match_status: str | None = None) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM flights WHERE 1=1", []
        if field_id:
            q += " AND field_id = ?"
            args.append(field_id)
        if match_status:
            q += " AND match_status = ?"
            args.append(match_status)
        return list(self.conn.execute(q + " ORDER BY started_at", args))

    def insert_flight(self, **kw) -> None:
        kw.setdefault("created_at", now_iso())
        cols = ", ".join(kw)
        with self.tx() as c:
            c.execute(f"INSERT INTO flights ({cols}) VALUES ({', '.join('?' * len(kw))})", tuple(kw.values()))

    def update_flight(self, flight_id: str, **kw) -> None:
        sets = ", ".join(f"{k} = ?" for k in kw)
        with self.tx() as c:
            c.execute(f"UPDATE flights SET {sets} WHERE flight_id = ?", (*kw.values(), flight_id))

    def extend_flight_window(self, flight_id: str, started_at: str, ended_at: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE flights SET started_at = MIN(started_at, ?), ended_at = MAX(ended_at, ?) WHERE flight_id = ?",
                (started_at, ended_at, flight_id),
            )

    # ------------------------------------------------------------ images
    def image_exists(self, sha256: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM images WHERE sha256 = ?", (sha256,)).fetchone()

    def known_paths(self) -> dict[str, tuple[int, str]]:
        """path -> (size, sha256): lets re-scans skip hashing unchanged files."""
        return {r["path"]: (r["size"], r["sha256"]) for r in self.conn.execute("SELECT path, size, sha256 FROM images")}

    def insert_image(self, **kw) -> None:
        cols = ", ".join(kw)
        with self.tx() as c:
            c.execute(f"INSERT INTO images ({cols}) VALUES ({', '.join('?' * len(kw))})", tuple(kw.values()))

    def images(self, flight_id: str, status: str | None = None) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM images WHERE flight_id = ?", [flight_id]
        if status:
            q += " AND transfer_status = ?"
            args.append(status)
        return list(self.conn.execute(q + " ORDER BY captured_at, filename", args))

    def update_image(self, sha256: str, **kw) -> None:
        sets = ", ".join(f"{k} = ?" for k in kw)
        with self.tx() as c:
            c.execute(f"UPDATE images SET {sets} WHERE sha256 = ?", (*kw.values(), sha256))

    def image_counts(self, flight_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT transfer_status, COUNT(*) n FROM images WHERE flight_id = ? GROUP BY transfer_status", (flight_id,)
        )
        return {r["transfer_status"]: r["n"] for r in rows}

    # ----------------------------------------------------------- uploads
    def get_upload(self, flight_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM uploads WHERE flight_id = ?", (flight_id,)).fetchone()

    def create_upload(self, flight_id: str, field_id: str, metadata: dict) -> sqlite3.Row:
        """Create the local dated-upload record once; later calls return the existing row unchanged."""
        ts = now_iso()
        with self.tx() as c:
            c.execute(
                """INSERT OR IGNORE INTO uploads (flight_id, field_id, idempotency_key, metadata,
                       transfer_status, model_status, created_at, updated_at)
                   VALUES (?,?,?,?, 'not_started', 'not_started', ?, ?)""",
                (flight_id, field_id, f"flight:{flight_id}", json.dumps(metadata), ts, ts),
            )
        return self.get_upload(flight_id)

    def update_upload(self, flight_id: str, **kw) -> None:
        kw["updated_at"] = now_iso()
        sets = ", ".join(f"{k} = ?" for k in kw)
        with self.tx() as c:
            c.execute(f"UPDATE uploads SET {sets} WHERE flight_id = ?", (*kw.values(), flight_id))

    def uploads(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM uploads ORDER BY created_at"))


def _field(r: sqlite3.Row) -> FieldRecord:
    return FieldRecord(
        field_id=r["field_id"], farm=r["farm"], crop_type=r["crop_type"], parent_line=r["parent_line"],
        job_number=r["job_number"], models=json.loads(r["models"]), active=bool(r["active"]),
    )
