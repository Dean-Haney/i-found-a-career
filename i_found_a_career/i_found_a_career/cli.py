from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import QUEUE_STATES, make_job_id, now_iso, queue_file, read_json, write_json_atomic


DIRECTORIES = [
    "00_profile", "00_profile/source_documents", "00_profile/versions",
    "01_baseline_resume", "02_search_profiles", "03_job_queue/records", "03_job_queue/new",
    "03_job_queue/saved", "03_job_queue/passed", "03_job_queue/apply",
    "03_job_queue/reconsider", "03_job_queue/never", "03_job_queue/expired", "03_job_queue/closed", "03_job_queue/archived", "03_job_queue/merged",
    "04_applications", "05_interviews", "06_outcomes", "07_agent_logs", "08_templates",
    "09_job_inbox/incoming", "09_job_inbox/processed", "09_job_inbox/rejected",
    "10_agent_tasks/preparation_requests", "10_agent_tasks/preparation_results",
    "10_agent_tasks/completed", "10_agent_tasks/rejected",
    "11_contact_directory/companies", "config", "tests"
]


def project_root(value: str | None) -> Path:
    return Path(value).resolve() if value else Path(__file__).resolve().parents[1]


def initialize(root: Path) -> None:
    for relative in DIRECTORIES:
        (root / relative).mkdir(parents=True, exist_ok=True)
    print(f"Ready: {root}")


def add_job(root: Path, args) -> str:
    from .fetcher import read_description

    description = read_description(args.description_file, args.url)
    job_id = make_job_id(args.company, args.title, args.requisition or "", args.url or description[:500])
    existing = queue_file(root, job_id)
    if existing:
        raise ValueError(f"Duplicate job already exists in queue: {existing}")
    job = {
        "job_id": job_id, "created_at": now_iso(), "status": "new", "title": args.title.strip(),
        "company": args.company.strip(), "requisition": (args.requisition or "").strip(),
        "location": (args.location or "").strip(), "compensation": (args.compensation or "").strip(),
        "source_url": (args.url or "").strip(), "description": description,
    }
    write_json_atomic(root / "03_job_queue" / "new" / f"{job_id}.json", job)
    from .job_snapshot import capture_job_snapshot
    capture_job_snapshot(root, job, description, "description_file" if args.description_file else "source_url_fetch")
    print(f"Added {job_id}: {job['title']} at {job['company']}")
    return job_id


def intake(root: Path) -> None:
    print("I FOUND A CAREER - NEW JOB")
    title = input("Job title: ").strip()
    company = input("Company: ").strip()
    requisition = input("Requisition number (optional): ").strip()
    location = input("Location / remote status (optional): ").strip()
    compensation = input("Compensation (optional): ").strip()
    url = input("Job URL (leave blank if using a text file): ").strip()
    description_file = ""
    if not url:
        description_file = input("Path to saved job-description text file: ").strip().strip('"')
    args = argparse.Namespace(title=title, company=company, requisition=requisition,
                              location=location, compensation=compensation, url=url,
                              description_file=description_file or None)
    add_job(root, args)


def list_jobs(root: Path) -> None:
    rows = []
    for state in sorted(QUEUE_STATES):
        for path in sorted((root / "03_job_queue" / state).glob("*.json")):
            job = read_json(path)
            rows.append((state.upper(), job["job_id"], job["title"], job["company"]))
    if not rows:
        print("No jobs in queue.")
        return
    for state, job_id, title, company in rows:
        print(f"{state:8} {job_id}  {title} | {company}")


def decide(root: Path, job_id: str, decision: str) -> None:
    source = queue_file(root, job_id)
    if not source:
        raise FileNotFoundError(f"Unknown job ID: {job_id}")
    job = read_json(source)
    job["status"] = decision
    job["decision_at"] = now_iso()
    if decision == "passed":
        job["passed_at"] = now_iso()
        job["pass_count"] = int(job.get("pass_count", 0)) + 1
        job["reconsider_after"] = (datetime.now(timezone.utc) + timedelta(days=21)).date().isoformat()
    elif decision == "never":
        job["never_at"] = now_iso()
    target = root / "03_job_queue" / decision / source.name
    write_json_atomic(target, job)
    if target != source:
        source.unlink()
    print(f"{job_id} -> {decision.upper()}")


def prepare(root: Path, job_id: str) -> None:
    from .preparation_queue import request_preparation

    source = queue_file(root, job_id)
    if not source:
        raise FileNotFoundError(f"Unknown job ID: {job_id}")
    job = read_json(source)
    if job["status"] != "apply":
        raise ValueError("Choose APPLY first: career.ps1 decide JOB_ID apply")
    path = request_preparation(root, job, False)
    print(f"Preparation requested for the ChatGPT agent: {path}")


def open_job(root: Path, job_id: str) -> None:
    applied = root / "APPLIED"
    matches = [p for p in applied.iterdir() if p.is_dir() and job_id in p.name] if applied.exists() else []
    if not matches:
        source = queue_file(root, job_id)
        if not source:
            raise FileNotFoundError(f"Unknown job ID: {job_id}")
        job = read_json(source)
        from .storage import application_folder_name
        candidate = root / "APPLIED" / application_folder_name(job)
        if candidate.exists():
            matches = [candidate]
    if not matches:
        raise FileNotFoundError("No prepared application folder exists for that job.")
    os.startfile(matches[0])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="I FOUND A CAREER")
    parser.add_argument("--root")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("install-defaults")
    sub.add_parser("intake")
    sub.add_parser("list")
    add = sub.add_parser("add")
    add.add_argument("--title", required=True)
    add.add_argument("--company", required=True)
    add.add_argument("--requisition")
    add.add_argument("--location")
    add.add_argument("--compensation")
    add.add_argument("--url")
    add.add_argument("--description-file")
    choice = sub.add_parser("decide")
    choice.add_argument("job_id")
    choice.add_argument("decision", choices=["apply", "saved", "passed", "reconsider", "never", "expired", "closed"])
    prep = sub.add_parser("prepare")
    prep.add_argument("job_id")
    opener = sub.add_parser("open")
    opener.add_argument("job_id")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    root = project_root(args.root)
    try:
        initialize(root)
        if args.command == "install-defaults":
            from .setup_defaults import install_defaults, missing_for_first_run
            for line in install_defaults(root): print(line)
            for relative in missing_for_first_run(root): print(f"STILL NEEDED: {relative} (see SETUP.md)")
        elif args.command == "intake": intake(root)
        elif args.command == "add": add_job(root, args)
        elif args.command == "list": list_jobs(root)
        elif args.command == "decide": decide(root, args.job_id, args.decision)
        elif args.command == "prepare": prepare(root, args.job_id)
        elif args.command == "open": open_job(root, args.job_id)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
