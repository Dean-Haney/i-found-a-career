from __future__ import annotations

import json
import hashlib
import re
import shutil
from pathlib import Path

from .models import PreparationResult
from .package_writer import create_application_package
from .prompt_rules import PromptRules, default_rules, load_prompt_rules
from .storage import application_folder_name, now_iso, queue_file, read_json, write_json_atomic


def request_preparation(root: Path, job: dict, include_cover_letter: bool) -> Path:
    from .job_snapshot import description_is_complete, posting_closed_reason
    if closed := posting_closed_reason(root, job):
        raise ValueError(f"POST CLOSED - application preparation is blocked. {closed}")
    if not description_is_complete(root, job):
        raise ValueError("Add the full job description before building the application package.")
    destination = root / "10_agent_tasks" / "preparation_requests" / f"{job['job_id']}.json"
    prompt_path = destination.with_suffix(".prompt.txt")
    profile_path = root / "00_profile" / "verified_experience.json"
    profile = read_json(profile_path) if profile_path.exists() else {}
    preferences_path = root / "00_profile" / "work_preferences.json"
    preferences = read_json(preferences_path) if preferences_path.exists() else {}
    from .job_snapshot import ensure_legacy_snapshot, snapshot_description
    ensure_legacy_snapshot(root, job)
    preparation_job = dict(job)
    preparation_job["description"] = snapshot_description(root, job)
    from .job_packet import load_job_packet
    packet = load_job_packet(root, preparation_job)
    rules = load_prompt_rules(root)
    prompt_path.write_text(_build_prompt(packet, profile, preferences, include_cover_letter, rules), encoding="utf-8")
    write_json_atomic(destination, {
        "schema_version": 1, "task": "prepare_application_package",
        "job_id": job["job_id"], "requested_at": now_iso(),
        "include_cover_letter": include_cover_letter, "prompt_rules_source": rules.source, "status": "pending",
        "description_sha256": hashlib.sha256(preparation_job["description"].encode("utf-8")).hexdigest(),
        "human_review_required": True,
        "prompt_file": str(prompt_path.relative_to(root)).replace("\\", "/"),
    })
    return destination


def _rule(rules: PromptRules, name: str) -> list[str]:
    text = rules.blocks.get(name)
    return [text] if text else []


