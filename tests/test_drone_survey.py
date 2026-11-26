"""Tests for the DJI mission -> Antonie upload workflow (drone_survey)."""

import io
import json
import os
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta

import pytest
from PIL import Image

from drone_survey import wpml
from drone_survey.antonie import FakeAntonieClient, build_upload_payload
from drone_survey.cli import main as cli_main
from drone_survey.fieldid import find_suffix_in_filename, photo_suffix, to_suffix
from drone_survey.imagemeta import read_image
from drone_survey.ingest import ingest_folder
from drone_survey.store import FieldRecord, Store
from drone_survey.sync import retry_flight, sync_all, sync_flight

pytestmark = pytest.mark.unit

BEJO = "Bejo Field Reference 247604 - NZ"
OPTIONS = {"job_number": ["26137", "26138"], "parent_line": ["A12", "B14"],
           "crop_type": ["Carrot", "Beet"], "models": ["Crop model"]}
NS = {"kml": wpml.KML_NS, "wpml": wpml.WPML_NS}


# ----------------------------------------------------------------- helpers

def _rational_dms(v):
    v = abs(v)
    d = int(v)
    m = int((v - d) * 60)
    s = (v - d - m / 60) * 3600
    return (d, m, round(s, 4))


def make_photo(path, when: datetime, lat=-43.5, lon=172.6, rel_alt=30.0, old=True):
    im = Image.new("RGB", (8, 8), (int(when.second * 4) % 255, 120, 30))
    exif = Image.Exif()
    exif.get_ifd(0x8769)[36867] = when.strftime("%Y:%m:%d %H:%M:%S")
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2] = ("S" if lat < 0 else "N"), _rational_dms(lat)
    gps[3], gps[4] = ("W" if lon < 0 else "E"), _rational_dms(lon)
    gps[5], gps[6] = 0, 52.0
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif)
    xmp = (f'<x:xmpmeta><rdf:Description drone-dji:RelativeAltitude="+{rel_alt}" '
           f'drone-dji:AbsoluteAltitude="+82.5"/></x:xmpmeta>').encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue() + xmp)
    if old:
        t = time.time() - 3600
        os.utime(path, (t, t))
    return path


def dji_name(when, field_id, seq):
    return f"DJI_{when:%Y%m%d%H%M%S}_{seq:04d}_V_{photo_suffix(field_id, seq)}.JPG"


def make_flight(folder, start, field_id=BEJO, n=3, spacing_s=10):
    paths = []
    for i in range(n):
        t = start + timedelta(seconds=i * spacing_s)
        paths.append(make_photo(folder / dji_name(t, field_id, i + 1), t))
    return paths


@pytest.fixture
def store():
    s = Store(":memory:")
    s.upsert_field(FieldRecord(BEJO, "Hewson", "Carrot", "A12", "26137", ["Crop model"]))
    s.upsert_field(FieldRecord("HEWSON-C26-02", "Hewson", "Carrot", "B14", "26138", ["Crop model"]))
    yield s
    s.close()


@pytest.fixture
def client():
    return FakeAntonieClient(options=OPTIONS)


def ingest(store, folder, **kw):
    kw.setdefault("settle_seconds", 0)
    return ingest_folder(store, folder, **kw)


# ------------------------------------------------------------------ fieldid

def test_suffix_is_filename_safe():
    assert to_suffix(BEJO) == "Bejo_Field_Reference_247604_-_NZ"
    assert photo_suffix(BEJO, 1) == "Bejo_Field_Reference_247604_-_NZ_0001"
    with pytest.raises(ValueError):
        to_suffix("  ***  ")


def test_suffix_longest_match_and_delimited():
    known = ["FIELD-1", "FIELD-12"]
    assert find_suffix_in_filename("DJI_20261020_0001_V_FIELD-12_0001.JPG", known) == "FIELD-12"
    assert find_suffix_in_filename("DJI_20261020_0001_V_FIELD-1_0001.JPG", known) == "FIELD-1"
    assert find_suffix_in_filename("DJI_20261020_0001_FIELD-123_0001.JPG", known) is None
    assert find_suffix_in_filename("DJI_0001.JPG", known) is None


def test_suffix_collision_rejected(store):
    with pytest.raises(ValueError, match="same photo suffix"):
        store.upsert_field(FieldRecord("Bejo Field Reference 247604 - NZ!", "x", "Carrot", "A12", "1", ["m"]))


# --------------------------------------------------------------------- wpml

