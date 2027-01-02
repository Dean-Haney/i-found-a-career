"""What is actually known about one listing, worked out from what is on disk. Read-only: nothing here changes a record.

capture   full (the employer's posting or a complete text) / summary (only the scheduled search's summary)
gone      the employer's source answered "not found" when last asked (the job stays where it is; the person decides)
old_score the posting changed after the score was made (job_snapshot.score_is_stale is the one rule)
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from .job_snapshot import description_is_complete, enrich_job_snapshot, score_is_stale, snapshot_description
from .pay import missing
from .storage import QUEUE_STATES, application_folder_name, now_iso, read_json, write_json_atomic

GONE = re.compile(r"HTTP (404|410)|no longer on the board")


def _log(root: Path, name: str) -> dict:
    path = root / "07_agent_logs" / name
    try:
        return read_json(path) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


class Listings:
    """One per page: the two check logs are read once."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.postings = _log(self.root, "posting_checks.json")
        self.pay = _log(self.root, "pay_checks.json")

    def of(self, job: dict) -> dict:
        job_id = job["job_id"]
        full = description_is_complete(self.root, job)
        posting, paid = self.postings.get(job_id) or {}, self.pay.get(job_id) or {}
        gone = not full and any(GONE.search(str(e.get("reason", ""))) for e in (posting, paid))
        reason = ""
        if not full:
            reason = ("The employer's page answered \"not found\"; the posting has probably been removed." if gone else
                      "The employer's page could not be read automatically." if posting else
                      "The employer's posting has not been saved yet.")
        pay_note = ""
        if missing(job.get("compensation")):
            pay_note = ("The posting states no pay." if paid.get("status") == "confirmed_absent" else
                        "Pay could not be checked." if paid.get("status") == "failed" or not full else "No pay found in the saved posting.")
        stale = score_is_stale(self.root, job)
        old_score, summary_score = stale and full, bool(job.get("pre_application_match")) and not full
        return {"capture": "full" if full else "summary", "gone": gone, "reason": reason, "pay_note": pay_note,
                "old_score": old_score, "summary_score": summary_score}


def _norm(value) -> str:
    return re.sub(r"\W+", "", str(value or "").lower())


def _title(value) -> str:
    return _norm(re.sub(r"[(\[].*?[)\]]", "", str(value or "")))          # "Analyst (Hybrid)" is "Analyst"


def _numbers(url: str) -> set:
    return set(re.findall(r"\d{5,}", url or ""))


def same_opening(a: dict, b: dict) -> bool:
    """Two records of one opening: same employer, requisition number and title. Two different posting numbers on one site are
    two openings (some employers reuse a requisition for many)."""
    req = _norm(a.get("requisition"))
    if len(req) < 4 or not any(c.isdigit() for c in req) or req != _norm(b.get("requisition")):
        return False
    if _norm(a.get("company")) != _norm(b.get("company")) or _title(a.get("title")) != _title(b.get("title")):
        return False
    first, second = str(a.get("source_url", "")), str(b.get("source_url", ""))
    if urlsplit(first).netloc.lower() != urlsplit(second).netloc.lower():
        return True
    return not (_numbers(first) and _numbers(second)) or bool(_numbers(first) & _numbers(second))


def link_key(url: str) -> str:
    """One posting, one key: tracking tags, a trailing slash and Workday's language segment ("/en-US/") do not make a new job."""
    parts = urlsplit(str(url or "").strip())
    host, path = parts.netloc.lower(), parts.path.rstrip("/")
    if host.endswith("myworkdayjobs.com"):
        path = re.sub(r"^/[a-z]{2}-[a-z]{2}(?=/)", "", path.lower())
    query = "&".join(p for p in parts.query.split("&") if p and not p.lower().startswith("utm_"))
    return f"{host}{path}?{query}" if host else ""


def _rank(root: Path, state: str, job: dict) -> tuple:
    """Which record carries on: the person's work first, then their decision, then the most complete capture."""
    folder = root / "APPLIED" / application_folder_name(job)
    work = 3 if (folder / "application_status.json").exists() else 2 if state == "apply" else 1 if state != "new" else 0
    return (work, description_is_complete(root, job), not missing(job.get("compensation")),
            bool(job.get("pre_application_match")), bool(job.get("viewed_at")))


def reconcile(root: Path) -> int:
    """Combine records of one opening into one. The others move to 03_job_queue/merged, whole, and point at the one kept;
    their links are listed on it. A record with its own application documents is never moved."""
    root = Path(root)
    records, groups = [], {}
    for state in QUEUE_STATES - {"merged"}:
        for path in (root / "03_job_queue" / state).glob("*.json"):
            try:
                job = read_json(path)
                records.append((_rank(root, state, job), path, job))
            except (OSError, ValueError, KeyError):
                continue
    moved = 0
    for rank, path, job in sorted(records, key=lambda r: (r[0], r[2].get("created_at", "")), reverse=True):
        keys = [("req", _norm(job.get("company")), _norm(job.get("requisition"))), ("link", link_key(job.get("source_url")))]
        kept = next((k for key in keys if key[-1] for k in groups.get(key, [])
                     if same_opening(k[1], job) or (key[0] == "link" and _title(k[1].get("title")) == _title(job.get("title")))), None)
        if kept is None:
            for key in keys:
                groups.setdefault(key, []).append((path, job))
            continue
        if (root / "APPLIED" / application_folder_name(job) / "application_status.json").exists():
            continue
        _combine(root, kept[0], kept[1], path, job)
        moved += 1
    return moved


def _combine(root: Path, keep_path: Path, keep: dict, path: Path, job: dict) -> None:
    sources = keep.setdefault("also_found_at", [])
    sources.append({"job_id": job["job_id"], "source_url": job.get("source_url", ""), "first_seen": job.get("first_seen", ""),
                    "discovered_by": job.get("discovered_by", "")})
    if missing(keep.get("compensation")) and not missing(job.get("compensation")):
        keep["compensation"] = job["compensation"]
    if job.get("pre_application_match") and not keep.get("pre_application_match"):
        for field in ("pre_application_match", "pre_application_match_source", "pre_application_scored_at",
                      "pre_application_description_sha256", "scoring_rubric_version"):
            if job.get(field):
                keep[field] = job[field]
    write_json_atomic(keep_path, keep)
    if description_is_complete(root, job) and not description_is_complete(root, keep):
        enrich_job_snapshot(root, keep, snapshot_description(root, job), "same_opening")
    job.update(merged_from=path.parent.name, merged_into=keep["job_id"], status="merged", merged_at=now_iso())
    write_json_atomic(root / "03_job_queue" / "merged" / path.name, job)
    path.unlink()


def collapse(jobs: list[dict]) -> list[dict]:
    """One row per opening. Work already started, then the record with the full posting and the pay, is the one shown."""
    def rank(job):
        return (job.get("badge") not in ("New", "Viewed", "Reconsider"), job.get("listing", {}).get("capture") == "full",
                not missing(job.get("compensation")), bool(job.get("pre_application_match")))
    kept: list[dict] = []
    buckets: dict = {}
    for job in jobs:
        bucket = buckets.setdefault((_norm(job.get("company")), _norm(job.get("requisition"))), [])
        twin = next((i for i in bucket if same_opening(kept[i], job)), None)
        if twin is None:
            bucket.append(len(kept))
            kept.append(job)
            continue
        if rank(job) > rank(kept[twin]):
            kept[twin] = job
    return kept
