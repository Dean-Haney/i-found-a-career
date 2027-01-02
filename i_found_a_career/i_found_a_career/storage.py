from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


QUEUE_STATES = {"new", "saved", "passed", "reconsider", "never", "apply", "expired", "closed", "archived", "merged"}


def slug(value: str, limit: int = 60) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", value.strip()).strip("_")
    return (cleaned or "Unknown")[:limit]


def make_job_id(company: str, title: str, requisition: str, source_url: str) -> str:
    seed = "|".join([company.strip().lower(), title.strip().lower(), requisition.strip().lower(), source_url.strip().lower()])
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def pacific_date(value: str | datetime | None = None) -> str:
    """Return YYYY-MM-DD in US Pacific time without external tzdata."""
    if value is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return ""
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw[:10]
    if dt.tzinfo is None:
        return dt.date().isoformat()
    utc = dt.astimezone(timezone.utc)
    def nth_sunday(year: int, month: int, n: int) -> int:
        first = datetime(year, month, 1, tzinfo=timezone.utc)
        return 1 + ((6 - first.weekday()) % 7) + 7 * (n - 1)
    year = utc.year
    dst_start = datetime(year, 3, nth_sunday(year, 3, 2), 10, tzinfo=timezone.utc)
    dst_end = datetime(year, 11, nth_sunday(year, 11, 1), 9, tzinfo=timezone.utc)
    hours = -7 if dst_start <= utc < dst_end else -8
    return (utc + timedelta(hours=hours)).date().isoformat()


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    temp.replace(path)


def queue_file(root: Path, job_id: str) -> Path | None:
    for state in QUEUE_STATES:
        candidate = root / "03_job_queue" / state / f"{job_id}.json"
        if candidate.exists():
            return candidate
    return None


def application_folder_name(job: dict[str, Any]) -> str:
    date = job.get("decision_at", job["created_at"])[:10]
    req = slug(job.get("requisition") or job["job_id"], 30)
    return f"{date}_{slug(job['title']).upper()}_{slug(job['company']).upper()}_{req.upper()}"
