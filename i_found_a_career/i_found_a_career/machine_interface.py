"""Thinking Cap machine interface (protocol 1).

Thinking Cap runs:  python -m i_found_a_career.machine_interface --root <root>
  stdin  (JSON): {"protocol": 1, "action": ..., "job_id": ..., "dry_run": bool, "payload": {...}}
  stdout (JSON): {"protocol": 1, "ok": bool, "status": "done" | "needs_ai" | "failed",
                  "result": {...}, "ai_request": {"purpose", "prompt"} | null, "cost_usd": 0.0, "error": ""}

This module never calls an AI provider. For score and prepare it hands back a prompt (status
"needs_ai"); Thinking Cap's AI gateway answers, and the call is repeated with payload.ai_response,
which goes through the existing validators. Nothing is submitted, sent or published here.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path

from .storage import QUEUE_STATES, application_folder_name, now_iso, queue_file, read_json, write_json_atomic

PROTOCOL = 1
ACTIONS = ("health", "ingest", "score", "prepare", "release_application", "record_outcome")
REQUIRED_FOR_HEALTH = (
    "00_profile/verified_experience.json",
    "config/agent_config.json",
    "config/pre_application_scoring_rubric.txt",
)


def _response(status: str, result: dict | None = None, ai_request: dict | None = None, error: str = "") -> dict:
    return {"protocol": PROTOCOL, "ok": status != "failed", "status": status, "result": result or {},
            "ai_request": ai_request, "cost_usd": 0.0, "error": error}


def _failed(message: str) -> dict:
    return _response("failed", error=message)


def _queue_ids(root: Path) -> set[str]:
    ids: set[str] = set()
    for state in QUEUE_STATES:
        folder = root / "03_job_queue" / state
        if folder.is_dir():
            ids.update(path.stem for path in folder.glob("*.json"))
    return ids


def _load_job(root: Path, job_id: str | None) -> tuple[Path, dict] | None:
    if not job_id:
        return None
    source = queue_file(root, job_id)
    return (source, read_json(source)) if source else None


def _health(root: Path) -> dict:
    """Read-only. Creates nothing."""
    missing = [name for name in REQUIRED_FOR_HEALTH if not (root / name).exists()]
    counts = {state: len(list((root / "03_job_queue" / state).glob("*.json")))
              for state in sorted(QUEUE_STATES) if (root / "03_job_queue" / state).is_dir()}
    last_import_path = root / "07_agent_logs" / "latest_inbox_import.json"
    last_import = read_json(last_import_path) if last_import_path.exists() else None
    return _response("done", {"healthy": not missing, "profile_ready": "00_profile/verified_experience.json" not in missing,
                              "missing": missing, "queue_counts": counts, "last_inbox_import": last_import,
                              "root": str(root)})


def _ingest(root: Path) -> dict:
    from .inbox import process_inbox

    before = _queue_ids(root)
    with contextlib.redirect_stdout(io.StringIO()):  # initialize() prints; stdout must stay pure JSON
        totals = process_inbox(root)
    new_ids = sorted(_queue_ids(root) - before)
    result = {**totals, "job_ids": new_ids}
    if totals["status"] != "success":
        return _response("failed", result, error=f"inbox import reported {totals['status']}; {totals['files_rejected']} file(s) rejected")
    return _response("done", result)


def _score(root: Path, job_id: str | None, ai_response: str | None) -> dict:
    from .pre_application_scoring import save_pre_application_match, scoring_prompt, scoring_required

    found = _load_job(root, job_id)
    if not found:
        return _failed(f"unknown job id: {job_id}")
    _, job = found
    from .job_snapshot import score_is_stale
    if not scoring_required(job) and not score_is_stale(root, job):
        match = job["pre_application_match"]
        return _response("done", {"job_id": job_id, "preserved": True, "score": match["score"],
                                  "recommendation": match["recommendation"]})
    if ai_response is None:
        return _response("needs_ai", {"job_id": job_id}, {"purpose": "score", "prompt": scoring_prompt(root, job)})
    match = save_pre_application_match(root, job_id, ai_response)
    return _response("done", {"job_id": job_id, "preserved": False, "score": match["score"],
                              "recommendation": match["recommendation"]})


def _prepare(root: Path, job_id: str | None, ai_response: str | None) -> dict:
    from .preparation_queue import preparation_prompt, request_preparation, submit_preparation_result

    found = _load_job(root, job_id)
    if not found:
        return _failed(f"unknown job id: {job_id}")
    _, job = found
    folder = root / "APPLIED" / application_folder_name(job)
    if (folder / "preparation_result.json").exists():
        return _response("done", {"job_id": job_id, "application_folder": str(folder), "already_prepared": True})
    if ai_response is None:
        with contextlib.redirect_stdout(io.StringIO()):
            request_preparation(root, job, False)
        return _response("needs_ai", {"job_id": job_id}, {"purpose": "prepare", "prompt": preparation_prompt(root, job_id)})
    folder = submit_preparation_result(root, job_id, ai_response)
    return _response("done", {"job_id": job_id, "application_folder": str(folder), "already_prepared": False})


def _release_application(root: Path, job_id: str | None, dry_run: bool) -> dict:
    """Runs only after the user's approval. Nothing is sent: I Found a Career has no submit path, the user submits by hand."""
    found = _load_job(root, job_id)
    if not found:
        return _failed(f"unknown job id: {job_id}")
    folder = root / "APPLIED" / application_folder_name(found[1])
    if not (folder / "preparation_result.json").exists():
        return _failed("no prepared application package exists for this job")
    return _response("done", {"job_id": job_id, "released_for_manual_submission": True, "submitted": False,
                              "status": "DRY_RUN_NOT_SUBMITTED" if dry_run else "APPROVED_FOR_MANUAL_SUBMISSION",
                              "application_folder": str(folder)})