def _mission(**kw):
    s = wpml.MissionSettings(field_id=BEJO, **kw)
    return wpml.Mission(s, [wpml.Waypoint(172.6, -43.5), wpml.Waypoint(172.601, -43.5005),
                            wpml.Waypoint(172.602, -43.501)])


def test_kmz_structure_and_photo_suffixes(tmp_path):
    path = wpml.write_kmz(_mission(aircraft="M3M", height_m=40), tmp_path / "m")
    assert path.suffix == ".kmz"
    with zipfile.ZipFile(path) as z:
        assert set(z.namelist()) == {"wpmz/template.kml", "wpmz/waylines.wpml"}
        wl = ET.fromstring(z.read("wpmz/waylines.wpml"))
        ET.fromstring(z.read("wpmz/template.kml"))
    assert wl.find(".//wpml:droneSubEnumValue", NS).text == "2"
    assert wl.find(".//wpml:payloadEnumValue", NS).text == "68"
    assert wl.find(".//wpml:executeHeightMode", NS).text == "relativeToStartPoint"
    marks = wl.findall(".//kml:Placemark", NS)
    assert [m.find("wpml:executeHeight", NS).text for m in marks] == ["40"] * 3
    suffixes = [e.text for e in wl.findall(".//wpml:fileSuffix", NS)]
    assert suffixes == [photo_suffix(BEJO, i) for i in (1, 2, 3)]
    funcs = [e.text for e in marks[0].findall(".//wpml:actionActuatorFunc", NS)]
    assert funcs == ["gimbalRotate", "takePhoto"]


def test_kmz_without_photos_and_validation(tmp_path):
    path = wpml.write_kmz(_mission(take_photos=False), tmp_path / "np.kmz")
    with zipfile.ZipFile(path) as z:
        assert b"takePhoto" not in z.read("wpmz/waylines.wpml")
    with pytest.raises(ValueError, match="two waypoints"):
        wpml.write_kmz(wpml.Mission(wpml.MissionSettings(BEJO), [wpml.Waypoint(1, 1)]), tmp_path / "x.kmz")
    with pytest.raises(ValueError, match="Height"):
        wpml.write_kmz(_mission(height_m=1), tmp_path / "x.kmz")
    with pytest.raises(ValueError, match="Custom aircraft"):
        wpml.write_kmz(_mission(aircraft="custom"), tmp_path / "x.kmz")


def test_order_along_line_and_reverse():
    line = [(0, 0), (100, 0), (100, 100)]  # an L-shaped route
    a, b, c = wpml.Waypoint(100, 80), wpml.Waypoint(10, 2), wpml.Waypoint(95, -3)
    assert wpml.order_along_line([a, b, c], line) == [b, c, a]
    assert wpml.order_along_line([a, b, c], line, reverse=True) == [a, c, b]


def test_order_by_field():
    a, b = wpml.Waypoint(0, 0), wpml.Waypoint(1, 1)
    assert wpml.order_by_field([(a, 2), (b, 1)]) == [b, a]


# --------------------------------------------------------------- imagemeta

def test_read_image_metadata(tmp_path):
    t = datetime(2026, 10, 20, 10, 15, 0)
    m = read_image(make_photo(tmp_path / "a.jpg", t, lat=-43.5, lon=172.6, rel_alt=30.0))
    assert m.captured_at == t
    assert m.lat == pytest.approx(-43.5, abs=1e-4)
    assert m.lon == pytest.approx(172.6, abs=1e-4)
    assert m.rel_alt == 30.0 and m.abs_alt == 82.5


# ------------------------------------------------------------------ ingest

def test_ingest_groups_flights_by_gap_and_field(store, tmp_path):
    card = tmp_path / "DCIM"
    make_flight(card, datetime(2026, 10, 20, 9, 0))
    make_flight(card, datetime(2026, 10, 20, 14, 0))       # same field, same day, later flight
    make_flight(card, datetime(2026, 10, 20, 9, 30), field_id="HEWSON-C26-02", n=2)
    rep = ingest(store, card)
    assert len(rep.new_flights) == 3 and rep.images_added == 8
    bejo = store.flights(field_id=BEJO)
    assert [f["flight_date"] for f in bejo] == ["2026-10-20", "2026-10-20"]
    assert bejo[0]["flight_id"] != bejo[1]["flight_id"]


def test_ingest_is_idempotent_and_skips_duplicates(store, tmp_path):
    paths = make_flight(tmp_path / "card", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "card")
    rep = ingest(store, tmp_path / "card")
    assert rep.images_added == 0
    copy = tmp_path / "copy" / paths[0].name
    copy.parent.mkdir()
    copy.write_bytes(paths[0].read_bytes())
    rep = ingest(store, tmp_path / "copy")
    assert rep.duplicates_skipped == 1 and rep.images_added == 0


