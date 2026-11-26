# drone_survey: DJI mission → Antonie image upload

This package covers the workflow from QGIS mission planning, through DJI image capture, to dated
Antonie uploads and model runs.

```
FIELD   (permanent Field ID, e.g. "Bejo Field Reference 247604 - NZ")
  └── FLIGHT  (one flight of the saved mission: own flight ID + date)
        ├── IMAGES  (SHA-256 keyed, never counted twice)
        └── UPLOAD  (dated Antonie upload: frozen metadata snapshot,
                     transfer status, model status, model version, results ref)
```

| Stage | Module | Status |
|---|---|---|
| Mission export (QGIS → KMZ) | `wpml.py`, `qgis/export_dji_wpml_mission.py` | built |
| Field records + Field ID ↔ photo suffix | `store.py`, `fieldid.py` | built |
| Flight linking and review queue | `ingest.py` | built |
| Dated upload, image attach, completion, model status | `sync.py` | built |
| Antonie API calls | `antonie.py` | **interface built, real endpoints unconfirmed** |
| Cloud → controller mission transfer | – | not built (needs DJI Cloud API / FlightHub) |

## Quick start (with the fake Antonie)

```bash
cp drone_survey/example_config.json drone_survey.json
python -m drone_survey fields import drone_survey/example_fields.csv
python -m drone_survey fields check             # values match Antonie drop-downs?
python -m drone_survey ingest /media/DJI_SD/DCIM
python -m drone_survey sync                     # create uploads, attach images, complete, poll model
python -m drone_survey status                   # field → flight tree
python -m drone_survey review list              # unmatched / blocked / late / failed model runs
```

To ingest and sync automatically on the PC that the controller or SD card syncs to after landing,
run `python -m drone_survey watch <media folder> --interval 300`.

## 1. Mission creation

**In QGIS:** open Processing Toolbox → Scripts → *Add Script to Toolbox…* and choose
`qgis/export_dji_wpml_mission.py`. If QGIS can't import the package, set `DRONE_SURVEY_PATH` to
the OpenWeedLocator folder. The tool:

- uses an existing point layer (at least two points) and does not generate a grid;
- orders the points **along a route line** (one line feature, start→end or reversed) or **by a
  numeric field**;
- has presets for the Mavic 3 Enterprise, Thermal and Multispectral, or takes custom drone and
  payload enum values;
- sets height above take-off, speed, gimbal angle, safe take-off height, RTH height,
  mission-end action, signal-loss behaviour, and stop-at-point or smooth-through waypoints;
- writes a gimbal-rotate action and a take-photo action at each waypoint, with the suffix
  `Bejo_Field_Reference_247604_-_NZ_0001`, `_0002`, and so on;
- writes `wpmz/template.kml` and `wpmz/waylines.wpml` into the KMZ.

**Without QGIS:** `python -m drone_survey mission export --points pts.csv --field-id "…" --out
m.kmz` (the CSV has `lon,lat[,order]` columns in WGS84).

Always validate the mission in DJI Pilot 2 before flight. Check aircraft compatibility, sequence,
heights and camera actions. The enum values and WPML layout follow DJI's WPML 1.0.2 spec but
haven't been tested on an aircraft here.

## 2. Linking photos to a field

- A photo is linked **only** through the Field ID suffix in its filename, or through an
  explicit `ingest --field-id`. Matching uses the longest delimited suffix, so `FIELD-1` never
  claims `FIELD-12` photos. Two Field IDs that would give the same suffix are rejected when the
  field is saved.
- Photos are grouped into flights per folder and field, and a new flight starts after a gap
  longer than `gap_minutes` (default 30). This keeps two flights on the same day separate.
- If DJI provides a flight or task ID (for example from FlightHub or the Cloud API), pass it with
  `ingest --flight-id`. Otherwise the ID is `<start time>_<suffix>_<hash>`, which stays the same
  on every re-scan.
- Files modified within the last `settle_seconds` are skipped because they are still copying.

## 3. Exception handling

| Situation | Behaviour |
|---|---|
| No connectivity | Sync stops and everything stays pending. It doesn't count as a failed attempt. The next sync resumes. |
| Field ID can't be matched | The flight is held as `unmatched` and never uploaded. Use `review assign <flight> "<Field ID>"` or `review reject`. |
| Stored values don't match Antonie options | The upload is `blocked` with the reason shown. Fix the field record and the next sync re-validates. |
| Transfer interrupted | Resumes the same remote upload. `list_images` is checked first, so no image is sent twice. |
| Crash after the remote upload was created | `find_upload(idempotency_key)` finds it, so a second upload is never created. |
| Image rejected | Retried up to `max_attempts`, then the upload is `failed`. Run `retry <flight>` after fixing. |
| Photos arrive after completion | Held as `late` and listed in `review list`. The completed upload isn't reopened. |
| Model fails | `model_status = failed` with the error shown in `status` and `review list`. |

The model only starts once the upload is complete, never at landing or when the first image
arrives. The model is triggered at most once per flight. If Antonie starts models itself on
completion, set `auto_model_on_complete: true`. Otherwise the explicit trigger uses the
idempotency key `model:<flight>`.

The metadata snapshot (job number, parent line, crop type, models, Field ID, farm, picture date)
is frozen once the remote upload is created. Later edits to the field record don't change
earlier uploads.

## 4. Connecting the real Antonie API

`antonie.py` lists the nine operations the integration needs. To go live:

1. Confirm each call from Antonie's API docs, or from the browser network tab while making an
   upload by hand.
2. Set `"client": "http"`, `base_url`, and the `endpoints` map in `drone_survey.json`. Change
   `HttpAntonieClient` if the request or response shapes differ.
3. Put the token in the `ANTONIE_TOKEN` environment variable, not in the config file.
4. Run `fields check` to confirm stored values match the live drop-downs.

Open questions for Antonie:
- How does authentication work?
- Is there an idempotency key, or a way to search uploads by a More Info value?
- Can an image be attached by multipart upload, or does it go through a signed storage URL?
- Is there an explicit "upload complete" call?
- Does the model start by itself on completion?
- How are model run status and results exposed?

## Tests

```bash
python -m pytest tests/test_drone_survey.py
```
