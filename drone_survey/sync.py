"""Push flights to Antonie as dated uploads and follow model processing.

Each flight goes through::

    held_for_review  (unmatched – never uploaded)
    not_started -> blocked        (stored values don't match Antonie options)
                -> in_progress    (remote upload exists, images being attached)
                -> complete       (every image attached, upload marked complete)
                -> failed         (an image was rejected max_attempts times)

and, separately, model_status: not_started -> queued -> running -> complete|failed.

Safety properties
-----------------
* One remote upload per flight: the idempotency key ``flight:<id>`` is
  looked up with ``find_upload`` before ``create_upload``, so a crash after
  creating it remotely but before saving the id locally does not duplicate it.
* No duplicate images: images are keyed by SHA-256 and ``list_images`` is
  checked before attaching, so an interrupted transfer resumes where it was.
* One model run: completion happens once; an explicit trigger (only when
  Antonie doesn't auto-start on completion) uses key ``model:<id>`` and is
  recorded before polling.
* Offline is not failure: ``AntonieUnavailable`` stops the run, leaves
  everything pending and does not count an attempt.
* The metadata snapshot is frozen when the dated upload is first created, so
  later edits to the field record don't rewrite history.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .antonie import AntonieClient, AntonieError, AntonieUnavailable, build_upload_payload, validate_against_options
from .store import MODEL_TERMINAL, FieldRecord, Store, now_iso

log = logging.getLogger(__name__)

MODEL_STATUS_MAP = {
    "not_started": "not_started", "pending": "queued", "queued": "queued",
    "running": "running", "processing": "running", "in_progress": "running",
    "complete": "complete", "completed": "complete", "succeeded": "complete", "done": "complete",
    "failed": "failed", "error": "failed",
}


@dataclass
class SyncReport:
    offline: bool = False
    flights: dict[str, str] = field(default_factory=dict)  # flight_id -> outcome
    images_sent: int = 0


def make_snapshot(f: FieldRecord, flight, region: str | None) -> dict:
    d = date.fromisoformat(flight["flight_date"])
    return {
        "field_id": f.field_id,
        "farm": f.farm,
        "crop_type": f.crop_type,
        "parent_line": f.parent_line,
        "job_number": f.job_number,
        "models": list(f.models),
        "picture_date": d.strftime("%d/%m/%Y"),
        "flight_id": flight["flight_id"],
        "flight_date": flight["flight_date"],
        "mission_ref": flight["mission_ref"],
        "region": region,
    }


def _image_meta(img) -> dict:
    return {k: img[k] for k in ("captured_at", "lat", "lon", "abs_alt", "rel_alt")}


def sync_flight(store: Store, client: AntonieClient, flight_id: str, *,
                region: str | None = None, max_attempts: int = 5, report: SyncReport | None = None) -> str:
    """Advance one flight as far as possible. Raises ``AntonieUnavailable`` when offline."""
    report = report or SyncReport()
    fl = store.get_flight(flight_id)
    if fl is None:
        raise KeyError(flight_id)
    if fl["match_status"] not in ("matched", "assigned"):
        return "held_for_review" if fl["match_status"] == "unmatched" else fl["match_status"]

    up = store.get_upload(flight_id)
    if up is None:
        f = store.get_field(fl["field_id"])
        up = store.create_upload(flight_id, f.field_id, make_snapshot(f, fl, region))
    snap = json.loads(up["metadata"])

    if up["transfer_status"] not in ("complete", "failed"):
        images = [i for i in store.images(flight_id) if i["transfer_status"] != "late"]
        if not images:
            return "no_images"

        if up["remote_upload_id"] is None:
            # Nothing sent yet: pick up corrections made to the field record
            # (e.g. after a 'blocked' result). Frozen from here on.
            f = store.get_field(fl["field_id"])
            snap = make_snapshot(f, fl, region)
            store.update_upload(flight_id, metadata=json.dumps(snap))
            problems = validate_against_options(snap, client.get_options())
            if problems:
                store.update_upload(flight_id, transfer_status="blocked", last_error="; ".join(problems))
                log.error("Flight %s blocked: %s", flight_id, "; ".join(problems))
                return "blocked"
            remote = client.find_upload(up["idempotency_key"]) or client.create_upload(
                build_upload_payload(snap), up["idempotency_key"])
            store.update_upload(flight_id, remote_upload_id=remote, transfer_status="in_progress", last_error=None)
            up = store.get_upload(flight_id)
        remote = up["remote_upload_id"]

        present = client.list_images(remote)
        for img in images:
            if img["transfer_status"] == "uploaded":
                continue
            if img["transfer_status"] == "failed" and img["attempts"] >= max_attempts:
                continue
            if img["sha256"] in present:
                store.update_image(img["sha256"], transfer_status="uploaded", last_error=None)
                continue
            if not Path(img["path"]).exists():
                store.update_image(img["sha256"], transfer_status="failed", attempts=max_attempts,
                                   last_error="file no longer on disk")
                continue
            try:
                rid = client.attach_image(remote, Path(img["path"]), img["sha256"], _image_meta(img))
            except AntonieUnavailable as e:
                store.update_image(img["sha256"], last_error=str(e))
                raise
            except AntonieError as e:
                n = img["attempts"] + 1
                store.update_image(img["sha256"], attempts=n, last_error=str(e),
                                   transfer_status="failed" if n >= max_attempts else "pending")
                log.warning("Flight %s: %s rejected (%d/%d): %s", flight_id, img["filename"], n, max_attempts, e)
                continue
            store.update_image(img["sha256"], transfer_status="uploaded", remote_image_id=rid, last_error=None)
            report.images_sent += 1

        counts = store.image_counts(flight_id)
        total = sum(n for s, n in counts.items() if s != "late")
        if counts.get("uploaded", 0) == total:
            client.complete_upload(remote, total)
            store.update_upload(flight_id, transfer_status="complete", completed_at=now_iso(), last_error=None)
            log.info("Flight %s: upload %s complete (%d images)", flight_id, remote, total)
        else:
            stuck = [i for i in store.images(flight_id, "failed") if i["attempts"] >= max_attempts]
            if stuck:
                store.update_upload(flight_id, transfer_status="failed",
                                    last_error=f"{len(stuck)} image(s) rejected {max_attempts} times; "
                                               "fix and run 'retry'")
                return "transfer_failed"
            return "in_progress"
        up = store.get_upload(flight_id)

    if up["transfer_status"] == "failed":
        return "transfer_failed"

    # ---- model processing (only after the upload is complete)
    if up["model_status"] in MODEL_TERMINAL:
        return f"model_{up['model_status']}"
    run_id = up["model_run_id"]
    if not client.auto_model_on_complete and run_id is None:
        run_id = client.trigger_model(up["remote_upload_id"], snap["models"], f"model:{flight_id}")
        store.update_upload(flight_id, model_run_id=run_id, model_status="queued")
    st = client.get_model_status(up["remote_upload_id"], run_id)
    status = MODEL_STATUS_MAP.get(str(st.get("status", "")).lower(), up["model_status"])
    store.update_upload(
        flight_id,
        model_status=status,
        model_run_id=st.get("run_id") or run_id,
        model_version=st.get("model_version") or up["model_version"],
        results_ref=st.get("results_ref") or up["results_ref"],
        last_error=st.get("error"),
    )
    return f"model_{status}"


def sync_all(store: Store, client: AntonieClient, *, region: str | None = None, max_attempts: int = 5,
             only: str | None = None) -> SyncReport:
    report = SyncReport()
    flights = [store.get_flight(only)] if only else store.flights()
    for fl in flights:
        if fl is None:
            raise KeyError(only)
        try:
            report.flights[fl["flight_id"]] = sync_flight(
                store, client, fl["flight_id"], region=region, max_attempts=max_attempts, report=report)
        except AntonieUnavailable as e:
            log.warning("Antonie unreachable (%s); images kept for later upload", e)
            report.offline = True
            report.flights[fl["flight_id"]] = "offline"
            break
        except AntonieError as e:
            store.update_upload(fl["flight_id"], last_error=str(e))
            report.flights[fl["flight_id"]] = f"error: {e}"
    return report


def retry_flight(store: Store, flight_id: str) -> int:
    """Reset rejected images (and a blocked/failed upload) so the next sync tries again.

    Photos held as ``late`` (arrived after completion) are not touched: they
    need a decision on whether Antonie should reopen or get a new upload.
    """
    n = 0
    for img in store.images(flight_id, "failed"):
        store.update_image(img["sha256"], transfer_status="pending", attempts=0, last_error=None)
        n += 1
    up = store.get_upload(flight_id)
    if up and up["transfer_status"] in ("failed", "blocked"):
        store.update_upload(flight_id, transfer_status="in_progress" if up["remote_upload_id"] else "not_started",
                            last_error=None)
    return n