def _record_outcome(root: Path, job_id: str | None, dry_run: bool) -> dict:
    found = _load_job(root, job_id)
    if not found:
        return _failed(f"unknown job id: {job_id}")
    job = found[1]
    folder = root / "APPLIED" / application_folder_name(job)
    outcome = {
        "job_id": job_id, "recorded_at": now_iso(), "title": job.get("title", ""), "company": job.get("company", ""),
        "score": (job.get("pre_application_match") or {}).get("score"), "submitted": False, "contacted": False,
        "dry_run": dry_run, "status": "DRY_RUN_NOT_SUBMITTED" if dry_run else "APPROVED_FOR_MANUAL_SUBMISSION",
        "application_folder": str(folder) if folder.exists() else "",
    }
    path = root / "06_outcomes" / f"{job_id}.json"
    write_json_atomic(path, outcome)
    return _response("done", {"job_id": job_id, "outcome_file": str(path), "status": outcome["status"]})


def handle(request: dict, root: Path) -> dict:
    """Pure function of (request, root); the command-line wrapper only adds JSON in and out."""
    if request.get("protocol") != PROTOCOL:
        return _failed(f"unsupported protocol: {request.get('protocol')!r}")
    action = request.get("action")
    job_id = request.get("job_id")
    dry_run = bool(request.get("dry_run"))
    ai_response = (request.get("payload") or {}).get("ai_response")
    try:
        if action == "health":
            return _health(root)
        if action == "ingest":
            return _ingest(root)
        if action == "score":
            return _score(root, job_id, ai_response)
        if action == "prepare":
            return _prepare(root, job_id, ai_response)
        if action == "release_application":
            return _release_application(root, job_id, dry_run)
        if action == "record_outcome":
            return _record_outcome(root, job_id, dry_run)
        return _failed(f"unknown action: {action!r}")
    except Exception as exc:  # report, never crash the caller
        return _failed(f"{type(exc).__name__}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="i_found_a_career.machine_interface")
    parser.add_argument("--root", required=True)
    args = parser.parse_args()
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps(_failed(f"invalid request JSON: {exc}")))
        return 0
    print(json.dumps(handle(request, Path(args.root).resolve()), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
