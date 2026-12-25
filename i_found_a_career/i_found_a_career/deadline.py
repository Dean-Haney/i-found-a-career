"""Application-deadline detection and display state (separate from the owner's workflow status).

Nothing here ever changes a job's queue state, status, viewed_at or documents. It only reads posting text and writes one
`availability` record on the job. Rules:
- only an application deadline counts (not opening/posting dates, assessment/exam deadlines, start dates);
- date-only deadlines stay date-only (nothing invents a time); a stated time zone is kept;
- "open until filled" and missing deadlines produce no date; contradictory evidence is flagged for review;
- a page that could not be read (login wall, timeout, error) is never evidence of closure.
"""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_FIXED = {"PST": -8, "PDT": -7, "MST": -7, "MDT": -6, "CST": -6, "CDT": -5, "EST": -5, "EDT": -4}
_GENERIC = {"PT": -8, "MT": -7, "CT": -6, "ET": -5}                      # standard offset; DST applied by the US rule
_TZ = re.compile(r"\b(PST|PDT|MST|MDT|CST|CDT|EST|EDT|PT|MT|CT|ET|Pacific(?:\s+(?:Standard|Daylight))?(?:\s+Time)?|"
                 r"Mountain(?:\s+Time)?|Central(?:\s+Time)?|Eastern(?:\s+Time)?)\b", re.I)
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b\.?", re.I)
_DATE_NAME = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)
_DATE_NUM = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")

# Labels that introduce an APPLICATION deadline.
_LABEL = re.compile(
    r"(closing\s+date|closes?\s+(?:on|at)\b|will\s+close\s+(?:on|at)\b|deadline\s+to\s+apply|application\s+deadline|"
    r"deadline\s+for\s+(?:applications?|submitting)|filing\s+deadline|final\s+filing\s+date|apply\s+by\b|last\s+day\s+to\s+apply|"
    r"applications?\s+(?:will\s+)?(?:close|be\s+accepted\s+(?:until|through))|accepting\s+applications\s+(?:until|through)|"
    r"recruitment\s+(?:will\s+)?close|\bdeadline\b)", re.I)
# A deadline that is about something else.
_NOT_APPLICATION = re.compile(r"(assessment|exam|examination|test|interview|training|reference|document|background|orientation|start|hire|"
                              r"begin|opening|posted|posting\s+date|open\s+date|release)\W+(?:\w+\W+){0,2}$", re.I)
_UNTIL_FILLED = re.compile(r"(open\s+until\s+filled|until\s+(?:the\s+)?(?:position|job|vacancy)\s+is\s+filled|continuous(?:ly)?\s+(?:recruitment|filing|posting|hiring|open)|"
                           r"recruiting\s+on\s+a\s+continuous|rolling\s+(?:basis|application))", re.I)
_CLOSED = re.compile(r"\b(?:applications?\s+(?:are|is|were)\s+no\s+longer\s+(?:being\s+)?accepted|no\s+longer\s+accepting\s+applications|"
                     r"(?:this\s+|the\s+)?(?:job\s+)?(?:posting|recruitment|job|position)\s+(?:is|has\s+been|has)\s+closed|"
                     r"post\s+is\s+closed|(?:this\s+|the\s+)?position\s+has\s+been\s+filled|"
                     r"(?:this\s+|the\s+)?(?:job|position|posting)\s+is\s+no\s+longer\s+available|recruitment\s+has\s+ended)\b", re.I)


def _dst_us(local: datetime) -> bool:
    """US DST for a naive local wall-clock time: 2nd Sunday of March 02:00 to 1st Sunday of November 02:00."""
    def nth_sunday(year: int, month: int, n: int) -> int:
        first = date(year, month, 1)
        return 1 + ((6 - first.weekday()) % 7) + 7 * (n - 1)
    start = datetime(local.year, 3, nth_sunday(local.year, 3, 2), 2)
    end = datetime(local.year, 11, nth_sunday(local.year, 11, 1), 2)
    return start <= local < end


