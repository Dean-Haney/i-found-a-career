"""Fill MISSING pay on records already saved: first from the captured text, then from the posting's own source.

Only empty fields are written. Status, dates, scores, identity and history are never touched. Every write is logged
(07_agent_logs/record_repairs.jsonl) after one backup of the queue per run. What was checked, and why something is still
missing, is kept apart from the job records in 07_agent_logs/pay_checks.json.

Statuses: filled, confirmed_absent (the source was read and states no pay), ambiguous, failed (retried later, three times at
most), pending (the source has not been asked yet)."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import pay
from .storage import QUEUE_STATES, now_iso, queue_file, read_json, write_json_atomic

CHECKS = Path("07_agent_logs") / "pay_checks.json"
LOG = Path("07_agent_logs") / "record_repairs.jsonl"
BACKUPS = Path("07_agent_logs") / "backups"
RETRY_DAYS = (1, 3, 7)
PER_RUN = 120                     # source requests in one run; the rest stay pending for the next


def _load(root: Path) -> dict:
    path = root / CHECKS
    return read_json(path) if path.is_file() else {}


def _records(root: Path):
    for state in QUEUE_STATES:
        for path in sorted((root / "03_job_queue" / state).glob("*.json")):
            try:
                yield read_json(path)
            except (OSError, ValueError):
                continue


class _Writer:
    """One backup per run, then field-only writes with a log line each."""

    def __init__(self, root: Path):
        self.root, self.backup = root, ""

    def write(self, job_id: str, values: dict, source: str) -> bool:
        path = queue_file(self.root, job_id)          # found again at write time: the user may have moved it
        if not path:
            return False
        job = read_json(path)
        changes = {k: v for k, v in values.items() if v and (pay.missing(job.get(k)) if k == "compensation" else not job.get(k))}
        if not changes:
            return False
        if not self.backup:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            (self.root / BACKUPS).mkdir(parents=True, exist_ok=True)
            self.backup = shutil.make_archive(str(self.root / BACKUPS / f"queue_before_pay_{stamp}"), "zip", self.root / "03_job_queue")
        (self.root / LOG).parent.mkdir(parents=True, exist_ok=True)
        with open(self.root / LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps({"repaired_at": now_iso(), "job_id": job_id, "source": source, "backup": Path(self.backup).name,
                                  "old": {k: job.get(k, "") for k in changes}, "new": changes}) + "\n")
        job.update(changes)
        write_json_atomic(path, job)
        return True


def _fields(result: dict) -> dict:
    return {"compensation": result["compensation"] if result["status"] == "found" else "",
            "pay_bonus": result["bonus"], "pay_overtime": result["overtime"]}


def from_captured_text(root: Path) -> dict:
    """No network. Records whose text already states the pay."""
    from .job_snapshot import snapshot_description
    root = Path(root)
    checks, writer = _load(root), _Writer(root)
    for job in _records(root):
        if not pay.missing(job.get("compensation")):
            continue
        text = snapshot_description(root, job)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        entry = checks.get(job["job_id"], {})
        if entry.get("text") == digest:
            continue
        result = pay.read_pay(text)
        writer.write(job["job_id"], _fields(result), "captured_text")
        status = {"found": "filled", "ambiguous": "ambiguous"}.get(result["status"], "pending")
        checks[job["job_id"]] = {**entry, "status": status, "source": "captured_text", "reason": result["reason"],
                                 "checked_at": now_iso(), "text": digest, "source_asked": entry.get("source_asked", False)}
    if checks:
        write_json_atomic(root / CHECKS, checks)
    return summary(root, checks)


# ------------------------------------------------------------------------------------------------------------------------ sources
def _answer(result: dict) -> dict:
    return {**result, "status": "confirmed_absent" if result["status"] == "absent" else result["status"]}


def _stated(compensation: str, text: str) -> dict:
    result = pay.read_pay(text)
    if compensation:
        result.update(status="found", compensation=compensation, reason="")
    return _answer(result)


def ask_source(url: str, http) -> dict:
    """What the posting's own source states. Raises when it could not be read (that is not the same as 'not published')."""
    from .fetcher import extract_compensation, job_posting_jsonld
    from .local_search import html_to_text, lever_pay
    parts = urlsplit(url)
    host, segs = parts.netloc.lower(), [s for s in parts.path.split("/") if s]
    if host == "jobs.lever.co" and len(segs) >= 2:
        job = http.get_json(f"https://api.lever.co/v0/postings/{segs[0]}/{segs[1]}")
        text = "\n".join([job.get("salaryDescriptionPlain", ""), job.get("descriptionPlain", ""), job.get("additionalPlain", ""),
                          *(html_to_text(x.get("content", "")) for x in job.get("lists") or [])])
        return _stated(lever_pay(job.get("salaryRange")), text)
    number = (parse_qs(parts.query).get("gh_jid") or [""])[0]
    if "greenhouse.io" in host and len(segs) >= 3 and segs[1] == "jobs":
        number = segs[2]
    if "greenhouse.io" in host and segs and number:
        job = http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{segs[0]}/jobs/{number}?pay_transparency=true")
        ranges = {(r.get("min_cents"), r.get("max_cents"), r.get("currency_type")) for r in job.get("pay_input_ranges") or []}
        structured = ""
        if len(ranges) == 1:
            low, high, currency = next(iter(ranges))
            if currency == "USD" and low and high:
                structured = pay.read_pay(f"Salary range: ${low / 100:,.2f} - ${high / 100:,.2f}")["compensation"]
        result = _stated(structured, html_to_text(job.get("content", "")))
        if len(ranges) > 1:
            result.update(status="ambiguous", compensation="", reason=f"{len(ranges)} pay ranges in the source")
        return result
    if host == "jobs.ashbyhq.com" and len(segs) >= 2:
        board = http.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{segs[0]}?includeCompensation=true")
        job = next((j for j in board.get("jobs", []) if segs[1] in (j.get("jobUrl") or "")), None)
        if job is None:
            raise ValueError("the posting is no longer on the board")
        return _stated((job.get("compensation") or {}).get("compensationTierSummary", ""), job.get("descriptionPlain", ""))
    if host.endswith(".myworkdayjobs.com") and "job" in segs:
        i = segs.index("job")
        info = http.get_json(f"https://{host}/wday/cxs/{host.split('.')[0]}/{segs[i - 1]}/{'/'.join(segs[i:])}").get("jobPostingInfo") or {}
        text = html_to_text(info.get("jobDescription", ""))
        if len(text) < 500:
            raise ValueError("the source returned no posting text")
        return _stated("", text)
    page = http.get(url)
    posting = job_posting_jsonld(page) or {}
    structured = extract_compensation(base_salary=posting.get("baseSalary")) if posting.get("baseSalary") else ""
    text = html_to_text(posting.get("description") or page)
    if not structured and len(text) < 500:
        raise ValueError("the page holds no readable posting text")
    return _stated(structured, text)


