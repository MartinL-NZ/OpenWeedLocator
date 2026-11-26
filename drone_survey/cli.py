"""Command line: ``python -m drone_survey <command>``.

Config is a JSON file (``--config``, default ``drone_survey.json`` if it
exists); see ``drone_survey/example_config.json``.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from pathlib import Path

from . import wpml
from .antonie import client_from_config, validate_against_options
from .ingest import ingest_folder
from .store import FieldRecord, Store
from .sync import make_snapshot, retry_flight, sync_all

DEFAULT_CONFIG = {
    "db": "drone_survey_data/drone_survey.db",
    "max_attempts": 5,
    "gap_minutes": 30,
    "settle_seconds": 120,
    "antonie": {"client": "fake", "region": None, "auto_model_on_complete": True},
}


def load_config(path: str | None) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    p = Path(path) if path else Path("drone_survey.json")
    if p.exists():
        user = json.loads(p.read_text())
        cfg.update({k: v for k, v in user.items() if k != "antonie"})
        cfg["antonie"].update(user.get("antonie", {}))
    elif path:
        raise SystemExit(f"Config file {path} not found")
    return cfg


def _models(value: str) -> list[str]:
    return [m.strip() for m in value.replace(";", ",").split(",") if m.strip()]


# ------------------------------------------------------------------ fields

def cmd_fields_add(a, store, cfg):
    store.upsert_field(FieldRecord(a.field_id, a.farm, a.crop_type, a.parent_line, a.job_number, _models(a.models)))
    print(f"Saved field {a.field_id!r} (photo suffix {FieldRecord(a.field_id, '', '', '', '').suffix})")


def cmd_fields_import(a, store, cfg):
    """CSV columns: Field ID, Farm, Crop type, Parent line, Job number, Models"""
    n = 0
    with open(a.csv, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            r = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            store.upsert_field(FieldRecord(
                r["field id"], r["farm"], r["crop type"], r["parent line"], r["job number"],
                _models(r.get("models", "")),
            ))
            n += 1
    print(f"Imported {n} field(s)")


def cmd_fields_list(a, store, cfg):
    for f in store.list_fields():
        print(f"{f.field_id}\t{f.farm}\t{f.crop_type}\t{f.parent_line}\t{f.job_number}\t{', '.join(f.models)}"
              f"\tsuffix={f.suffix}{'' if f.active else '  (inactive)'}")


def cmd_fields_check(a, store, cfg):
    """Check stored values against Antonie's drop-down options."""
    options = client_from_config(cfg).get_options()
    bad = 0
    for f in store.list_fields(active_only=True):
        problems = validate_against_options(
            {"job_number": f.job_number, "parent_line": f.parent_line, "crop_type": f.crop_type,
             "models": f.models}, options)
        for p in problems:
            print(f"{f.field_id}: {p}")
        bad += bool(problems)
    print("All fields match Antonie options" if not bad else f"{bad} field(s) need fixing")
    return 1 if bad else 0


# ----------------------------------------------------------------- mission

def cmd_mission_export(a, store, cfg):
    """Points CSV columns: lon, lat [, order]."""
    pts = []
    with open(a.points, newline="", encoding="utf-8-sig") as fh:
        for i, row in enumerate(csv.DictReader(fh)):
            r = {k.strip().lower(): v for k, v in row.items() if k}
            wp = wpml.Waypoint(float(r["lon"]), float(r["lat"]))
            pts.append((wp, float(r["order"]) if r.get("order") not in (None, "") else i))
    settings = wpml.MissionSettings(
        field_id=a.field_id, aircraft=a.aircraft, height_m=a.height, speed_ms=a.speed,
        gimbal_pitch_deg=a.pitch, take_photos=not a.no_photos, takeoff_security_height_m=a.takeoff_height,
        rth_height_m=a.rth_height, finish_action=a.finish, rc_lost_action=a.rc_lost, turn_mode=a.turn,
    )
    path = wpml.write_kmz(wpml.Mission(settings, wpml.order_by_field(pts)), a.out)
    if store.get_field(a.field_id):
        store.add_mission(a.mission_ref or a.field_id, a.field_id, str(path))
    print(f"Wrote {len(pts)} waypoints to {path}. Validate in DJI Pilot 2 before flight.")


# ---------------------------------------------------------- ingest / sync

def _ingest(a, store, cfg):
    rep = ingest_folder(store, a.folder, field_id=a.field_id, flight_id=getattr(a, "flight_id", None),
                        gap_minutes=cfg["gap_minutes"], settle_seconds=a.settle_seconds
                        if a.settle_seconds is not None else cfg["settle_seconds"])
    print(f"Ingest: {rep.images_added} new image(s), {len(rep.new_flights)} new flight(s), "
          f"{len(rep.unmatched_flights)} unmatched, {rep.duplicates_skipped} duplicate(s) skipped, "
          f"{rep.still_copying} still copying, {rep.late_images} late")
    for fid in rep.unmatched_flights:
        print(f"  HELD FOR REVIEW: {fid} – run 'review assign {fid} \"<Field ID>\"'")
    return rep