def _offset_hours(tz: str, local: datetime) -> int:
    key = tz.upper() if tz else ""
    if key in _FIXED:
        return _FIXED[key]
    if not key:
        key = "PT"
    key = {"PACIFIC": "PT", "MOUNTAIN": "MT", "CENTRAL": "CT", "EASTERN": "ET"}.get(key.split()[0], key)
    base = _GENERIC.get(key, -8)
    return base + 1 if _dst_us(local) else base


def _canon_tz(raw: str) -> str:
    raw = raw.strip()
    up = raw.upper()
    if up in _FIXED or up in _GENERIC:
        return up
    return {"PACIFIC": "PT", "MOUNTAIN": "MT", "CENTRAL": "CT", "EASTERN": "ET"}.get(up.split()[0], "")


def _parse_date(text: str) -> tuple[date, int, int] | None:
    for pattern, kind in ((_DATE_NAME, "name"), (_DATE_NUM, "num"), (_DATE_ISO, "iso")):
        m = pattern.search(text)
        if not m:
            continue
        try:
            if kind == "name":
                return date(int(m.group(3)), MONTHS[m.group(1).lower()[:3]], int(m.group(2))), m.start(), m.end()
            if kind == "num":
                return date(int(m.group(3)), int(m.group(1)), int(m.group(2))), m.start(), m.end()
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), m.start(), m.end()
        except ValueError:
            continue
    return None


def _parse_time(text: str) -> str | None:
    m = _TIME.search(text)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return None
    hour = hour % 12 + (12 if m.group(3).lower() == "p" else 0)
    return f"{hour:02d}:{minute:02d}"


def _candidates(text: str) -> list[dict]:
    """Deadlines found next to an application-deadline label (the label line, plus the next line when the date is on it)."""
    lines = [l.strip() for l in (text or "").splitlines()]
    found: list[dict] = []
    for i, line in enumerate(lines):
        if not line:
            continue
        for label in _LABEL.finditer(line):
            if _NOT_APPLICATION.search(line[:label.start()]):
                continue
            window = line[label.end():label.end() + 160]
            nxt = next((l for l in lines[i + 1:i + 3] if l), "")
            parsed = _parse_date(window)
            scope = window
            if not parsed and nxt and len(line) - label.end() < 12:      # "Closing Date:" with the value on the next line
                parsed, scope = _parse_date(nxt[:160]), nxt[:160]
            if not parsed:
                continue
            day, _s, end = parsed
            tail = scope[end:end + 60]
            tm = _parse_time(tail)
            tz_match = _TZ.search(tail)
            found.append({"date": day.isoformat(), "time": tm, "tz": _canon_tz(tz_match.group(1)) if tz_match else "",
                          "evidence": (line + (" " + nxt if scope is not window else ""))[:260]})
            break
    return found


_ACCEPTING = re.compile(r"\b(?:applications?\s+(?:are|is)\s+(?:now\s+|currently\s+)?(?:being\s+)?accepted|(?:now\s+|currently\s+)?accepting\s+applications|"
                        r"apply\s+now|apply\s+for\s+this\s+(?:job|position|role|opening)|submit\s+(?:an?\s+|your\s+)?application)\b", re.I)


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", str(value or "").lower())).strip()


def reopening_evidence(text: str, job: dict) -> str:
    """Positive, job-specific evidence that applications are being accepted again, else ''.
    Needs ALL of: no closure wording (checked by the caller), this job's title AND its requisition (or company) on the page, and explicit
    acceptance wording near them. A generic page, a login wall, an error page or the mere absence of closure text is not evidence."""
    page = _norm(text)
    title = _norm(job.get("title", ""))
    if not page or not title or title not in page:
        return ""
    ident = _norm(job.get("requisition", ""))
    other = ident if len(ident) >= 4 else _norm(job.get("company", ""))
    if not other or other not in page:
        return ""
    for line in (text or "").splitlines():
        if _ACCEPTING.search(line):
            return line.strip()[:220]
    return ""