def test_ingest_skips_files_still_copying(store, tmp_path):
    make_photo(tmp_path / "c" / dji_name(datetime(2026, 10, 20), BEJO, 1), datetime(2026, 10, 20), old=False)
    rep = ingest_folder(store, tmp_path / "c", settle_seconds=120)
    assert rep.still_copying == 1 and rep.images_added == 0


def test_unmatched_held_then_assigned(store, client, tmp_path):
    make_photo(tmp_path / "c" / "DJI_0001.JPG", datetime(2026, 10, 20, 9))
    rep = ingest(store, tmp_path / "c")
    fid = rep.unmatched_flights[0]
    assert sync_all(store, client).flights[fid] == "held_for_review"
    assert client.state["uploads"] == {}
    store.update_flight(fid, field_id=BEJO, match_status="assigned")
    assert sync_flight(store, client, fid) == "model_queued"


def test_late_images_not_added_to_completed_upload(store, client, tmp_path):
    start = datetime(2026, 10, 20, 9, 0)
    make_flight(tmp_path / "c", start)
    ingest(store, tmp_path / "c")
    sync_all(store, client)
    make_photo(tmp_path / "c" / dji_name(start + timedelta(minutes=1), BEJO, 9), start + timedelta(minutes=1))
    rep = ingest(store, tmp_path / "c")
    assert rep.late_images == 1
    sync_all(store, client)
    (uid,) = client.state["uploads"]
    assert len(client.state["uploads"][uid]["images"]) == 3


# -------------------------------------------------------------------- sync

def test_happy_path_one_upload_one_model_run(store, client, tmp_path):
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    (fl,) = store.flights()
    assert sync_flight(store, client, fl["flight_id"], region="NZ") == "model_queued"
    up = store.get_upload(fl["flight_id"])
    assert up["transfer_status"] == "complete"
    remote = client.state["uploads"][up["remote_upload_id"]]
    assert remote["complete"] and len(remote["images"]) == 3
    more = {r["name"]: r["value"] for r in remote["payload"]["more_info"]}
    assert more == {"Field ID": BEJO, "Farm": "Hewson", "Picture date": "20/10/2026",
                    "Flight ID": fl["flight_id"]}
    assert remote["payload"]["job_number"] == "26137" and remote["payload"]["models"] == ["Crop model"]
    assert sync_flight(store, client, fl["flight_id"]) == "model_running"
    assert sync_flight(store, client, fl["flight_id"]) == "model_complete"
    up = store.get_upload(fl["flight_id"])
    assert up["model_version"] == "fake-1.0" and up["results_ref"].startswith("fake://")
    calls_before = len(client.calls)
    assert sync_flight(store, client, fl["flight_id"]) == "model_complete"
    assert len(client.calls) == calls_before  # terminal: nothing more sent
    assert client.run_count(up["remote_upload_id"]) == 1


def test_offline_then_resume_without_duplicates(store, client, tmp_path):
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0), n=5)
    ingest(store, tmp_path / "c")
    client.offline = True
    rep = sync_all(store, client)
    assert rep.offline and store.uploads()[0]["remote_upload_id"] is None

    client.offline = False
    client.offline_after_attaches = 2  # connection drops mid-transfer
    rep = sync_all(store, client)
    assert rep.offline
    (fid,) = rep.flights
    assert store.image_counts(fid) == {"uploaded": 2, "pending": 3}
    assert all(i["attempts"] == 0 for i in store.images(fid))  # offline is not a failed attempt

    client.offline = False
    client.offline_after_attaches = None
    sync_all(store, client)
    assert len(client.state["uploads"]) == 1
    (remote,) = client.state["uploads"].values()
    assert len(remote["images"]) == 5 and remote["complete"]


def test_crash_after_remote_create_does_not_duplicate(store, client, tmp_path):
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    (fl,) = store.flights()
    sync_flight(store, client, fl["flight_id"])
    # Simulate losing the local record of the remote id and image status.
    store.update_upload(fl["flight_id"], remote_upload_id=None, transfer_status="not_started",
                        model_status="not_started")
    for i in store.images(fl["flight_id"]):
        store.update_image(i["sha256"], transfer_status="pending")
    client.state["uploads"][next(iter(client.state["uploads"]))]["complete"] = False
    sync_flight(store, client, fl["flight_id"])
    assert len(client.state["uploads"]) == 1
    assert "attach_image" not in client.calls[-6:]  # all found via list_images


