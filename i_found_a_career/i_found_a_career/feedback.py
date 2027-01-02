"""Discovery feedback: tell the scheduled morning search what this app already holds.

The search runs in ChatGPT and cannot see the queue, so it kept returning jobs already closed, passed or applied to.
This module writes ONE small shared file, discovery_feedback.json, into the established Google Drive inbox.

Contents (no résumé facts, no contact details, no posting text): job id, company, title, requisition, canonical URL,
first/last seen, the app's WORKFLOW status, and the posting's AVAILABILITY as separate evidence.
Workflow status is the user's decision. It is never evidence that a posting closed; availability carries its own dated evidence.

Integration is only real when the producer reads the file. The producer echoes the file's `generated_at` in its shortlist
(`search_report.feedback_generated_at`); `consumption_status` compares that echo with what was actually written here.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import geo
from .search_settings import settings_for
from .storage import QUEUE_STATES, now_iso, read_json, write_json_atomic

FEEDBACK_NAME = "discovery_feedback.json"
FEEDBACK_TMP = FEEDBACK_NAME + ".tmp"
SCHEMA_VERSION = 1
STATUS_PATH = Path("07_agent_logs") / "discovery_feedback_status.json"
LOG_PATH = Path("07_agent_logs") / "discovery_feedback_log.jsonl"
REPORT_PATH = Path("07_agent_logs") / "latest_search_report.json"

# queue state -> is it a decision the user made?
_USER_DECISIONS = {"saved", "passed", "never", "closed", "archived"}


def drive_inbox_path(root: Path) -> Path | None:
    configured = os.environ.get("IFAC_GOOGLE_DRIVE_INBOX", "")
    if not configured:
        config_path = root / "config" / "agent_config.json"
        if config_path.exists():
            try:
                configured = str(read_json(config_path).get("google_drive_inbox") or "")
            except Exception:
                configured = ""
    return Path(configured) if configured else None


def _availability(root: Path, job: dict, now: datetime) -> dict[str, Any]:
    """Posting availability as its own evidence, never inferred from workflow status."""
    from .deadline import evaluate
    record = job.get("availability") or None
    view = evaluate(record, now)
    out: dict[str, Any] = {"state": view["state"], "label": view.get("label", ""), "deadline_date": "",
                           "evidence_source": "", "evidence_checked_at": "", "evidence": ""}
    if record:
        out["deadline_date"] = record.get("deadline_date", "") if record.get("kind") in ("deadline", "ambiguous") else ""
        if record.get("kind") in ("closed", "deadline", "reopened", "ambiguous", "open_until_filled"):
            out["evidence_source"] = record.get("source", "")
            out["evidence_checked_at"] = record.get("checked_at", "")
            out["evidence"] = (record.get("evidence") or "")[:160]
        if record.get("fetch_error"):
            out["last_fetch_failed_at"] = record.get("fetch_checked_at", "")
        if record.get("previous_closure"):
            out["reopened_after_closure"] = True
    if job.get("closed_indicator") and job.get("closed_detected_at"):
        out["closed_indicator_at"] = job["closed_detected_at"]
    return out


def _entry(root: Path, job: dict, state: str, now: datetime) -> dict[str, Any]:
    from .inbox import canonical_url
    from .progress import job_progress
    detail = state
    if state in ("apply", "new", "reconsider"):
        detail = job_progress(root, job, state)["badge"].lower()      # new / viewed / building / built / applied / reconsider
    by_user = state in _USER_DECISIONS or detail == "applied"
    return {
        "job_id": job.get("job_id", ""), "company": job.get("company", ""), "title": job.get("title", ""),
        "requisition": job.get("requisition", ""), "url": canonical_url(job.get("source_url", "")),
        "first_seen": job.get("first_seen") or (job.get("created_at") or "")[:10], "last_seen": job.get("last_seen", ""),
        "times_seen": int(job.get("times_seen", 1) or 1),
        "workflow_status": detail, "queue_folder": state,
        "user_decision": by_user, "user_decision_at": (job.get("decision_at") or "") if by_user else "",
        "availability": _availability(root, job, now),
    }


def build(root: Path, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    jobs = []
    for state in QUEUE_STATES:
        for path in sorted((root / "03_job_queue" / state).glob("*.json")):
            try:
                job = read_json(path)
                if job.get("source_url"):
                    jobs.append(_entry(root, job, state, now))
            except Exception:
                continue
    jobs.sort(key=lambda e: (e["first_seen"], e["job_id"]), reverse=True)
    counts: dict[str, int] = {}
    for entry in jobs:
        counts[entry["workflow_status"]] = counts.get(entry["workflow_status"], 0) + 1
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "purpose": ("Jobs I FOUND A CAREER already holds. Do not return these as new discoveries. "
                    "workflow_status is the user's decision, not proof that a posting closed; availability is separate dated evidence."),
        "job_count": len(jobs), "status_counts": counts, "jobs": jobs,
        "search_preferences": search_preferences(root),
    }


def search_preferences(root: Path) -> dict:
    """The confirmed search area, for the scheduled search. {} when none is confirmed."""
    area = geo.saved(root)
    if not area:
        return {}
    settings = settings_for(root)
    path = Path(root) / "00_profile" / "work_preferences.json"
    goals = (read_json(path) if path.is_file() else {}).get("target_roles") or []
    return {"career_goals": goals, "home_zip": area["zip"], "home_state": settings.home_state, "radius_miles_straight_line": area["miles"],
            "also_include": list(area.get("include_areas") or []), "onsite_or_hybrid": settings.allow_local,
            "remote": settings.allow_remote, "would_relocate": settings.relocate,
            "other_countries_permitted": list(area.get("other_countries") or []), "confirmed_at": area.get("confirmed_at", "")}


def _signature(document: dict) -> str:
    """Hash of everything except the timestamp, so an unchanged queue does not rewrite the shared file."""
    body = {k: v for k, v in document.items() if k != "generated_at"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def write(root: Path, *, force: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """Write the feedback file to the Drive inbox atomically (temp file, then replace). Never raises.

    Rewrites only when the content changed (or the file is missing, or force). Returns a status dict, also saved locally."""
    now = now or datetime.now(timezone.utc)
    status: dict[str, Any] = {"checked_at": now_iso(), "written": False, "path": "", "error": "", "reason": ""}
    previous: dict[str, Any] = {}
    try:
        inbox = drive_inbox_path(root)
        if inbox is None:
            status["reason"] = "no Google Drive inbox configured"
            return status
        if not inbox.is_dir():
            status["reason"] = "Google Drive inbox is unavailable"
            status["error"] = f"not a folder: {inbox}"
            return status
        target = inbox / FEEDBACK_NAME
        status["path"] = str(target)
        document = build(root, now)
        signature = _signature(document)
        status_file = root / STATUS_PATH
        if status_file.exists():
            previous = read_json(status_file)
        if not force and target.exists() and previous.get("signature") == signature:
            status.update(reason="unchanged", signature=signature, generated_at=previous.get("generated_at", ""),
                          job_count=document["job_count"])
            return status
        temp = inbox / FEEDBACK_TMP
        temp.write_text(json.dumps(document, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, target)
        status.update(written=True, reason="content changed" if previous else "first write", signature=signature,
                      generated_at=document["generated_at"], job_count=document["job_count"])
        with open(root / LOG_PATH, "a", encoding="utf-8") as log:
            log.write(json.dumps({"generated_at": document["generated_at"], "signature": signature, "jobs": document["job_count"]}) + "\n")
    except Exception as exc:
        status["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            if status["reason"] == "no Google Drive inbox configured":
                return status               # nothing to report and no reason to touch the disk on every request
            saved = dict(status)
            saved["written_at"] = status["checked_at"] if status["written"] else previous.get("written_at", "")
            if not status["written"] and not status["error"] and previous.get("signature"):
                saved.setdefault("signature", previous["signature"])
            write_json_atomic(root / STATUS_PATH, saved)
        except Exception:
            pass
    return status


def logged_generations(root: Path) -> list[str]:
    path = root / LOG_PATH
    if not path.exists():
        return []
    values = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            values.append(json.loads(line)["generated_at"])
        except Exception:
            continue
    return values


def consumption_status(root: Path, report: dict | None, now: datetime | None = None) -> dict[str, str]:
    """Did the producer actually use the file we wrote? Judged only from what it echoes back, checked against our own write log.

    verified: it echoed a generated_at that this app really wrote (and the file was current when it ran)
    stale: it read an older version than the one current at the time
    unrecognized: it claims to have read the file but the echo matches nothing we wrote
    missing: it says the file was missing or unreadable
    not_reported: no search report at all (the producer is on instructions older than V4)"""
    if report is None:
        return {"state": "not_reported", "message": "The last shortlist carried no search report, so it is not confirmed that the search read the already-seen list."}
    if report.get("feedback_file_read") is False:
        return {"state": "missing", "message": "The search reported that it could not read the already-seen list."}
    echoed = (report.get("feedback_generated_at") or "").strip()
    if report.get("feedback_file_read") and not echoed:
        return {"state": "unrecognized", "message": "The search said it read the already-seen list but did not give its timestamp."}
    known = logged_generations(root)
    if echoed in known:
        # newest version written before the producer's run?
        return {"state": "verified", "message": f"The search read the already-seen list generated {echoed}."}
    return {"state": "unrecognized", "message": f"The search quoted a list timestamp ({echoed or 'none'}) that this app never wrote."}


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Write the discovery-feedback file to the Drive inbox.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    result = write(Path(args.root).resolve(), force=args.force)
    print(json.dumps({k: v for k, v in result.items() if k != "signature"}, indent=1))
    return 1 if result.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