def cmd_ingest(a, store, cfg):
    _ingest(a, store, cfg)


def _sync(store, cfg, only=None):
    rep = sync_all(store, client_from_config(cfg), region=cfg["antonie"].get("region"),
                   max_attempts=cfg["max_attempts"], only=only)
    for fid, outcome in rep.flights.items():
        print(f"  {fid}: {outcome}")
    if rep.offline:
        print("Antonie unreachable – images kept locally, will retry on next sync")
    return rep


def cmd_sync(a, store, cfg):
    rep = _sync(store, cfg, a.flight)
    print(f"Sync: {rep.images_sent} image(s) sent")


def cmd_watch(a, store, cfg):
    print(f"Watching {a.folder} every {a.interval}s (Ctrl+C to stop)")
    while True:
        try:
            _ingest(a, store, cfg)
            _sync(store, cfg)
        except Exception as e:  # keep the watcher alive; errors are reported each cycle
            logging.exception("Cycle failed: %s", e)
        time.sleep(a.interval)


def cmd_retry(a, store, cfg):
    n = retry_flight(store, a.flight)
    print(f"Reset {n} image(s) on {a.flight}; run 'sync' to send them")


# ------------------------------------------------------------------ review

def cmd_review_list(a, store, cfg):
    rows = store.flights(match_status="unmatched")
    late = [f for f in store.flights() if any(store.images(f["flight_id"], "late"))]
    blocked = [u for u in store.uploads() if u["transfer_status"] in ("blocked", "failed")]
    failed_models = [u for u in store.uploads() if u["model_status"] == "failed"]
    if not (rows or late or blocked or failed_models):
        print("Nothing needs review")
    for f in rows:
        n = len(store.images(f["flight_id"]))
        print(f"UNMATCHED  {f['flight_id']}  {f['started_at']}  {n} image(s)  {f['source_dir']}")
    for f in late:
        print(f"LATE       {f['flight_id']}  {len(store.images(f['flight_id'], 'late'))} image(s) after completion")
    for u in blocked:
        print(f"{u['transfer_status'].upper():<10} {u['flight_id']}  {u['last_error']}")
    for u in failed_models:
        print(f"MODEL FAIL {u['flight_id']}  {u['last_error']}")


def cmd_review_assign(a, store, cfg):
    fl = store.get_flight(a.flight)
    if fl is None:
        raise SystemExit(f"No flight {a.flight}")
    if fl["match_status"] not in ("unmatched", "rejected"):
        raise SystemExit(f"{a.flight} is already {fl['match_status']} to {fl['field_id']}")
    if not store.get_field(a.field_id):
        raise SystemExit(f"Unknown Field ID {a.field_id!r}")
    store.update_flight(a.flight, field_id=a.field_id, match_status="assigned",
                        mission_ref=store.mission_for_field(a.field_id), match_note=f"assigned by review")
    print(f"Assigned {a.flight} to {a.field_id!r}; it will upload on the next sync")


def cmd_review_reject(a, store, cfg):
    store.update_flight(a.flight, match_status="rejected", match_note=a.reason or "rejected in review")
    print(f"Rejected {a.flight}; it will not be uploaded")


# ------------------------------------------------------------------ status

def cmd_status(a, store, cfg):
    fields = [store.get_field(a.field_id)] if a.field_id else store.list_fields()
    for f in fields:
        if f is None:
            raise SystemExit(f"Unknown Field ID {a.field_id!r}")
        print(f"{f.field_id}  ({f.farm}, {f.crop_type}, job {f.job_number}, line {f.parent_line})")
        flights = store.flights(field_id=f.field_id)
        for i, fl in enumerate(flights):
            last = i == len(flights) - 1
            up = store.get_upload(fl["flight_id"])
            c = store.image_counts(fl["flight_id"])
            total = sum(v for k, v in c.items() if k != "late")
            transfer = up["transfer_status"] if up else "not_started"
            model = up["model_status"] if up else "not_started"
            extra = f", model {up['model_version']}" if up and up["model_version"] else ""
            extra += f", results {up['results_ref']}" if up and up["results_ref"] else ""
            extra += f", {c['late']} late" if c.get("late") else ""
            extra += f"  ! {up['last_error']}" if up and up["last_error"] else ""
            print(f"{'└──' if last else '├──'} {fl['flight_date']}  {fl['flight_id']}  "
                  f"images {c.get('uploaded', 0)}/{total} [{transfer}]  model [{model}]{extra}")
    unmatched = store.flights(match_status="unmatched")
    if unmatched and not a.field_id:
        print(f"\n{len(unmatched)} unmatched flight(s) held for review – run 'review list'")


