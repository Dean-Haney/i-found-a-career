"""Central pre-application scoring gate.

Every opportunity, regardless of source, passes through this gate before the
application decision. A job that arrived with a validated pre_application_match
(e.g. the morning shortlist) is preserved as-is. A job without one is SCORING
REQUIRED and is scored through the manual ChatGPT handoff (no paid API).
Scoring never prepares an application.
"""
from __future__ import annotations

import json
import hashlib
import re
from pathlib import Path

from .models import MatchAnalysis
from .storage import now_iso, queue_file, read_json, write_json_atomic

RUBRIC_RELATIVE_PATH = Path("config") / "pre_application_scoring_rubric.txt"
SCORING_RUBRIC_VERSION = "V1"


def expected_recommendation(score: int) -> str:
    if score >= 88:
        return "APPLY_FIRST"
    if score >= 75:
        return "APPLY"
    if score >= 60:
        return "SAVE"
    return "PASS"


def scoring_required(job: dict) -> bool:
    return not job.get("pre_application_match")


def reviewed_examples(root: Path) -> list[str]:
    """Judgement examples a person approved: the generic ones shipped with the app, then this installation's own. A file or entry
    without "approved": true is never sent; a model's output does not become an example by itself."""
    files = [Path(root) / "config" / "defaults" / "reviewed_examples.default.json",
             *sorted((Path(root) / "00_profile" / "reviewed_examples").glob("*.json"))]
    kept = []
    for path in files:
        if not path.is_file():
            continue
        data = read_json(path)
        for entry in data.get("examples", [data]) if isinstance(data, dict) else []:
            if entry.get("approved") is True and entry.get("lesson"):
                kept.append(f"- {entry.get('situation', '')}: {entry['lesson']}".replace("- : ", "- "))
    if not kept:
        return []
    return ["", "REVIEWED EXAMPLES (how to judge; they are not facts about this candidate):", *kept]


def scoring_prompt(root: Path, job: dict) -> str:
    from .job_snapshot import description_is_complete, ensure_legacy_snapshot, snapshot_description
    from .job_snapshot import score_is_stale
    if not scoring_required(job) and not score_is_stale(root, job):
        raise ValueError("This job already has a pre-application score. It is preserved, not rescored.")
    from .job_snapshot import posting_closed_reason
    if closed := posting_closed_reason(root, job):
        raise ValueError(f"POST CLOSED - scoring is blocked. {closed}")
    if not description_is_complete(root, job):
        raise ValueError("Add the full job description before scoring.")
    ensure_legacy_snapshot(root, job)
    rubric_path = root / RUBRIC_RELATIVE_PATH
    if not rubric_path.exists():
        raise FileNotFoundError(f"Scoring rubric not found: {rubric_path}")

    def load(name: str) -> dict:
        path = root / "00_profile" / name
        return read_json(path) if path.exists() else {}

    job_facts = {
        "title": job.get("title", ""), "company": job.get("company", ""),
        "location": job.get("location", ""), "compensation": job.get("compensation", ""),
        "requisition": job.get("requisition", ""), "source_url": job.get("source_url", ""),
    }
    return "\n".join([
        f"Score this job opportunity for I FOUND A CAREER using Scoring Rubric {SCORING_RUBRIC_VERSION}. This is the PRE-APPLICATION decision score only.",
        "Do NOT prepare a resume, cover letter, interview material, or any application content.",
        "Return ONLY one valid JSON object matching REQUIRED JSON SCHEMA. No Markdown fences, no commentary.",
        "", "SCORING RUBRIC:", rubric_path.read_text(encoding="utf-8").strip(),
        "", "JOB FACTS:", json.dumps(job_facts, ensure_ascii=False, indent=2),
        "", "FULL JOB DESCRIPTION:", snapshot_description(root, job),
        "", "APPROVED FACTUAL PROFILE:", json.dumps(load("verified_experience.json"), ensure_ascii=False, indent=2),
        *reviewed_examples(root),
        "", "WORK PREFERENCES:", json.dumps(load("work_preferences.json"), ensure_ascii=False, indent=2),
        "", "PROHIBITED CLAIMS:", json.dumps(load("prohibited_claims.json"), ensure_ascii=False, indent=2),
        "", "REQUIRED JSON SCHEMA:", json.dumps(MatchAnalysis.model_json_schema(), ensure_ascii=False, indent=2),
    ])


def save_pre_application_match(root: Path, job_id: str, raw: str) -> dict:
    from .preparation_queue import _normalize_markdown_json
    source = queue_file(root, job_id)
    if not source:
        raise ValueError("Job not found.")
    job = read_json(source)
    from .job_snapshot import description_is_complete, score_is_stale, snapshot_description
    if not scoring_required(job) and not score_is_stale(root, job):
        raise ValueError("This job already has a pre-application score. It is preserved, not rescored.")
    if not description_is_complete(root, job):
        raise ValueError("Add the full job description before scoring.")
    from .job_snapshot import posting_closed_reason
    if closed := posting_closed_reason(root, job):
        raise ValueError(f"POST CLOSED - scoring is blocked. {closed}")
    value = (raw or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        value = fenced.group(1).strip()
    value = _normalize_markdown_json(value)
    if not value:
        raise ValueError("Paste the JSON score returned by ChatGPT.")
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"The score is not valid JSON: {exc.msg} at line {exc.lineno}.") from exc
    match = MatchAnalysis.model_validate(payload).model_dump()
    expected = expected_recommendation(match["score"])
    if match["recommendation"] != expected:
        raise ValueError(f"Score {match['score']} requires {expected}, not {match['recommendation']} (Scoring Rubric {SCORING_RUBRIC_VERSION} thresholds).")
    if job.get("pre_application_match"):
        job.setdefault("pre_application_match_history", []).append({
            "match": job["pre_application_match"], "scored_at": job.get("pre_application_scored_at", ""),
            "description_sha256": job.get("pre_application_description_sha256", ""), "replaced_at": now_iso(),
        })
    job["pre_application_match"] = match
    job["pre_application_description_sha256"] = hashlib.sha256(snapshot_description(root, job).encode("utf-8")).hexdigest()
    job["pre_application_match_source"] = "manual_gpt_scoring"
    job["pre_application_scored_at"] = now_iso()
    job["scoring_rubric_version"] = SCORING_RUBRIC_VERSION
    write_json_atomic(source, job)
    from .job_packet import load_job_packet
    load_job_packet(root, job)
    return match