def test_blocked_on_option_mismatch_then_fixed(store, client, tmp_path):
    store.upsert_field(FieldRecord(BEJO, "Hewson", "Carrot", "A99", "26137", ["Crop model"]))
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    (fl,) = store.flights()
    assert sync_flight(store, client, fl["flight_id"]) == "blocked"
    assert "Parent line 'A99'" in store.get_upload(fl["flight_id"])["last_error"]
    assert client.state["uploads"] == {}
    store.upsert_field(FieldRecord(BEJO, "Hewson", "Carrot", "A12", "26137", ["Crop model"]))
    assert sync_flight(store, client, fl["flight_id"]) == "model_queued"


def test_snapshot_frozen_after_upload_created(store, client, tmp_path):
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    sync_all(store, client)
    store.upsert_field(FieldRecord(BEJO, "Hewson", "Carrot", "B14", "26138", ["Crop model"]))
    (up,) = store.uploads()
    assert json.loads(up["metadata"])["parent_line"] == "A12"


def test_rejected_image_fails_then_retry(store, client, tmp_path):
    paths = make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    (fl,) = store.flights()
    client.fail_attach = {paths[1].name}
    outcomes = [sync_flight(store, client, fl["flight_id"], max_attempts=2) for _ in range(2)]
    assert outcomes == ["in_progress", "transfer_failed"]
    assert store.get_upload(fl["flight_id"])["transfer_status"] == "failed"
    assert sync_flight(store, client, fl["flight_id"], max_attempts=2) == "transfer_failed"
    client.fail_attach = set()
    assert retry_flight(store, fl["flight_id"]) == 1
    assert sync_flight(store, client, fl["flight_id"], max_attempts=2) == "model_queued"


def test_explicit_trigger_runs_model_once(store, tmp_path):
    client = FakeAntonieClient(options=OPTIONS, auto_model_on_complete=False)
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    (fl,) = store.flights()
    for _ in range(4):
        sync_flight(store, client, fl["flight_id"])
    up = store.get_upload(fl["flight_id"])
    assert up["model_status"] == "complete"
    assert client.calls.count("trigger_model") == 1
    assert client.run_count(up["remote_upload_id"]) == 1


def test_model_failure_is_visible(store, client, tmp_path):
    client.model_progression = ["queued", "failed"]
    make_flight(tmp_path / "c", datetime(2026, 10, 20, 9, 0))
    ingest(store, tmp_path / "c")
    for _ in range(3):
        sync_all(store, client)
    (up,) = store.uploads()
    assert up["transfer_status"] == "complete" and up["model_status"] == "failed"
    assert up["last_error"] == "simulated model failure"


def test_payload_shape():
    p = build_upload_payload({"field_id": BEJO, "farm": "Hewson", "crop_type": "Carrot", "parent_line": "A12",
                              "job_number": "26137", "models": ["Crop model"], "picture_date": "20/10/2026",
                              "flight_id": "f1", "region": "NZ"})
    assert [r["name"] for r in p["more_info"]] == ["Field ID", "Farm", "Picture date", "Flight ID"]


# --------------------------------------------------------------------- cli

def test_cli_end_to_end(tmp_path, capsys):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({
        "db": str(tmp_path / "db.sqlite"), "settle_seconds": 0,
        "antonie": {"client": "fake", "fake_state": str(tmp_path / "fake.json"), "fake_options": OPTIONS},
    }))
    run = lambda *a: cli_main(["--config", str(cfg), *a])  # noqa: E731
    csv_path = os.path.join(os.path.dirname(__file__), "..", "drone_survey", "example_fields.csv")
    assert run("fields", "import", csv_path) == 0
    pts = tmp_path / "pts.csv"
    pts.write_text("lon,lat,order\n172.601,-43.5,2\n172.6,-43.5,1\n")
    assert run("mission", "export", "--points", str(pts), "--field-id", BEJO, "--out", str(tmp_path / "m.kmz")) == 0
    make_flight(tmp_path / "card", datetime(2026, 10, 20, 9, 0))
    make_photo(tmp_path / "card" / "DJI_9999.JPG", datetime(2026, 10, 20, 9, 1))
    assert run("ingest", str(tmp_path / "card")) == 0
    assert run("sync") == 0
    assert run("sync") == 0
    assert run("status") == 0
    assert run("review", "list") == 0
    out = capsys.readouterr().out
    assert "HELD FOR REVIEW" in out and "UNMATCHED" in out
    assert "images 3/3 [complete]  model [running]" in out
    assert BEJO in out