def cmd_show_upload(a, store, cfg):
    """Print the dated Antonie upload that would be / was sent for a flight."""
    from .antonie import build_upload_payload
    up = store.get_upload(a.flight)
    if up:
        snap = json.loads(up["metadata"])
    else:
        fl = store.get_flight(a.flight)
        if fl is None or not fl["field_id"]:
            raise SystemExit(f"{a.flight} is not linked to a field")
        snap = make_snapshot(store.get_field(fl["field_id"]), fl, cfg["antonie"].get("region"))
    print(json.dumps(build_upload_payload(snap), indent=2))


# -------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="drone_survey", description=__doc__.splitlines()[0])
    p.add_argument("--config")
    p.add_argument("--db", help="override the database path from config")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    fp = sub.add_parser("fields", help="permanent field records").add_subparsers(dest="sub", required=True)
    x = fp.add_parser("add")
    x.add_argument("field_id")
    x.add_argument("--farm", required=True)
    x.add_argument("--crop-type", required=True)
    x.add_argument("--parent-line", required=True)
    x.add_argument("--job-number", required=True)
    x.add_argument("--models", required=True, help="comma-separated")
    x.set_defaults(fn=cmd_fields_add)
    x = fp.add_parser("import")
    x.add_argument("csv")
    x.set_defaults(fn=cmd_fields_import)
    fp.add_parser("list").set_defaults(fn=cmd_fields_list)
    fp.add_parser("check", help="compare against Antonie drop-down options").set_defaults(fn=cmd_fields_check)

    mp = sub.add_parser("mission", help="DJI KMZ export without QGIS").add_subparsers(dest="sub", required=True)
    x = mp.add_parser("export")
    x.add_argument("--points", required=True, help="CSV with lon, lat[, order] in WGS84")
    x.add_argument("--field-id", required=True)
    x.add_argument("--out", required=True)
    x.add_argument("--mission-ref")
    x.add_argument("--aircraft", default="M3E", choices=list(wpml.AIRCRAFT_PRESETS))
    x.add_argument("--height", type=float, default=30)
    x.add_argument("--speed", type=float, default=5)
    x.add_argument("--pitch", type=float, default=-90)
    x.add_argument("--no-photos", action="store_true")
    x.add_argument("--takeoff-height", type=float, default=20)
    x.add_argument("--rth-height", type=float, default=50)
    x.add_argument("--finish", default="Return to home", choices=list(wpml.FINISH_ACTIONS))
    x.add_argument("--rc-lost", default="Return to home", choices=list(wpml.RC_LOST_ACTIONS))
    x.add_argument("--turn", default="Stop at each waypoint", choices=list(wpml.TURN_MODES))
    x.set_defaults(fn=cmd_mission_export)

    for name, fn, h in (("ingest", cmd_ingest, "scan a media folder once"),
                        ("watch", cmd_watch, "ingest + sync repeatedly")):
        x = sub.add_parser(name, help=h)
        x.add_argument("folder")
        x.add_argument("--field-id", help="force all photos to this field (skips suffix matching)")
        x.add_argument("--settle-seconds", type=float)
        if name == "ingest":
            x.add_argument("--flight-id", help="use this DJI flight/task ID instead of a generated one")
        else:
            x.add_argument("--interval", type=float, default=300)
        x.set_defaults(fn=fn)

    x = sub.add_parser("sync", help="upload pending flights and poll model status")
    x.add_argument("--flight")
    x.set_defaults(fn=cmd_sync)
    x = sub.add_parser("retry", help="re-queue rejected images of a flight")
    x.add_argument("flight")
    x.set_defaults(fn=cmd_retry)
    x = sub.add_parser("status", help="field → flight tree with transfer and model status")
    x.add_argument("--field-id")
    x.set_defaults(fn=cmd_status)
    x = sub.add_parser("show-upload", help="print the dated upload payload for a flight")
    x.add_argument("flight")
    x.set_defaults(fn=cmd_show_upload)

    rp = sub.add_parser("review", help="unmatched / blocked / late items").add_subparsers(dest="sub", required=True)
    rp.add_parser("list").set_defaults(fn=cmd_review_list)
    x = rp.add_parser("assign")
    x.add_argument("flight")
    x.add_argument("field_id")
    x.set_defaults(fn=cmd_review_assign)
    x = rp.add_parser("reject")
    x.add_argument("flight")
    x.add_argument("--reason")
    x.set_defaults(fn=cmd_review_reject)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    cfg = load_config(a.config)
    store = Store(a.db or cfg["db"])
    try:
        return a.fn(a, store, cfg) or 0
    except (ValueError, KeyError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        store.close()
