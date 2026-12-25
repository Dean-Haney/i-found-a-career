"""USAJOBS Search API (https://developer.usajobs.gov/) into the existing inbox. Run by hand; nothing schedules it.

python -m i_found_a_career.usajobs --root .           shows what it found
python -m i_found_a_career.usajobs --root . --apply   writes an inbox file for the normal import and deduplication

Needs environment variables USAJOBS_API_KEY and USAJOBS_EMAIL (the address the key was requested with).
Pay is not filtered: the search profile treats the pay figure as a target, not a minimum.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

from .search_settings import SearchSettings, settings_for
from .storage import write_json_atomic

ENDPOINT = "https://data.usajobs.gov/api/Search"

def to_job(item: dict) -> dict | None:
    d = item.get("MatchedObjectDescriptor") or {}
    details = (d.get("UserArea") or {}).get("Details") or {}
    duties = details.get("MajorDuties") or []
    text = "\n\n".join(x for x in [details.get("JobSummary", ""), "\n".join(duties) if isinstance(duties, list) else duties,
                                    d.get("QualificationSummary", "")] if x)
    if not (d.get("PositionTitle") and d.get("PositionURI") and text):
        return None
    pay = (d.get("PositionRemuneration") or [{}])[0]
    compensation = ("%s - %s %s" % (pay.get("MinimumRange", ""), pay.get("MaximumRange", ""), pay.get("Description") or pay.get("RateIntervalCode", ""))).strip(" -")
    paths = details.get("HiringPath") or []
    if paths:
        text += "\n\nHiring paths listed by USAJOBS: " + ", ".join(paths)
    if d.get("ApplicationCloseDate"):
        text += "\n\nApplications close: " + d["ApplicationCloseDate"][:10]
    return {"title": d["PositionTitle"], "company": d.get("OrganizationName") or d.get("DepartmentName") or "Federal agency",
            "location": d.get("PositionLocationDisplay", ""), "compensation": compensation or "Not listed",
            "requisition": d.get("PositionID", ""), "source_url": d["PositionURI"], "description": text,
            "match_reason": "Found by the USAJOBS keyword search; not yet scored."}


def search(days: int = 7, limit: int = 15, opener=urllib.request.urlopen, *, settings: SearchSettings) -> list[dict]:
    key, email = os.environ.get("USAJOBS_API_KEY"), os.environ.get("USAJOBS_EMAIL")
    if not key or not email:
        raise RuntimeError("Set USAJOBS_API_KEY and USAJOBS_EMAIL first. Request a key at https://developer.usajobs.gov/apirequest/")
    jobs: dict[str, dict] = {}
    for keyword in settings.usajobs_api_keywords:
        for place in settings.usajobs_api_places:
            params = {"Keyword": keyword, "DatePosted": days, "ResultsPerPage": 25, **place}
            request = urllib.request.Request(ENDPOINT + "?" + urllib.parse.urlencode(params),
                                             headers={"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key})
            try:
                with opener(request, timeout=60) as response:
                    data = json.load(response)
            except urllib.error.URLError as exc:
                raise RuntimeError(f"USAJOBS request failed: {getattr(exc, 'code', '') or exc.reason}") from None
            for item in (data.get("SearchResult") or {}).get("SearchResultItems", []):
                job = to_job(item)
                if job:
                    jobs.setdefault(job["source_url"], job)
    return list(jobs.values())[:limit]


def write_inbox_file(root: Path, jobs: list[dict]) -> Path:
    path = root / "09_job_inbox" / "incoming" / f"{date.today().isoformat()}_usajobs_shortlist.json"
    write_json_atomic(path, {"schema_version": 1, "run_date": date.today().isoformat(),
                             "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                             "producer": "usajobs_api", "jobs": jobs})
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="i_found_a_career.usajobs")
    ap.add_argument("--root", required=True)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    try:
        jobs = search(a.days, a.limit, settings=settings_for(Path(a.root).resolve()))
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for job in jobs:
        print(f"{job['title']} | {job['company']} | {job['location']}\n    {job['source_url']}")
    if a.apply and jobs:
        print("Inbox file written:", write_inbox_file(Path(a.root).resolve(), jobs))
    print(f"{len(jobs)} posting(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
