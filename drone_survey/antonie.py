"""Antonie service client.

**The Antonie API has not been confirmed.** Everything the sync engine needs
is expressed as the ``AntonieClient`` interface below. ``HttpAntonieClient``
maps each operation to a configurable HTTP endpoint; the defaults in
``DEFAULT_ENDPOINTS`` are placeholders to be replaced once the real calls are
known (from Antonie's API docs or the website's network requests).
``FakeAntonieClient`` implements the same contract locally for dry runs and
tests.

Operations the integration needs from Antonie
---------------------------------------------
1. authenticate                         (token header)
2. get_options()                        drop-down values: job numbers, parent
                                        lines, crop types, models
3. find_upload(idempotency_key)         look up an upload created earlier, so a
                                        crash between "create" and "record the
                                        id" never produces a second upload
4. create_upload(payload, key)          the dated upload (mirrors the dialog)
5. list_images(upload_id)               sha256s already attached (dedupe)
6. attach_image(upload_id, path, sha)   add one photo
7. complete_upload(upload_id, count)    "all images received"
8. trigger_model(upload_id, models, key) only if Antonie does not start the
                                        model on completion by itself
9. get_model_status(upload_id, run_id)  queued | running | complete | failed
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Protocol


class AntonieError(Exception):
    """Antonie rejected the request (bad data, auth, server error). Retryable up to a limit."""


class AntonieUnavailable(AntonieError):
    """No connectivity / timeout. Nothing is counted as a failed attempt; retry later."""


class AntonieClient(Protocol):
    auto_model_on_complete: bool

    def get_options(self) -> dict[str, list[str]]: ...
    def find_upload(self, idempotency_key: str) -> str | None: ...
    def create_upload(self, payload: dict, idempotency_key: str) -> str: ...
    def list_images(self, upload_id: str) -> set[str]: ...
    def attach_image(self, upload_id: str, path: Path, sha256: str, meta: dict) -> str: ...
    def complete_upload(self, upload_id: str, image_count: int) -> None: ...
    def trigger_model(self, upload_id: str, models: list[str], idempotency_key: str) -> str: ...
    def get_model_status(self, upload_id: str, run_id: str | None) -> dict: ...


def build_upload_payload(snapshot: dict) -> dict:
    """Translate the stored snapshot into the shape of Antonie's 'New Upload' dialog.

    Job number, Parent line, Crop type and Models are drop-down selections;
    Field ID, Farm and Picture date have no dedicated field so they go into
    More Info rows (Name | Value | Unit).
    """
    return {
        "region": snapshot.get("region"),
        "job_number": snapshot["job_number"],
        "parent_line": snapshot["parent_line"],
        "crop_type": snapshot["crop_type"],
        "models": snapshot["models"],
        "more_info": [
            {"name": "Field ID", "value": snapshot["field_id"], "unit": ""},
            {"name": "Farm", "value": snapshot["farm"], "unit": ""},
            {"name": "Picture date", "value": snapshot["picture_date"], "unit": ""},
            {"name": "Flight ID", "value": snapshot["flight_id"], "unit": ""},
        ],
    }


def validate_against_options(snapshot: dict, options: dict[str, list[str]]) -> list[str]:
    """Return a list of problems where stored values don't match Antonie's drop-downs."""
    problems = []
    for key, label in (("job_number", "Job number"), ("parent_line", "Parent line"), ("crop_type", "Crop type")):
        allowed = options.get(key)
        if allowed is not None and str(snapshot[key]) not in [str(a) for a in allowed]:
            problems.append(f"{label} {snapshot[key]!r} is not an Antonie option")
    allowed_models = options.get("models")
    if allowed_models is not None:
        for m in snapshot["models"]:
            if m not in allowed_models:
                problems.append(f"Model {m!r} is not an Antonie option")
    return problems


# --------------------------------------------------------------------- HTTP

DEFAULT_ENDPOINTS = {
    # PLACEHOLDERS – confirm against the real Antonie API before use.
    "options": "GET /api/upload-options",
    "find_upload": "GET /api/uploads?idempotency_key={key}",
    "create_upload": "POST /api/uploads",
    "list_images": "GET /api/uploads/{upload_id}/images",
    "attach_image": "POST /api/uploads/{upload_id}/images",
    "complete_upload": "POST /api/uploads/{upload_id}/complete",
    "trigger_model": "POST /api/uploads/{upload_id}/runs",
    "model_status": "GET /api/uploads/{upload_id}/runs/{run_id}",
}


class HttpAntonieClient:
    def __init__(self, base_url: str, token: str | None = None, endpoints: dict | None = None,
                 auto_model_on_complete: bool = True, timeout: float = 60, verify: bool | str = True):
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("HttpAntonieClient needs the 'requests' package") from e
        self._requests = requests
        self.base_url = base_url.rstrip("/")
        self.endpoints = {**DEFAULT_ENDPOINTS, **(endpoints or {})}
        self.auto_model_on_complete = auto_model_on_complete
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = verify
        token = token or os.environ.get("ANTONIE_TOKEN")
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def _call(self, name: str, *, json_body=None, files=None, data=None, headers=None, **fmt):
        method, path = self.endpoints[name].split(" ", 1)
        url = self.base_url + path.format(**fmt)
        try:
            r = self.session.request(method, url, json=json_body, files=files, data=data,
                                     headers=headers, timeout=self.timeout)
        except (self._requests.ConnectionError, self._requests.Timeout) as e:
            raise AntonieUnavailable(f"{name}: {e}") from e
        if r.status_code == 404 and name == "find_upload":
            return None
        if r.status_code in (502, 503, 504):
            raise AntonieUnavailable(f"{name}: HTTP {r.status_code}")
        if not r.ok:
            raise AntonieError(f"{name}: HTTP {r.status_code} {r.text[:300]}")
        return r.json() if r.content else {}

    def get_options(self):
        return self._call("options")

    def find_upload(self, idempotency_key):
        body = self._call("find_upload", key=idempotency_key)
        if not body:
            return None
        if isinstance(body, list):
            body = body[0] if body else None
        return str(body["id"]) if body else None

    def create_upload(self, payload, idempotency_key):
        body = self._call("create_upload", json_body={**payload, "idempotency_key": idempotency_key},
                          headers={"Idempotency-Key": idempotency_key})
        return str(body["id"])

    def list_images(self, upload_id):
        body = self._call("list_images", upload_id=upload_id)
        items = body.get("images", body) if isinstance(body, dict) else body
        return {i["sha256"] for i in items if i.get("sha256")}

    def attach_image(self, upload_id, path, sha256, meta):
        with open(path, "rb") as f:
            body = self._call("attach_image", upload_id=upload_id,
                              files={"file": (Path(path).name, f, "application/octet-stream")},
                              data={"sha256": sha256, "metadata": json.dumps(meta)},
                              headers={"Idempotency-Key": f"{upload_id}:{sha256}"})
        return str(body.get("id", sha256))

    def complete_upload(self, upload_id, image_count):
        self._call("complete_upload", upload_id=upload_id, json_body={"image_count": image_count})

    def trigger_model(self, upload_id, models, idempotency_key):
        body = self._call("trigger_model", upload_id=upload_id, json_body={"models": models},
                          headers={"Idempotency-Key": idempotency_key})
        return str(body["id"])

    def get_model_status(self, upload_id, run_id):
        return self._call("model_status", upload_id=upload_id, run_id=run_id or "latest")


# --------------------------------------------------------------------- fake

class FakeAntonieClient:
    """Local stand-in for Antonie. Optionally persisted to a JSON file so a
    CLI dry run behaves consistently across invocations.

    ``offline`` simulates no connectivity; ``fail_attach`` holds filenames
    whose attach should be rejected; ``model_progression`` is the list of
    statuses each status poll walks through.
    """

    def __init__(self, state_path: str | Path | None = None, options: dict | None = None,
                 auto_model_on_complete: bool = True):
        self.state_path = Path(state_path) if state_path else None
        self.auto_model_on_complete = auto_model_on_complete
        self.offline = False
        self.fail_attach: set[str] = set()
        self.offline_after_attaches: int | None = None
        self.model_progression = ["queued", "running", "complete"]
        self.calls: list[str] = []
        self._lock = threading.Lock()
        self.state = {"uploads": {}, "options": options or {}}
        if self.state_path and self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
        if options is not None:
            self.state["options"] = options

    def _save(self):
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self.state, indent=2))

    def _check(self, name):
        self.calls.append(name)
        if self.offline:
            raise AntonieUnavailable(f"{name}: offline")

    def get_options(self):
        self._check("get_options")
        return self.state["options"]

    def find_upload(self, key):
        self._check("find_upload")
        return next((uid for uid, u in self.state["uploads"].items() if u["key"] == key), None)

    def create_upload(self, payload, key):
        self._check("create_upload")
        existing = self.find_upload(key)
        if existing:
            return existing
        uid = f"up_{uuid.uuid4().hex[:10]}"
        self.state["uploads"][uid] = {"key": key, "payload": payload, "images": {}, "complete": False,
                                      "runs": {}}
        self._save()
        return uid

    def list_images(self, upload_id):
        self._check("list_images")
        return set(self.state["uploads"][upload_id]["images"])

    def attach_image(self, upload_id, path, sha256, meta):
        self._check("attach_image")
        if self.offline_after_attaches is not None:
            if self.offline_after_attaches <= 0:
                self.offline = True
                raise AntonieUnavailable("attach_image: connection dropped")
            self.offline_after_attaches -= 1
        if Path(path).name in self.fail_attach:
            raise AntonieError(f"attach_image: rejected {Path(path).name}")
        up = self.state["uploads"][upload_id]
        if up["complete"]:
            raise AntonieError("attach_image: upload already complete")
        up["images"].setdefault(sha256, {"filename": Path(path).name, "meta": meta})
        self._save()
        return f"img_{sha256[:10]}"

    def complete_upload(self, upload_id, image_count):
        self._check("complete_upload")
        up = self.state["uploads"][upload_id]
        if len(up["images"]) != image_count:
            raise AntonieError(f"complete_upload: expected {image_count} images, have {len(up['images'])}")
        if not up["complete"]:
            up["complete"] = True
            if self.auto_model_on_complete:
                up["runs"]["auto"] = {"models": up["payload"]["models"], "step": 0}
        self._save()

    def trigger_model(self, upload_id, models, key):
        self._check("trigger_model")
        up = self.state["uploads"][upload_id]
        for rid, run in up["runs"].items():
            if run.get("key") == key:
                return rid
        rid = f"run_{uuid.uuid4().hex[:8]}"
        up["runs"][rid] = {"models": models, "step": 0, "key": key}
        self._save()
        return rid

    def get_model_status(self, upload_id, run_id):
        self._check("get_model_status")
        runs = self.state["uploads"][upload_id]["runs"]
        rid = run_id or ("auto" if "auto" in runs else None)
        if rid is None or rid not in runs:
            return {"status": "not_started"}
        run = runs[rid]
        status = self.model_progression[min(run["step"], len(self.model_progression) - 1)]
        run["step"] += 1
        self._save()
        out = {"status": status, "run_id": rid, "model_version": "fake-1.0"}
        if status == "complete":
            out["results_ref"] = f"fake://results/{upload_id}/{rid}"
        if status == "failed":
            out["error"] = "simulated model failure"
        return out

    def run_count(self, upload_id: str) -> int:
        return len(self.state["uploads"][upload_id]["runs"])


def client_from_config(cfg: dict) -> AntonieClient:
    a = cfg.get("antonie", {})
    kind = a.get("client", "fake")
    if kind == "fake":
        return FakeAntonieClient(a.get("fake_state", "drone_survey_data/fake_antonie.json"),
                                 options=a.get("fake_options"),
                                 auto_model_on_complete=a.get("auto_model_on_complete", True))
    if kind == "http":
        return HttpAntonieClient(a["base_url"], token=os.environ.get(a.get("token_env", "ANTONIE_TOKEN")),
                                 endpoints=a.get("endpoints"),
                                 auto_model_on_complete=a.get("auto_model_on_complete", True),
                                 timeout=a.get("timeout", 60), verify=a.get("verify", True))
    raise ValueError(f"Unknown antonie.client {kind!r} (use 'fake' or 'http')")