def _merge_equivalent(candidates: list[dict]) -> list[dict]:
    """The same deadline is often stated twice ("12/2/2026 11:59 PM Pacific" and "December 2, 2026 at 11:59PM (PST)"). Repeats that agree on the
    date, and on the time and zone wherever both state them, are one deadline (the most complete wording is kept). Real differences stay separate."""
    merged: list[dict] = []
    for c in candidates:
        for m in merged:
            same_zone = not c["tz"] or not m["tz"] or c["tz"][0] == m["tz"][0]
            same_time = not c["time"] or not m["time"] or c["time"] == m["time"]
            if c["date"] == m["date"] and same_zone and same_time:
                for key in ("time", "tz"):
                    m[key] = m[key] or c[key]
                if c["tz"] in _FIXED and m["tz"] not in _FIXED:
                    m["tz"] = c["tz"]               # a concrete PST/PDT beats the generic PT
                break
        else:
            merged.append(dict(c))
    return merged


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s*(Z|[+-]\d{2}(?::?\d{2})?)?)?$", re.I)


def parse_valid_through(value: str) -> dict | None:
    """Structured validThrough: date-only, or a full timestamp with its UTC offset. Malformed or impossible values give None (never a guess)."""
    m = _ISO.match(str(value or "").strip())
    if not m:
        return None
    try:
        day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if m.group(4) is None:
        return {"date": day.isoformat(), "time": None, "second": 0, "offset": None}
    hour, minute, second = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    zone = m.group(7)
    offset = None
    if zone:
        if zone.upper() == "Z":
            offset = 0
        else:
            sign = -1 if zone[0] == "-" else 1
            digits = zone[1:].replace(":", "")
            if int(digits[:2]) > 14 or (len(digits) > 2 and int(digits[2:4]) > 59):
                return None
            offset = sign * (int(digits[:2]) * 60 + (int(digits[2:4]) if len(digits) > 2 else 0))
    return {"date": day.isoformat(), "time": f"{hour:02d}:{minute:02d}", "second": second, "offset": offset}


def detect(text: str, *, valid_through: str = "", source: str = "stored_text", source_url: str = "", now: datetime | None = None) -> dict[str, Any]:
    """Return an availability record for a posting's text (never raises, never invents a date)."""
    now = now or datetime.now(timezone.utc)
    record: dict[str, Any] = {"kind": "none", "deadline_date": "", "deadline_time": "", "tz": "", "tz_stated": False, "evidence": "",
                              "source": source, "source_url": source_url, "checked_at": now.isoformat(), "fetch_error": "", "conflict": False}
    candidates = _candidates(text)
    structured = parse_valid_through(valid_through) if not candidates else None
    if structured:
        candidates = [{"date": structured["date"], "time": structured["time"], "tz": "", "second": structured["second"], "offset": structured["offset"],
                       "evidence": f"Structured data validThrough: {valid_through}"}]
    candidates = _merge_equivalent(candidates)
    distinct = {(c["date"], c["time"], c["tz"]) for c in candidates}
    closed_line = next((l.strip()[:220] for l in (text or "").splitlines() if _CLOSED.search(l)), "")
    until_filled = bool(_UNTIL_FILLED.search(text or ""))
    if closed_line:
        record.update(kind="closed", evidence=closed_line)
        if candidates:
            record["conflict"] = True       # an explicit closure beside a stated date: the closure wins, flagged for review
        return record
    if len(distinct) > 1 or (distinct and until_filled):
        first = candidates[0]
        record.update(kind="ambiguous", deadline_date=first["date"], evidence=" || ".join(c["evidence"] for c in candidates)[:400] if candidates else "",
                      conflict=True)
        return record
    if distinct:
        c = candidates[0]
        offset = c.get("offset")
        record.update(kind="deadline", deadline_date=c["date"], deadline_time=c["time"] or "", tz=c["tz"], tz_stated=bool(c["tz"]) or offset is not None,
                      evidence=c["evidence"])
        if c.get("offset") is not None or c.get("second"):
            record.update(offset_minutes=offset, deadline_second=c.get("second", 0))
        return record
    if until_filled:
        m = _UNTIL_FILLED.search(text)
        record.update(kind="open_until_filled", evidence=text[max(0, m.start() - 40):m.end() + 40].strip().replace("\n", " "))
    return record


