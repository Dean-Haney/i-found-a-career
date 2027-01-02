from __future__ import annotations

import argparse
import shutil
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from typing import Literal

from pydantic import BaseModel, Field

from .cli import initialize
from .models import MatchAnalysis
from . import enrich, package_queue, pay, scoring_queue
from . import listing
from .storage import QUEUE_STATES, make_job_id, now_iso, queue_file, read_json, write_json_atomic


class InboxJob(BaseModel):
    title: str = Field(min_length=1)
    company: str = Field(min_length=1)
    location: str = ""
    compensation: str = ""
    requisition: str = ""
    source_url: str = Field(min_length=8)
    description: str = Field(min_length=1)
    match_reason: str = ""
    pre_application_match: MatchAnalysis | None = None


class SearchReport(BaseModel):
    """What the producer says it did (V4 instructions). Optional: files from older instructions carry none."""
    feedback_file_read: bool | None = None
    feedback_generated_at: str = ""
    sources_searched: list[str] = []
    access_failures: list[str] = []
    new_count: int | None = None
    repeated_count: int | None = None
    notes: str = ""


class Recheck(BaseModel):
    """A known job the producer looked at again. It is evidence about the POSTING; it never changes the user's workflow status."""
    source_url: str = Field(min_length=8)
    observed_status: Literal["open", "closed", "reopened", "unknown"]
    evidence: str = ""
    checked_at: str = ""      # ISO date or timestamp of the producer's check


class ShortlistEnvelope(BaseModel):
    schema_version: Literal[1] = 1
    run_date: date
    generated_at: str
    producer: str = Field(default="chatgpt_desktop_scheduled_task", min_length=1)
    search_profile_version: str = ""  # absent on files from older scheduled-task instructions
    jobs: list[InboxJob]              # genuinely NEW discoveries (older files also padded this with repeats)
    rechecks: list[Recheck] = []      # known jobs re-verified: reported separately from discoveries
    search_report: SearchReport | None = None


SEARCH_PROFILE_PATH = Path("02_search_profiles") / "CAREER_SEARCH_PROFILE.md"
SEARCH_PROFILE_STATUS = Path("07_agent_logs") / "search_profile_status.json"
SEARCH_REPORT = Path("07_agent_logs") / "latest_search_report.json"
# Producers that say nothing about the scheduled ChatGPT task: they must not touch its profile-version status or its search report.
NOT_THE_SCHEDULED_TASK = frozenset({"usajobs_api", "local_board_search"})


def expected_search_profile_version(root: Path) -> str:
    """Version declared by the canonical local search profile ('' when the profile is absent)."""
    path = root / SEARCH_PROFILE_PATH
    if not path.exists():
        return ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lower().startswith("search_profile_version:"):
            return line.split(":", 1)[1].strip()
    return ""


def search_profile_warning(root: Path) -> str:
    """Warning text when the last imported shortlist used a different search profile version."""
    expected = expected_search_profile_version(root)
    status_path = root / SEARCH_PROFILE_STATUS
    if not expected or not status_path.exists():
        return ""
    status = read_json(status_path)
    received = status.get("received", "")
    if received == expected:
        return ""
    return (f"SEARCH PROFILE OUT OF DATE: {status.get('source_file', 'the last shortlist')} was produced with "
            f"{received or 'no search_profile_version'}; expected {expected}. "
            "Paste the current profile into the morning scheduled task.")


def canonical_url(value: str) -> str:
    parts = urlsplit(value.strip())
    kept = [(key, val) for key, val in parse_qsl(parts.query) if not key.lower().startswith("utm_")]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), urlencode(kept), ""))


def _all_queue_files(root: Path):
    for state in QUEUE_STATES:
        yield from (root / "03_job_queue" / state).glob("*.json")


def _find_existing(root: Path, source_url: str, item: dict | None = None) -> Path | None:
    """The record this sighting belongs to: the same link, or (given the sighting) the same opening under another link."""
    from .listing import link_key, same_opening
    wanted = link_key(source_url)
    found = None
    for path in _all_queue_files(root):
        job = read_json(path)
        if link_key(job.get("source_url", "")) == wanted or (item and same_opening(job, item)):
            found = path
            if path.parent.name != "merged":
                return path
    if found:                                          # a combined record: answer with the one that carries on
        return queue_file(root, read_json(found).get("merged_into", "")) or found
    return None


