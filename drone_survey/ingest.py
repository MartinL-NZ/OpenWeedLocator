"""Scan DJI media, group photos into flights and link each flight to a Field ID.

Rules
-----
* A photo is linked to a field only by the Field ID suffix in its filename
  (written by the mission's photo actions) or an explicit ``--field-id``.
  Nothing is guessed: photos with no known suffix become an *unmatched*
  flight that is held for review and never uploaded until assigned.
* Photos are grouped per source folder and Field ID, then split wherever
  there is a gap longer than ``gap_minutes`` – so two flights of the same
  field on the same day become two flights.
* Images are keyed by SHA-256: re-scanning, or copying the same card twice,
  never adds a photo twice.
* Files modified within ``settle_seconds`` are skipped (still being copied).
* Photos that arrive for a flight whose upload is already complete are kept
  as ``late`` and flagged rather than silently reopening the upload.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from .fieldid import find_suffix_in_filename
from .imagemeta import IMAGE_EXTS, ImageMeta, read_image, sha256_file
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class IngestReport:
    new_flights: list[str] = field(default_factory=list)
    extended_flights: list[str] = field(default_factory=list)
    unmatched_flights: list[str] = field(default_factory=list)
    images_added: int = 0
    duplicates_skipped: int = 0
    still_copying: int = 0
    late_images: int = 0


def _iter_images(root: Path):
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.name.startswith("."):
            yield p


def _split_by_gap(images: list[ImageMeta], gap: timedelta) -> list[list[ImageMeta]]:
    images = sorted(images, key=lambda m: (m.captured_at, m.path.name))
    groups: list[list[ImageMeta]] = []
    for m in images:
        if groups and m.captured_at - groups[-1][-1].captured_at <= gap:
            groups[-1].append(m)
        else:
            groups.append([m])
    return groups


def ingest_folder(
    store: Store,
    root: str | Path,
    *,
    field_id: str | None = None,
    flight_id: str | None = None,
    gap_minutes: float = 30,
    settle_seconds: float = 120,
) -> IngestReport:
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"{root} is not a folder")
    if field_id and not store.get_field(field_id):
        raise ValueError(f"Unknown Field ID {field_id!r}; create the field record first")

    report = IngestReport()
    suffixes = store.suffix_map()
    known = store.known_paths()
    gap = timedelta(minutes=gap_minutes)
    cutoff = time.time() - settle_seconds

    buckets: dict[tuple[str, str | None], list[ImageMeta]] = {}
    for p in _iter_images(root):
        st = p.stat()
        if st.st_mtime > cutoff:
            report.still_copying += 1
            continue
        prev = known.get(str(p))
        if prev and prev[0] == st.st_size:
            continue  # already ingested, unchanged
        sha = sha256_file(p)
        if store.image_exists(sha):
            report.duplicates_skipped += 1
            continue
        fid = field_id
        if fid is None:
            sfx = find_suffix_in_filename(p.name, list(suffixes))
            fid = suffixes.get(sfx) if sfx else None
        buckets.setdefault((str(p.parent), fid), []).append(read_image(p, sha))

    groups = [(src, fid, g) for (src, fid), imgs in buckets.items() for g in _split_by_gap(imgs, gap)]
    if flight_id and len(groups) > 1:
        raise ValueError(
            f"--flight-id given but the photos form {len(groups)} flights; ingest one flight's folder at a time"
        )

    for src, fid, imgs in groups:
        start, end = imgs[0].captured_at, imgs[-1].captured_at
        fl = _find_existing_flight(store, src, fid, start, end, gap) if not flight_id else store.get_flight(flight_id)
        late = False
        if fl is None:
            sfx = next((s for s, f in suffixes.items() if f == fid), None) if fid else None
            fl_id = flight_id or f"{start:%Y%m%dT%H%M%S}_{sfx or 'UNMATCHED'}_{imgs[0].sha256[:8]}"
            store.insert_flight(
                flight_id=fl_id,
                field_id=fid,
                mission_ref=store.mission_for_field(fid) if fid else None,
                source_dir=src,
                started_at=start.isoformat(),
                ended_at=end.isoformat(),
                flight_date=start.date().isoformat(),
                match_status="matched" if fid else "unmatched",
                match_note=None if fid else "No known Field ID suffix in photo filenames",
            )
            (report.new_flights if fid else report.unmatched_flights).append(fl_id)
            log.info("New flight %s (%s) with %d photos", fl_id, fid or "UNMATCHED", len(imgs))
        else:
            fl_id = fl["flight_id"]
            store.extend_flight_window(fl_id, start.isoformat(), end.isoformat())
            up = store.get_upload(fl_id)
            late = bool(up and up["transfer_status"] == "complete")
            if fl_id not in report.extended_flights:
                report.extended_flights.append(fl_id)

        for m in imgs:
            store.insert_image(
                sha256=m.sha256, flight_id=fl_id, path=str(m.path), filename=m.path.name, size=m.size,
                captured_at=m.captured_at.isoformat() if m.captured_at else None,
                lat=m.lat, lon=m.lon, abs_alt=m.abs_alt, rel_alt=m.rel_alt,
                transfer_status="late" if late else "pending",
            )
            report.images_added += 1
            report.late_images += int(late)
        if late:
            store.update_flight(fl_id, match_note=f"{len(imgs)} photo(s) arrived after the upload was completed")
            log.warning("Flight %s: %d photos arrived after upload completion; held as 'late'", fl_id, len(imgs))
    return report


def _find_existing_flight(store: Store, src: str, fid: str | None, start, end, gap):
    from datetime import datetime

    for fl in store.flights():
        if fl["source_dir"] != src or fl["field_id"] != fid:
            continue
        if fl["match_status"] == "rejected":
            continue
        f_start = datetime.fromisoformat(fl["started_at"])
        f_end = datetime.fromisoformat(fl["ended_at"])
        if start <= f_end + gap and end >= f_start - gap:
            return fl
    return None