def _build_prompt(job_packet: dict, profile: dict, preferences: dict, include_cover_letter: bool,
                  rules: PromptRules | None = None) -> str:
    rules = rules or default_rules()
    schema = PreparationResult.model_json_schema()
    return "\n".join([
        "Prepare a factual application package for I FOUND A CAREER.",
        "Return ONLY one valid JSON object. Do not use Markdown fences or commentary.",
        "Every resume bullet must cite one or more source_fact_ids from the SAME experience role.",
        "RESUME HISTORY INVARIANT: include EVERY experience role from APPROVED FACTUAL PROFILE in resume.roles exactly once, in the same chronological order. Do not omit an employer or position because it is less relevant to this job.",
        "Targeting changes emphasis and wording, not career history. Tailor the headline, summary, competencies, and role bullets to the job description using its terminology only where the approved facts support that wording. Less-relevant roles may be concise, but must remain present with at least one factual bullet.",
        *_rule(rules, "workflow_invariant"),
        *_rule(rules, "ai_system_rules"),
        "Employer, title, dates, and location come from the approved factual profile and are immutable. Never manufacture a keyword match.",
        "You may tighten wording and emphasize relevant facts, but never invent tools, duties, dates, metrics, credentials, or experience.",
        "Treat gaps honestly. Nothing is being submitted automatically.",
        *_rule(rules, "job_language"),
        "MATCH CONTRACT: CANONICAL JOB PACKET may contain both a legacy match object and the newer pre_application_match object.",
        "If pre_application_match is NON-NULL, copy pre_application_match EXACTLY into result.match. Do not rescore it.",
        "If pre_application_match is NULL or absent, IGNORE the legacy CANONICAL JOB PACKET match object for result.match and create a complete current MatchAnalysis from the job description, approved factual profile, and work preferences.",
        "A current result.match MUST always contain exactly the required current fields: score, recommendation, strengths, gaps, risks, rationale. Never return the legacy {reason, gaps} object as result.match.",
        f"Cover letter requested: {str(include_cover_letter).lower()}. If false, return an empty cover_letter string.",
        *([
            "COVER LETTER FOUNDATION V1: These instructions apply only to cover_letter. They do not change the resume, match, or interview requirements.",
            "Write a concise, professional letter in a direct, conversational voice. Connect the employer's stated needs to relevant evidence rather than repeating the resume.",
            *_rule(rules, "cover_wording"),
            "OPENING: When the supplied job description supports two clear, connected priorities, acknowledge those priorities and connect them to one relevant candidate contribution. If the description is missing, thin, or unclear, use a plain opening naming the role, company, and one relevant contribution; do not invent priorities.",
            *_rule(rules, "cover_evidence"),
            "BODY: Present three concise, labeled strength bullets, each connecting a posting requirement to verified experience. Avoid repeating the opening example; use fewer bullets if three distinct, supported connections are unavailable.",
            "CLOSING: Include exactly one invitation to discuss fit, tied to the posting's priorities. If a material requirement is not documented in the approved profile, frame the discussion around the expected responsibilities without claiming that experience or declaring the candidate incapable. If no material gap is identified, reference only the role's priorities; do not invent gaps.",
            "LOGISTICS: Mention location or availability only when relevant and supported by the supplied facts or preferences. Finish with a simple thank-you and sign-off.",
            "PROHIBITIONS: Do not invent employer problems, internal conditions, outcomes, metrics, clients, or experience. Do not guarantee accuracy, results, or performance. Do not imply independent projects served executives or clients without supporting facts. Avoid generic interest statements, inflated praise, repeated selling points, and repeated invitations.",
            *_rule(rules, "cover_final_review"),
        ] if include_cover_letter else []),
        "", "CANONICAL JOB PACKET:", json.dumps(job_packet, ensure_ascii=False, indent=2),
        "", "APPROVED FACTUAL PROFILE:", json.dumps(profile, ensure_ascii=False, indent=2),
        "", "WORK PREFERENCES:", json.dumps(preferences, ensure_ascii=False, indent=2),
        "", "REQUIRED JSON SCHEMA:", json.dumps(schema, ensure_ascii=False, indent=2),
    ])


def preparation_prompt(root: Path, job_id: str) -> str:
    path = root / "10_agent_tasks" / "preparation_requests" / f"{job_id}.prompt.txt"
    if not path.exists():
        raise FileNotFoundError("Preparation prompt not found. Request preparation again.")
    _check_request_description(root, job_id)
    return path.read_text(encoding="utf-8")


def _check_request_description(root: Path, job_id: str) -> None:
    request = root / "10_agent_tasks" / "preparation_requests" / f"{job_id}.json"
    source = queue_file(root, job_id)
    if not request.exists() or not source:
        return
    from .job_snapshot import description_is_complete, read_snapshot_metadata
    job = read_json(source)
    if not description_is_complete(root, job):
        raise ValueError("Add the full employer posting and request preparation again.")
    data = read_json(request)
    expected = data.get("description_sha256")
    metadata = read_snapshot_metadata(root, job_id) or {}
    if not expected and metadata.get("enriched_at") and data.get("requested_at", "") <= metadata["enriched_at"]:
        raise ValueError("The employer posting changed after this request. Request preparation again before using its answer.")
    if expected:
        from .job_snapshot import snapshot_description
        actual = hashlib.sha256(snapshot_description(root, job).encode("utf-8")).hexdigest()
        if actual != expected:
            raise ValueError("The employer posting changed after this request. Request preparation again before using its answer.")