def _instant(record: dict) -> tuple[datetime, bool]:
    """(UTC instant at which the deadline passes, has_time). Date-only deadlines pass at the end of that day, in the stated (else Pacific) zone."""
    day = date.fromisoformat(record["deadline_date"])
    if record.get("deadline_time"):
        hour, minute = map(int, record["deadline_time"].split(":"))
        if record.get("offset_minutes") is not None or record.get("deadline_second"):
            # a full structured timestamp is an exact instant (open through the stated second)
            local = datetime(day.year, day.month, day.day, hour, minute, record.get("deadline_second", 0)) + timedelta(seconds=1)
            if record.get("offset_minutes") is not None:
                return (local - timedelta(minutes=record["offset_minutes"])).replace(tzinfo=timezone.utc), True
        else:
            local = datetime(day.year, day.month, day.day, hour, minute) + timedelta(minutes=1)    # the stated minute is still open through :59
        has_time = True
    else:
        local = datetime(day.year, day.month, day.day) + timedelta(days=1)
        has_time = False
    return (local - timedelta(hours=_offset_hours(record.get("tz", ""), local))).replace(tzinfo=timezone.utc), has_time


def _short(day: date) -> str:
    return f"{day.strftime('%b')} {day.day}, {day.year}"


def _clock(hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def evaluate(record: dict | None, now: datetime | None = None) -> dict[str, Any]:
    """Display state for a stored availability record, evaluated at `now` (so warnings stay current without a new download).

    state: passed | future | closed | review | open | unknown. label is '' when there is nothing to show.
    """
    now = now or datetime.now(timezone.utc)
    if not record:
        return {"state": "unknown", "label": "", "evidence": "", "checked_at": "", "note": ""}
    base = {"evidence": record.get("evidence", ""), "checked_at": record.get("checked_at", ""), "source": record.get("source", ""),
            "note": "", "fetch_error": record.get("fetch_error", "")}
    kind = record.get("kind")
    if kind == "closed":
        return {**base, "state": "closed", "label": "POSTING CLOSED",
                "note": "The posting says applications are closed." + (" It also shows a date; review." if record.get("conflict") else "")}
    if kind == "ambiguous":
        return {**base, "state": "review", "label": "DEADLINE UNCLEAR", "note": "The posting gives conflicting or unclear deadline wording. Check the employer's page."}
    if kind == "reopened":
        return {**base, "state": "open", "label": "", "note": "The employer page shows applications being accepted again; the earlier closure was cleared."}
    if kind == "open_until_filled":
        return {**base, "state": "open", "label": "", "note": "Open until filled / continuous recruitment: no deadline."}
    if kind != "deadline" or not record.get("deadline_date"):
        return {**base, "state": "unknown", "label": "", "note": "No deadline found."}
    day = date.fromisoformat(record["deadline_date"])
    passes_at, has_time = _instant(record)
    zone = record.get("tz") or ""
    if record.get("offset_minutes") is not None:
        total = record["offset_minutes"]
        zone = "UTC" if total == 0 else f"UTC{'-' if total < 0 else '+'}{abs(total) // 60:02d}:{abs(total) % 60:02d}"
    when = _short(day) + (f", {_clock(record['deadline_time'])}" + (f" {zone}" if zone else "") if has_time else "")
    note = "" if (record.get("tz_stated") or not has_time) else "No time zone was stated; Pacific time was assumed."
    if now >= passes_at:
        return {**base, "state": "passed", "label": f"DEADLINE PASSED · {_short(day)}", "note": note, "detail_when": when}
    return {**base, "state": "future", "label": f"APPLY BY · {when}", "note": note, "detail_when": when}


# ---------- stored jobs ----------
_SEMANTIC = ("kind", "deadline_date", "deadline_time", "tz", "evidence", "conflict", "source")


def _changed(old: dict | None, new: dict) -> bool:
    return not old or any(old.get(k) != new.get(k) for k in _SEMANTIC) or old.get("fetch_error", "") != new.get("fetch_error", "")


def attach(job: dict, text: str, valid_through: str = "") -> dict:
    """Intake hook: record the availability evidence on a new job (read-only about everything else)."""
    try:
        job["availability"] = detect(text, valid_through=valid_through, source="stored_text", source_url=job.get("source_url", ""))
    except Exception:
        pass
    return job


def scan_job_text(root: Path, job: dict, now: datetime | None = None) -> dict:
    from .job_snapshot import snapshot_description
    try:
        text = snapshot_description(root, job)
    except Exception:
        text = job.get("description", "") or ""
    return detect(text, source="stored_text", source_url=job.get("source_url", ""), now=now)


def _active_paths(root: Path, states=("reconsider", "new", "apply", "saved")):
    for state in states:
        yield from sorted((root / "03_job_queue" / state).glob("*.json"))


def scan_stored_jobs(root: Path, now: datetime | None = None, *, states=("reconsider", "new", "apply", "saved")) -> dict[str, int]:
    """Detect deadlines in every stored posting. Writes only the `availability` key, and only when its content changed.
    Employer-page evidence already stored is never overwritten by older stored text."""
    from .storage import read_json, write_json_atomic
    now = now or datetime.now(timezone.utc)
    counts = {"scanned": 0, "written": 0}
    for path in _active_paths(root, states):
        job = read_json(path)
        counts["scanned"] += 1
        old = job.get("availability")
        if old and old.get("source") == "employer_page":
            continue
        fresh = scan_job_text(root, job, now)
        if old and old.get("fetch_error") and not fresh.get("fetch_error"):
            fresh["fetch_error"] = old["fetch_error"]       # keep the note from a failed page check
        if _changed(old, fresh):
            job["availability"] = fresh
            write_json_atomic(path, job)
            counts["written"] += 1
    return counts


def summarize(root: Path, now: datetime | None = None, *, states=("reconsider", "new", "apply")) -> dict[str, int]:
    from .storage import read_json
    now = now or datetime.now(timezone.utc)
    out = {"active_jobs": 0, "with_deadline": 0, "future_deadline": 0, "deadline_passed": 0, "explicit_closure": 0, "needs_review": 0,
           "open_until_filled": 0, "unknown": 0}
    from .progress import ACTIVE_BADGES, job_progress
    for path in _active_paths(root, states):
        job = read_json(path)
        if job_progress(root, job, path.parent.name, now.timestamp())["badge"] not in ACTIVE_BADGES:
            continue                                       # Applied and other non-active jobs are not counted
        out["active_jobs"] += 1
        view = evaluate(job.get("availability"), now)
        if view["state"] in ("passed", "future"):
            out["with_deadline"] += 1
        key = {"passed": "deadline_passed", "future": "future_deadline", "closed": "explicit_closure", "review": "needs_review",
               "open": "open_until_filled", "unknown": "unknown"}[view["state"]]
        out[key] += 1
    return out


# ---------- employer-page rechecks (rate limited, cached) ----------
def _last_attempt(av: dict) -> datetime | None:
    """Most recent employer-page attempt, successful (checked_at on an employer_page record) or failed (fetch_checked_at)."""
    stamps = []
    if av.get("source") == "employer_page":
        stamps.append(av.get("checked_at", ""))
    stamps.append(av.get("fetch_checked_at", ""))
    best = None
    for raw in stamps:
        try:
            value = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        best = value if best is None or value > best else best
    return best


def recheck_jobs(root: Path, now: datetime | None = None, *, limit: int = 8, min_age_hours: float = 24.0, pause_s: float = 1.0,
                 fetch: Callable[[str], Any] | None = None, job_ids: set[str] | None = None, resolved_age_hours: float = 48.0) -> dict[str, int]:
    """Re-read employer pages for active jobs, fairly: never-attempted jobs first, then the oldest attempt, at most `limit` fetches per call.
    A job is eligible again `min_age_hours` after its last attempt, successful OR failed (blocked pages do not take the first slots on every refresh),
    and `resolved_age_hours` after an employer page last showed it passed/closed, so extensions and reopenings are found without hammering the site.
    A failed fetch records the error and changes nothing else: an unreadable page is never evidence of closure."""
    from . import fetcher
    from .storage import read_json, write_json_atomic
    now = now or datetime.now(timezone.utc)
    fetch = fetch or fetcher.fetch_posting
    counts = {"checked": 0, "updated": 0, "errors": 0, "skipped_cached": 0, "skipped_resolved": 0, "eligible": 0}
    eligible: list[tuple[int, datetime, str, Path]] = []
    for path in _active_paths(root, ("reconsider", "new", "apply")):
        if job_ids is not None and path.stem not in job_ids:
            continue
        job = read_json(path)
        if not str(job.get("source_url", "")).startswith(("http://", "https://")):
            continue
        old = job.get("availability") or {}
        last = _last_attempt(old)
        if last is not None:
            resolved = old.get("source") == "employer_page" and evaluate(old, now)["state"] in ("passed", "closed") and not old.get("fetch_error")
            wait = timedelta(hours=max(min_age_hours, resolved_age_hours) if resolved else min_age_hours)
            if now - last < wait:
                counts["skipped_resolved" if resolved else "skipped_cached"] += 1
                continue
        eligible.append((0 if last is None else 1, last or datetime.min.replace(tzinfo=timezone.utc), path.stem, path))
    counts["eligible"] = len(eligible)
    eligible.sort(key=lambda item: (item[0], item[1], item[2]))
    for _rank, _last, _stem, path in eligible[:limit]:
        job = read_json(path)
        url = job.get("source_url", "")
        old = job.get("availability") or {}
        counts["checked"] += 1
        try:
            page = fetch(url)
            valid_through = ""
            try:
                posting = fetcher.job_posting_jsonld(page.html)
                valid_through = str((posting or {}).get("validThrough") or "")
            except Exception:
                pass
            fresh = detect(page.text, valid_through=valid_through, source="employer_page", source_url=url, now=now)
        except Exception as exc:                      # blocked, login wall, timeout: say so, change nothing about availability
            counts["errors"] += 1
            kept = dict(old) if old else detect("", source="stored_text", source_url=url, now=now)
            kept["fetch_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            kept["fetch_checked_at"] = now.isoformat()
            job["availability"] = kept
            write_json_atomic(path, job)
            if pause_s:
                time.sleep(pause_s)
            continue
        if old.get("kind") == "deadline" and fresh["kind"] == "deadline" and old.get("deadline_date") != fresh["deadline_date"]:
            fresh["conflict"] = True                  # the employer's page disagrees with the stored text: the page wins, flagged
            fresh["previous_deadline_date"] = old.get("deadline_date", "")
        if fresh["kind"] == "none" and old.get("kind") == "closed" and (proof := reopening_evidence(page.text, job)):
            fresh = detect("", source="employer_page", source_url=url, now=now)         # positive evidence only: the closure is cleared, nothing is invented
            fresh.update(kind="reopened", evidence=proof, previous_closure=old.get("evidence", ""), conflict=True)
        elif fresh["kind"] == "none" and old.get("kind") not in (None, "none"):
            fresh = {**old, "fetch_error": "", "fetch_checked_at": now.isoformat(),      # the attempt counts for the cooldown; the evidence stays as it was
                     "note": "Employer page rechecked; it did not repeat the stored deadline wording."}
        job["availability"] = fresh
        write_json_atomic(path, job)
        counts["updated"] += 1
        if pause_s:
            time.sleep(pause_s)
    return counts


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    parser = argparse.ArgumentParser(description="Detect application deadlines in stored job postings (no job status is ever changed).")
    parser.add_argument("--root", required=True)
    parser.add_argument("--recheck", action="store_true", help="also re-read employer pages (rate limited, cached)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    result = {"scan": scan_stored_jobs(root)}
    if args.recheck:
        result["recheck"] = recheck_jobs(root)
    result["summary"] = summarize(root)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
