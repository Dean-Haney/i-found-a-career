"""Have the scheduled AI search write an application package, through the inbox folder it already uses.

Nothing is sent until the user asks for that one job. The app writes package_request.json; the task answers with
YYYY-MM-DD_package_result.json. An answer goes through the same validation as a pasted one before a package is built.
Nothing is submitted. The exact task instruction is in SCORING_HANDOFF.md."""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from .feedback import drive_inbox_path
from .preparation_queue import preparation_prompt, request_preparation, submit_preparation_result
from .storage import now_iso, queue_file, read_json, write_json_atomic

REQUEST_NAME = "package_request.json"
RESULT_GLOB = "*_package_result*.json"
REQUEST_SCHEMA, RESULT_SCHEMA = "ifac.package_request/1", "ifac.package_result/1"
STATE = Path("07_agent_logs") / "package_queue.json"


def _state(root: Path) -> dict:
    path = Path(root) / STATE
    return read_json(path) if path.is_file() else {"jobs": {}, "processed": []}


def inbox_ready(root: Path) -> bool:
    inbox = drive_inbox_path(Path(root))
    return inbox is not None and inbox.is_dir()


def status_of(root: Path, job_id: str) -> dict:
    return _state(root)["jobs"].get(job_id, {})


def _write_request(root: Path, inbox: Path, state: dict) -> int:
    requests = []
    for job_id, entry in state["jobs"].items():
        if entry["status"] != "waiting":
            continue
        try:
            prompt = preparation_prompt(root, job_id)
        except (FileNotFoundError, ValueError):  # built, withdrawn, or superseded by a changed posting
            entry["status"] = "closed"
            continue
        requests.append({"request_id": entry["request_id"], "job_id": job_id, "instructions": prompt})
    temp = inbox / (REQUEST_NAME + ".tmp")
    temp.write_text(json.dumps({"schema": REQUEST_SCHEMA, "written_at": now_iso(), "requests": requests},
                               indent=1, ensure_ascii=False), encoding="utf-8")
    temp.replace(inbox / REQUEST_NAME)
    return len(requests)


def send(root: Path, job: dict, include_cover_letter: bool = True) -> None:
    root = Path(root)
    if not inbox_ready(root):
        raise ValueError("No Google Drive inbox folder is set up. Use copy and paste instead.")
    request_preparation(root, job, include_cover_letter)
    state = _state(root)
    state["jobs"][job["job_id"]] = {"status": "waiting", "request_id": uuid.uuid4().hex[:12], "sent_at": now_iso()}
    _write_request(root, drive_inbox_path(root), state)
    write_json_atomic(root / STATE, state)


def cancel(root: Path, job_id: str) -> None:
    """Retire a request before rebuilding; late answers keep their old request id and are ignored."""
    root = Path(root)
    state = _state(root)
    entry = state["jobs"].get(job_id)
    if not entry:
        return
    entry.update(status="closed", reason="Previous request archived for rebuild.")
    write_json_atomic(root / STATE, state)
    if inbox_ready(root):
        _write_request(root, drive_inbox_path(root), state)


def _import(root: Path, inbox: Path, state: dict) -> dict:
    totals = {"built": 0, "rejected": 0, "ignored": 0}
    for path in sorted(inbox.glob(RESULT_GLOB)):
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError):
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in state["processed"] or not isinstance(data, dict) or data.get("schema") != RESULT_SCHEMA:
            continue
        for item in data.get("results") or []:
            job_id = str(item.get("job_id", "")) if isinstance(item, dict) else ""
            entry = state["jobs"].get(job_id)
            if not entry or entry["status"] != "waiting" or item.get("request_id") != entry["request_id"] or not queue_file(root, job_id):
                totals["ignored"] += 1
                continue
            try:
                submit_preparation_result(root, job_id, json.dumps(item.get("result")))
            except Exception as exc:          # kept for the user to see; asking again sends a new request
                entry.update(status="rejected", reason=str(exc)[:500])
                totals["rejected"] += 1
                continue
            entry["status"] = "built"
            totals["built"] += 1
        state["processed"].append(digest)
    return totals


def sync(root: Path) -> dict:
    root = Path(root)
    if not inbox_ready(root):
        return {"status": "no inbox"}
    state = _state(root)
    if not state["jobs"]:
        return {"status": "nothing requested"}
    inbox = drive_inbox_path(root)
    totals = _import(root, inbox, state)
    totals["waiting"] = _write_request(root, inbox, state)
    write_json_atomic(root / STATE, state)
    return {"status": "ok", **totals}