def from_sources(root: Path, http, *, limit: int = PER_RUN, now: datetime | None = None) -> dict:
    root = Path(root)
    now = now or datetime.now(timezone.utc)
    from_captured_text(root)
    checks, writer, asked = _load(root), _Writer(root), 0
    for job in _records(root):
        entry = checks.get(job["job_id"])
        if not entry or not pay.missing(job.get("compensation")) or not str(job.get("source_url", "")).startswith("http"):
            continue
        status = entry["status"]
        if status == "confirmed_absent" or (status == "ambiguous" and entry.get("source_asked")):
            continue
        if status == "failed" and (entry.get("attempts", 0) >= len(RETRY_DAYS) or entry.get("next_retry", "") > now.isoformat()):
            continue
        if asked >= limit:
            break
        asked += 1
        try:
            result = ask_source(job["source_url"], http)
        except Exception as exc:
            attempts = entry.get("attempts", 0) + 1
            entry.update(status="failed", attempts=attempts, reason=f"{type(exc).__name__}: {str(exc)[:160]}", checked_at=now_iso(),
                         next_retry=(now + timedelta(days=RETRY_DAYS[min(attempts, len(RETRY_DAYS)) - 1])).isoformat(), source="posting source")
            continue
        writer.write(job["job_id"], _fields(result), "posting_source")
        entry.update(status="filled" if result["status"] == "found" else result["status"], source="posting source",
                     reason=result["reason"], checked_at=now_iso(), source_asked=True)
    write_json_atomic(root / CHECKS, checks)
    return summary(root, checks)


def summary(root: Path, checks: dict | None = None) -> dict:
    checks = _load(Path(root)) if checks is None else checks
    counts = {name: 0 for name in ("filled", "confirmed_absent", "ambiguous", "failed", "pending")}
    for entry in checks.values():
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    return counts
