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

from . import listing, pay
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
    return {"compensation": result["compensation"] if result["status"] == "found" else result.get("listed", ""),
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
        writer.write(job["job_id"], _fields({**result, "listed": ""}), "captured_text")      # several ranges: only from the employer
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
    return {**_answer(result), "text": text}      # the posting's own wording, for full_postings


def _on_the_board(board: str, last: str, http, refused: Exception) -> str:
    """Workday refuses (403) both a removed posting and a stale link. Its own board search tells them apart: the current path
    for this requisition number, or "no longer on the board"."""
    number = last.rsplit("_", 1)[-1] if "_" in last else ""
    if not re.search(r"\d{3}", number):
        raise refused
    base = re.sub(r"(?<=\d)-\d$", "", number).lower()              # "REQ006810-1" is requisition REQ006810
    found = json.loads(http.request("POST", f"{board}/jobs", json_body={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": base}))
    for posting in found.get("jobPostings", []):
        path = str(posting.get("externalPath", ""))
        listed = {str(x).lower() for x in posting.get("bulletFields") or []}
        if listed & {base, number.lower()} or path.lower().endswith(("_" + base, "_" + number.lower())):
            return path.lstrip("/")
    raise ValueError("the posting is no longer on the board")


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
        board = f"https://{host}/wday/cxs/{host.split('.')[0]}/{segs[i - 1]}"
        try:
            data = http.get_json(f"{board}/{'/'.join(segs[i:])}")
        except Exception as exc:
            if not re.search(r"HTTP (403|404)", str(exc)):
                raise
            data = http.get_json(f"{board}/{_on_the_board(board, segs[-1], http, exc)}")
        info = data.get("jobPostingInfo") or {}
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
    result = _stated(structured, text)
    if not posting.get("description"):
        result.pop("text")                          # whole-page text holds menus and other jobs: never stored as the posting
    return result


POSTINGS = Path("07_agent_logs") / "posting_checks.json"
PAGE_TEXT_LIMIT = 15000           # longer page text is a listing or a whole site, not one posting


def _employer_text(url: str, title: str, http) -> tuple[str, str]:
    """(posting text, listed pay). The site's job data first; a rendered page only if it is plainly this one posting."""
    from . import fetcher
    try:
        answer = ask_source(url, http)
        if len(answer.get("text", "")) >= 500:
            return answer["text"].strip(), _fields(answer)["compensation"]
    except Exception as exc:
        # LinkedIn and Indeed answer "not found" to automated readers too, so from them it proves nothing
        if listing.GONE.search(str(exc)) and not re.search(r"(^|\.)(linkedin|indeed)\.com$", urlsplit(url).netloc.lower()):
            raise                               # removed by the employer: say so, do not read whatever page replaced it
    text = fetcher.read_description(None, url).strip()
    name = re.sub(r"\s*[(\[].*?[)\]]", "", title).strip().lower()
    if not 500 <= len(text) <= PAGE_TEXT_LIMIT or name not in text.lower():
        raise ValueError("the page is not clearly this one posting")
    return text, _fields(pay.read_pay(text))["compensation"]


def _already_sent(root: Path) -> set:
    """Job ids and requisition numbers of submitted applications: their records stay as they were when sent."""
    sent: set = set()
    for status in (root / "APPLIED").glob("*/application_status.json"):
        try:
            data = read_json(status)
            if not data.get("submitted"):
                continue
            sent.add(data.get("job_id"))
            sent.add(read_json(status.parent / "job_metadata.json").get("requisition"))
        except (OSError, ValueError):
            continue
    return sent - {None, ""}


def full_postings(root: Path, http, *, limit: int = 60, only: str = "") -> dict:
    """The scheduled search sends a summary. The employer's posting replaces it for everything downstream, whatever its
    length (the first-seen text is preserved), and its pay fills an empty field. A failure is recorded and retried twice."""
    from .job_snapshot import enrich_job_snapshot, read_snapshot_metadata
    root = Path(root)
    log = read_json(root / POSTINGS) if (root / POSTINGS).is_file() else {}
    jobs = [job for job in _records(root)
            if job.get("status") in (("new", "apply", "reconsider", "saved") if only else ("new", "apply", "reconsider")) and str(job.get("source_url", "")).startswith("http")
            and (not only or job["job_id"] == only)]
    counts, asked, writer = {"added": 0, "failed": 0}, 0, _Writer(root)
    sent = _already_sent(root)
    for job in sorted(jobs, key=lambda j: j.get("created_at", ""), reverse=True):
        if sent & {job["job_id"], job.get("requisition")}:
            continue
        metadata = read_snapshot_metadata(root, job["job_id"]) or {}
        if not str(job.get("discovered_by", "")).startswith("chatgpt") or metadata.get("enriched_at"):    # only those send summaries
            continue
        entry = log.get(job["job_id"], {})
        if not only and entry.get("attempts", 0) >= len(RETRY_DAYS):
            continue
        if asked >= limit:
            break
        asked += 1
        try:
            text, compensation = _employer_text(job["source_url"], job.get("title", ""), http)
            enrich_job_snapshot(root, job, text, "posting_source")
            writer.write(job["job_id"], {"compensation": compensation}, "posting_source")
            log.pop(job["job_id"], None)
            counts["added"] += 1
        except Exception as exc:
            log[job["job_id"]] = {"attempts": entry.get("attempts", 0) + 1, "url": job["source_url"],
                                  "reason": f"{type(exc).__name__}: {str(exc)[:300]}", "checked_at": now_iso()}
            counts["failed"] += 1
    if asked:
        write_json_atomic(root / POSTINGS, log)
    return counts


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
