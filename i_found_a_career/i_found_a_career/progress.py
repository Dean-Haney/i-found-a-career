"""One-word job progress badges, derived only from evidence on disk (approved spec, 2026-12-21).

New      never opened                         Viewed   opened, no completed package
Building a generation process is running      Built    a complete application package exists
Saved / Passed / Closed   explicit decisions  Applied  explicit "Mark Applied" (application_status.submitted)
Reconsider  a passed job that came back after its cooldown

Internal queue folders ("apply" etc.) are NOT renamed. "apply" only means "the user opened preparation"; it never means applied.
A request file by itself (a manual GPT handoff waiting for a pasted result) is NOT Building. Building needs a live marker:
a request marked "processing", or a package staging folder, that was touched within BUILDING_FRESH_SECONDS. Anything older is stale and ignored.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .storage import application_folder_name, read_json

BUILDING_FRESH_SECONDS = 15 * 60
ACTIVE_BADGES = ("New", "Viewed", "Building", "Built", "Reconsider")

# What create_application_package() writes before it renames the staging folder into place (the completion contract).
_REQUIRED_FILES = ("preparation_result.json", "application_status.json", "job_description.txt", "job_metadata.json",
                   "match_analysis.md", "interview_brief.md", "resume_changes.md", "recruiter_contact.md",
                   "DRAFT_REQUIRES_HUMAN_REVIEW.txt")
_QUEUE_BADGE = {"saved": "Saved", "passed": "Passed", "never": "Passed", "closed": "Closed", "expired": "Closed"}


def _docx_names(folder: Path) -> list[str]:
    return [p.name for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".docx" and not p.name.startswith(("baseline_", "~$"))]


def package_missing(folder: Path, status: dict | None = None) -> list[str]:
    """Names of required package parts that are absent. [] means the package is complete. Older packages used different
    document file names, so the résumé and cover letter are recognised by role, not by an exact name."""
    if not folder.is_dir():
        return list(_REQUIRED_FILES) + ["résumé .docx"]
    missing = [name for name in _REQUIRED_FILES if not (folder / name).is_file()]
    docs = _docx_names(folder)
    if not any("_Resume_" in n and "Cover_Letter" not in n for n in docs):
        missing.append("résumé .docx")
    status = status if status is not None else _read_status(folder)
    if ("combined_pdf" in status or "combined_pdf_error" in status) and not any(
            "_Cover_Letter_" in n and "_and_Resume" not in n for n in docs):
        missing.append("cover letter .docx")
    return missing


def _read_status(folder: Path) -> dict:
    path = folder / "application_status.json"
    try:
        return read_json(path) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def _fresh(path: Path, now: float) -> bool:
    try:
        return path.exists() and now - path.stat().st_mtime <= BUILDING_FRESH_SECONDS
    except OSError:
        return False


def is_building(root: Path, job: dict, folder: Path, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    from .auto_builder import is_live, read_run    # a one-click build counts only while its run record has a fresh heartbeat and a live owner
    if is_live(read_run(root, job["job_id"])):
        return True
    if _fresh(folder.with_name(f".{folder.name}.building"), now):
        return True
    request = root / "10_agent_tasks" / "preparation_requests" / f"{job['job_id']}.json"
    try:
        if request.is_file() and read_json(request).get("status") == "processing":
            return _fresh(request, now)
    except (OSError, ValueError):
        pass
    return False


def job_progress(root: Path, job: dict, queue_state: str, now: float | None = None) -> dict[str, Any]:
    """badge (display), workspace_state (internal, kept for existing templates), package_missing, has_package, status."""
    if queue_state in ("archived", "merged"):
        return {"badge": queue_state.title(), "workspace_state": queue_state, "package_missing": [], "has_package": False, "status": {}}
    out: dict[str, Any] = {"badge": "", "workspace_state": queue_state, "package_missing": [], "has_package": False, "status": {}}
    if queue_state in _QUEUE_BADGE:
        out["badge"] = _QUEUE_BADGE[queue_state]
        return out
    legacy_applied = str(job.get("status") or "").lower() == "applied" or bool(job.get("applied_at"))
    if queue_state == "apply" or legacy_applied:
        folder = root / "APPLIED" / application_folder_name(job)
        status = _read_status(folder)
        out["status"] = status
        if (folder / "preparation_result.json").is_file():
            out["package_missing"] = package_missing(folder, status)
        out["has_package"] = (folder / "preparation_result.json").is_file() and not out["package_missing"]
        if status.get("submitted") or legacy_applied:
            out.update(badge="Applied", workspace_state="applied")
        elif out["has_package"]:
            out.update(badge="Built", workspace_state="ready", needs_review=bool(status.get("needs_review")))
        elif is_building(root, job, folder, now):
            out.update(badge="Building", workspace_state="preparing")
        else:
            request = root / "10_agent_tasks" / "preparation_requests" / f"{job['job_id']}.json"
            out.update(badge="Viewed", workspace_state="gpt_handoff" if request.exists() else "prepare")
        return out
    if queue_state == "reconsider":
        out["badge"] = "Reconsider"
    else:
        out["badge"] = "Viewed" if job.get("viewed_at") else "New"
    return out
