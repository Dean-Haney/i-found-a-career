"""The six dashboard destinations: shortlist, saved, applications, documents, interviews, follow-ups (read-only views)."""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

from .storage import pacific_date, read_json

SECTIONS = (
    ("shortlist", "Today's Job Shortlist"), ("saved", "Saved Opportunities"), ("applications", "Application Tracker"),
    ("documents", "Résumés & Cover Letters"), ("interviews", "Interview Preparation"), ("follow-ups", "Follow-Ups"),
)
_GOV_HOSTS = ("usajobs.gov", "calcareers.ca.gov", "governmentjobs.com")   # these list public employers only
_MIXED_PORTALS = ("caljobs.ca.gov", "careeronestop.org")   # private employers post here too: judge by the employer
_GOV_EMPLOYER = re.compile(r"\b(county of|county department|city of|state of|school district|water district|sanitation district|"
                           r"community college|university of california|department of)\b", re.I)


def is_government(job: dict) -> bool:
    """A public-sector posting, judged by the employer, or by a site that carries only public employers. It changes order, never the match score."""
    host = (urlparse(job.get("source_url") or "").hostname or "").lower()
    def on(sites):
        return any(host == h or host.endswith("." + h) for h in sites)
    if not on(_MIXED_PORTALS) and (host.endswith((".gov", ".mil")) or on(_GOV_HOSTS)):
        return True
    return bool(_GOV_EMPLOYER.search(job.get("company") or ""))


def government_first(jobs: list[dict]) -> list[dict]:
    return sorted(jobs, key=lambda job: not is_government(job))   # stable: newest-first order is kept inside each group


def by_date(jobs: list[dict], today: str | None = None) -> list[tuple[str, list[dict]]]:
    """(heading, jobs) per first-found date, newest first. Government goes first inside a date and never across dates."""
    today = today or pacific_date()
    groups: dict[str, list[dict]] = {}
    for job in jobs:
        groups.setdefault(job.get("found_event_date") or "", []).append(job)
    result = []
    for found in sorted(groups, reverse=True):
        try:
            day = date.fromisoformat(found)
            relative = {0: " — Today", 1: " — Yesterday"}.get((date.fromisoformat(today) - day).days, "")
            heading = f"{day:%B} {day.day}, {day.year}{relative}"
        except ValueError:
            heading = found or "Date not recorded"
        result.append((heading, government_first(groups[found])))
    return result


def added_label(jobs: list[dict]) -> str:
    """"Added 7:14 PM" / "Last added 7:14 PM" for a date group, only from the records' own creation timestamps that fall on the group's date.
    Nothing is estimated: no usable timestamp, no label. Several runs on one date (more than 10 minutes apart) read "Last added"."""
    from datetime import datetime
    from .storage import pacific_date
    stamps = []
    for job in jobs:
        raw = job.get("created_at") or ""
        try:
            moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is not None and pacific_date(moment) == job.get("found_event_date"):
            stamps.append(moment)
    if not stamps:
        return ""
    latest = max(stamps).astimezone()
    text = f"{latest:%I:%M %p}".lstrip("0")
    return ("Added " if (max(stamps) - min(stamps)).total_seconds() <= 600 else "Last added ") + text


def packages(root: Path) -> list[dict]:
    """Every application package under APPLIED, newest first. An unreadable one is listed with its problem, not hidden."""
    applied = root / "APPLIED"
    found = []
    for folder in sorted((p for p in applied.iterdir() if p.is_dir()), reverse=True) if applied.is_dir() else []:
        item = {"folder": folder.name, "title": folder.name, "company": "", "problem": "", "status": {}}
        try:
            meta = read_json(folder / "job_metadata.json")
            item.update(title=meta.get("title") or folder.name, company=meta.get("company") or "")
            item["status"] = read_json(folder / "application_status.json")
        except (OSError, ValueError) as exc:
            item["problem"] = f"Could not read this package ({type(exc).__name__})."
        status = item["status"]
        item["submitted"] = bool(status.get("submitted"))
        item["submitted_date"] = pacific_date(status["submitted_at"]) if status.get("submitted_at") else ""
        item["prepared_date"] = pacific_date(status["prepared_at"]) if status.get("prepared_at") else ""
        item["days_since"] = (date.fromisoformat(pacific_date()) - date.fromisoformat(item["submitted_date"])).days if item["submitted_date"] else None
        item["documents"] = sorted(f.name for f in folder.iterdir()
                                   if f.suffix.lower() in (".docx", ".pdf") and f.name != "baseline_resume_used.docx")
        item["has_brief"] = (folder / "interview_brief.md").is_file()
        item["has_recruiter"] = (folder / "recruiter_contact.md").is_file()
        found.append(item)
    return found