def _unique_destination(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stamp = datetime.now(timezone.utc).strftime("%H%M%S")
    source = Path(name)
    return directory / f"{source.stem}_{stamp}{source.suffix}"


def apply_rechecks(root: Path, rechecks: list[Recheck]) -> dict:
    """Record the producer's availability evidence on jobs we already hold.

    Only the `availability` key (and a `last_recheck` note) can change. Workflow status, queue folder, decisions and dates are untouched.
    A closure needs dated evidence text; a reopening is accepted only for a job whose stored availability is closed."""
    counts = {"rechecks_received": len(rechecks), "rechecks_unmatched": 0, "closure_evidence_recorded": 0,
              "reopened_recorded": 0, "rechecks_open_or_unknown": 0, "rechecks_ignored": 0}
    for item in rechecks:
        existing_path = _find_existing(root, item.source_url)
        if not existing_path:
            counts["rechecks_unmatched"] += 1
            continue
        job = read_json(existing_path)
        checked = item.checked_at or now_iso()
        stamp = {"status": item.observed_status, "checked_at": checked, "source": "scheduled_search"}
        availability = job.get("availability") or {}
        evidence = item.evidence.strip()[:220]
        if item.observed_status == "closed":
            if not (evidence and item.checked_at):
                counts["rechecks_ignored"] += 1      # no dated evidence: not a closure
                continue
            job["availability"] = {"kind": "closed", "deadline_date": "", "deadline_time": "", "tz": "", "tz_stated": False,
                                   "evidence": evidence, "source": "scheduled_search", "source_url": job.get("source_url", ""),
                                   "checked_at": checked, "fetch_error": "", "conflict": False}
            counts["closure_evidence_recorded"] += 1
        elif item.observed_status == "reopened":
            if availability.get("kind") != "closed" or not (evidence and item.checked_at):
                counts["rechecks_ignored"] += 1
                continue
            job["availability"] = {**availability, "kind": "reopened", "evidence": evidence, "source": "scheduled_search",
                                   "checked_at": checked, "previous_closure": availability.get("evidence", ""), "conflict": True}
            counts["reopened_recorded"] += 1
        else:
            counts["rechecks_open_or_unknown"] += 1
        job["last_recheck"] = stamp
        write_json_atomic(existing_path, job)
    return counts


def import_shortlist_file(root: Path, path: Path) -> dict:
    envelope = ShortlistEnvelope.model_validate(read_json(path))
    observed = envelope.run_date.isoformat()
    # Version mismatch is reported, never a reason to reject otherwise valid jobs.
    # The version check is about the ChatGPT scheduled tasks; a direct API pull says nothing about them.
    if envelope.producer not in NOT_THE_SCHEDULED_TASK:
        write_json_atomic(root / SEARCH_PROFILE_STATUS, {
            "checked_at": now_iso(), "source_file": path.name,
            "received": envelope.search_profile_version, "expected": expected_search_profile_version(root),
        })
    added = updated = reconsidered = ignored_never = 0
    for item in envelope.jobs:
        data = item.model_dump()
        data["source_url"] = canonical_url(data["source_url"])
        if not data["source_url"].startswith(("http://", "https://")):
            raise ValueError(f"Invalid source URL for {data['title']}: {data['source_url']}")
        existing_path = _find_existing(root, data["source_url"], data)
        if existing_path:
            job = read_json(existing_path)
            from .job_snapshot import ensure_legacy_snapshot
            ensure_legacy_snapshot(root, job)
            job.setdefault("first_seen", job.get("created_at", observed)[:10])
            job["last_seen"] = observed
            job["times_seen"] = int(job.get("times_seen", 1)) + 1
            snapshots = job.setdefault("source_snapshots", [])
            if path.name not in snapshots:
                snapshots.append(path.name)
            job["listing_status"] = "seen_online"
            job["location"] = data["location"] or job.get("location", "")
            if not pay.missing(data["compensation"]) or pay.missing(job.get("compensation")):
                job["compensation"] = data["compensation"] or job.get("compensation", "")      # "Not listed" never erases pay
            if data.get("pre_application_match") and not job.get("pre_application_match"):
                job["pre_application_match"] = data["pre_application_match"]
            if existing_path.parent.name == "passed":
                reconsider_after = job.get("reconsider_after", "9999-12-31")[:10]
                if observed >= reconsider_after:
                    job["status"] = "reconsider"
                    job["reconsidered_at"] = now_iso()
                    target = root / "03_job_queue" / "reconsider" / existing_path.name
                    write_json_atomic(target, job)
                    existing_path.unlink()
                    reconsidered += 1
                    continue
            if existing_path.parent.name == "never":
                ignored_never += 1
            write_json_atomic(existing_path, job)
            updated += 1
            continue
        job_id = make_job_id(data["company"], data["title"], data["requisition"], data["source_url"])
        job = {
            "job_id": job_id, "created_at": now_iso(), "status": "new", **data,
            "first_seen": observed, "last_seen": observed, "times_seen": 1,
            "listing_status": "seen_online", "source_snapshots": [path.name],
            "discovered_by": envelope.producer,
        }
        if envelope.search_profile_version:
            job["search_profile_version"] = envelope.search_profile_version
        from .fetcher import closed_posting_indicator
        if closed_indicator := closed_posting_indicator(data["description"]):
            job["closed_indicator"] = closed_indicator
            job["closed_detected_at"] = now_iso()
        pay.fill(job, data["description"])
        from .deadline import attach as attach_availability
        attach_availability(job, data["description"])
        write_json_atomic(root / "03_job_queue" / "new" / f"{job_id}.json", job)
        from .job_snapshot import capture_job_snapshot
        capture_job_snapshot(root, job, data["description"], "scheduler_payload")
        added += 1
    recheck_counts = apply_rechecks(root, envelope.rechecks)
    from .feedback import consumption_status
    report = envelope.search_report.model_dump() if envelope.search_report else None
    if envelope.producer not in NOT_THE_SCHEDULED_TASK:      # a direct pull says nothing about the morning search's use of the feedback list
        write_json_atomic(root / SEARCH_REPORT, {
            "source_file": path.name, "run_date": observed, "recorded_at": now_iso(), "producer": envelope.producer,
            "search_profile_version": envelope.search_profile_version,
            "report_present": report is not None, "report": report,
            "measured": {"new_discoveries": added, "known_jobs_returned_in_jobs": updated + reconsidered, **recheck_counts},
            "feedback": consumption_status(root, report),
        })
    return {"status": "success", "source_file": path.name, "run_date": observed,
            "producer": envelope.producer, "jobs_received": len(envelope.jobs),
            "added": added, "updated": updated, "reconsidered": reconsidered,
            "ignored_never": ignored_never, **recheck_counts}


IMPORT_BUSY_MESSAGE = "An import is already running; try again in a minute."


def _single_import(function):
    """Run an import only if no other import holds <root>\\runtime\\import.lock.

    The lock is non-blocking and OS-level (released automatically if the process dies).
    A second caller does not import; it gets a status "busy" result instead.
    """
    import functools
    import os

    @functools.wraps(function)
    def wrapper(root: Path) -> dict:
        lock_path = Path(root) / "runtime" / "import.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        locked = False
        try:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                return {"status": "busy", "message": IMPORT_BUSY_MESSAGE, "files_processed": 0,
                        "files_rejected": 0, "jobs_received": 0, "added": 0, "updated": 0,
                        "reconsidered": 0, "ignored_never": 0}
            return function(root)
        finally:
            if locked:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
    return wrapper


@_single_import
def process_inbox(root: Path) -> dict:
    initialize(root)
    totals = {"status": "success", "files_processed": 0, "files_rejected": 0,
              "jobs_received": 0, "added": 0, "updated": 0,
              "reconsidered": 0, "ignored_never": 0,
              "rechecks_received": 0, "rechecks_unmatched": 0, "closure_evidence_recorded": 0,
              "reopened_recorded": 0, "rechecks_open_or_unknown": 0, "rechecks_ignored": 0,
              "finished_at": now_iso()}
    incoming = root / "09_job_inbox" / "incoming"
    for path in sorted(incoming.glob("*.json")):
        try:
            result = import_shortlist_file(root, path)
            for key in ("jobs_received", "added", "updated", "reconsidered", "ignored_never", "rechecks_received", "rechecks_unmatched",
                        "closure_evidence_recorded", "reopened_recorded", "rechecks_open_or_unknown", "rechecks_ignored"):
                totals[key] += result[key]
            totals["files_processed"] += 1
            shutil.move(str(path), _unique_destination(root / "09_job_inbox" / "processed", path.name))
        except Exception as exc:
            totals["status"] = "partial_error"
            totals["files_rejected"] += 1
            rejected = _unique_destination(root / "09_job_inbox" / "rejected", path.name)
            shutil.move(str(path), rejected)
            (rejected.with_suffix(rejected.suffix + ".error.txt")).write_text(str(exc) + "\n", encoding="utf-8")
    if totals["status"] == "success" and totals["files_processed"] and totals["jobs_received"] == 0:
        totals["message"] = "The scheduled search completed successfully; no qualifying jobs were found."
    totals["finished_at"] = now_iso()
    for name, step in (("pay_from_text", enrich.from_captured_text), ("scoring_queue", scoring_queue.sync),
                       ("package_queue", package_queue.sync), ("same_opening", listing.reconcile)):
        try:                                            # repairs and scoring never turn a good import into a failed one
            totals[name] = step(root)
        except Exception as exc:
            totals[name] = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
    write_json_atomic(root / "07_agent_logs" / "latest_inbox_import.json", totals)
    try:
        from .feedback import write as write_feedback
        write_feedback(root)             # the already-seen list follows every import (never raises)
    except Exception:
        pass
    return totals


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    args = parser.parse_args()
    try:
        result = process_inbox(Path(args.root).resolve())
        if result.get("status") == "busy":
            print(result["message"])
            return 0
        try:                                            # a shortlist often omits pay: ask each such posting's own source
            from .local_search import Http
            enrich.from_sources(Path(args.root).resolve(), Http(), limit=20)
            enrich.full_postings(Path(args.root).resolve(), Http())
        except Exception as exc:
            print(f"Pay check did not finish: {type(exc).__name__}: {str(exc)[:160]}")
        print(f"Inbox import: {result['added']} new, {result['updated']} seen again, {result['reconsidered']} reconsider, {result['files_rejected']} rejected.")
        return 0 if result["status"] == "success" else 2
    except Exception as exc:
        print(f"INBOX ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