def _validate_sources(profile: dict, result: PreparationResult) -> None:
    facts_by_experience = {
        item["id"]: {fact["id"] for fact in item["facts"]}
        for item in profile["experience"]
    }
    canonical_ids = [item["id"] for item in profile["experience"]]
    generated_ids = [role.experience_id for role in result.resume.roles]
    duplicates = sorted({role_id for role_id in generated_ids if generated_ids.count(role_id) > 1})
    if duplicates:
        raise ValueError(f"Resume contains duplicate experience IDs: {duplicates}")
    missing = [role_id for role_id in canonical_ids if role_id not in generated_ids]
    if missing:
        raise ValueError(
            "Resume omitted canonical experience role(s): " + ", ".join(missing)
            + ". Targeting may change emphasis, but it may not delete career history."
        )
    if generated_ids != canonical_ids:
        raise ValueError("Resume experience roles are not in canonical chronological order.")

    for role in result.resume.roles:
        if role.experience_id not in facts_by_experience:
            raise ValueError(f"Unknown experience ID: {role.experience_id}")
        if not role.bullets:
            raise ValueError(f"Resume role {role.experience_id} must retain at least one factual bullet.")
        for bullet in role.bullets:
            unknown = set(bullet.source_fact_ids) - facts_by_experience[role.experience_id]
            if unknown:
                raise ValueError(
                    f"Resume bullet for {role.experience_id} cited unknown or cross-role fact IDs: {sorted(unknown)}"
                )


def submit_preparation_result(root: Path, job_id: str, raw: str) -> Path:
    _check_request_description(root, job_id)
    value = (raw or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        value = fenced.group(1).strip()
    value = _normalize_markdown_json(value)
    if not value:
        raise ValueError("Paste or upload the JSON result from your AI assistant.")
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"The preparation result is not valid JSON: {exc.msg} at line {exc.lineno}.") from exc
    result = PreparationResult.model_validate(payload)
    profile = read_json(root / "00_profile" / "verified_experience.json")
    _validate_sources(profile, result)
    result_path = root / "10_agent_tasks" / "preparation_results" / f"{job_id}.json"
    write_json_atomic(result_path, result.model_dump())
    folder = finalize_result(root, job_id)
    if folder is None:
        raise RuntimeError("The validated preparation result could not be finalized.")
    return folder


def _normalize_markdown_json(value: str) -> str:
    """Repair only common Markdown escapes before strict JSON validation.

    GPT sometimes backslash-escapes JSON punctuation while copying a response
    from a Markdown-rendered message. These escapes are invalid in JSON, but
    removing them is unambiguous for the affected punctuation. Markdown links
    are reduced to their visible text; contact data is still validated by the
    normal application rules afterward.
    """
    value = re.sub(r"\\([_:\[\]])", r"\1", value)
    value = re.sub(r"\[([^\]]+)\]\(mailto:[^)]+\)", r"\1", value)
    return value


def finalize_result(root: Path, job_id: str) -> Path | None:
    _check_request_description(root, job_id)
    source = queue_file(root, job_id)
    if not source:
        raise FileNotFoundError(f"Unknown job ID: {job_id}")
    job = read_json(source)
    from .job_snapshot import ensure_legacy_snapshot, snapshot_description
    ensure_legacy_snapshot(root, job)
    job["description"] = snapshot_description(root, job)
    folder = root / "APPLIED" / application_folder_name(job)
    if (folder / "preparation_result.json").exists():
        return folder
    request_path = root / "10_agent_tasks" / "preparation_requests" / f"{job_id}.json"
    result_path = root / "10_agent_tasks" / "preparation_results" / f"{job_id}.json"
    if not result_path.exists():
        return None
    request_data = read_json(request_path) if request_path.exists() else {"include_cover_letter": True}
    result = PreparationResult.model_validate(read_json(result_path))
    _validate_sources(read_json(root / "00_profile" / "verified_experience.json"), result)
    try:
        folder = create_application_package(root, job, result, bool(request_data.get("include_cover_letter")))
    except Exception:
        building = folder.with_name(f".{folder.name}.building")
        if building.exists():
            shutil.rmtree(building)
        raise
    completed = root / "10_agent_tasks" / "completed"
    completed.mkdir(parents=True, exist_ok=True)
    if request_path.exists():
        shutil.move(str(request_path), completed / f"{job_id}.request.json")
    prompt_path = request_path.with_suffix(".prompt.txt")
    if prompt_path.exists():
        shutil.move(str(prompt_path), completed / f"{job_id}.prompt.txt")
    shutil.move(str(result_path), completed / f"{job_id}.result.json")
    return folder
