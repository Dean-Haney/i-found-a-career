"""Hand unscored finds to the scheduled AI search through the inbox folder it already uses, and attach valid scores.

The app writes scoring_request.json (versioned, stable job ids). The scheduled task answers with
YYYY-MM-DD_scoring_result.json. A score is attached only to the job it was asked for, only while that job is still unscored,
and only when it passes the same checks as a pasted score. Reading a result twice changes nothing. The exact task
instruction is in SCORING_HANDOFF.md."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import application_folder_name, now_iso, queue_file, read_json, write_json_atomic

REQUEST_NAME = "scoring_request.json"
RESULT_GLOB = "*_scoring_result*.json"
REQUEST_SCHEMA, RESULT_SCHEMA = "ifac.scoring_request/1", "ifac.scoring_result/1"
STATE = Path("07_agent_logs") / "scoring_queue.json"
BATCH = 10
RESEND_DAYS = 4


def _state(root: Path) -> dict:
    path = root / STATE
    return read_json(path) if path.is_file() else {"jobs": {}, "processed": []}


def _text_hash(root: Path, job: dict) -> str:
    from .job_snapshot import snapshot_description
    return hashlib.sha256(snapshot_description(root, job).encode("utf-8")).hexdigest()


def _sent(root: Path, job: dict) -> bool:
    if not job.get("created_at"):               # no application folder can exist for it
        return False
    status = root / "APPLIED" / application_folder_name(job) / "application_status.json"
    return status.is_file() and bool(read_json(status).get("submitted"))


def _answers_current_text(root: Path, job: dict, entry: dict, request_id: str) -> bool:
    """An answer counts only if the task was given the posting text the record holds now."""
    asked_about = (entry.get("texts") or {}).get(request_id)
    if asked_about:
        return asked_about == _text_hash(root, job)
    from .job_snapshot import read_snapshot_metadata           # requests written before the text was recorded
    changed = (read_snapshot_metadata(root, job["job_id"]) or {}).get("enriched_at", "")
    return not changed or changed <= entry.get("sent_at", "")


def _eligible(root: Path) -> list[dict]:
    """Unscored finds that pass the geography rules, and any open job whose score was made from less than the posting now saved.
    Both need enough posting text to judge."""
    from . import geo
    from .inbox import NOT_THE_SCHEDULED_TASK
    from .job_snapshot import description_is_complete, posting_closed_reason, score_is_stale
    from .local_search import job_verdict
    from .search_settings import settings_for
    settings = settings_for(root) if geo.saved(root) else None
    found = []
    for state in ("new", "reconsider", "saved", "apply"):
        for path in (root / "03_job_queue" / state).glob("*.json"):
            job = read_json(path)
            outdated = score_is_stale(root, job)
            unscored = (not job.get("pre_application_match") and job.get("discovered_by") in NOT_THE_SCHEDULED_TASK
                        and state in ("new", "reconsider"))
            if not (unscored or outdated) or (outdated and _sent(root, job)):
                continue
            if not outdated and settings is not None and job_verdict(job, settings)[0] != "ok":
                continue
            if not description_is_complete(root, job) or posting_closed_reason(root, job):
                continue
            found.append(job)
    return sorted(found, key=lambda j: (j.get("first_seen", ""), j["job_id"]), reverse=True)


def check_result(root: Path, job: dict, item: dict) -> tuple[dict, str]:
    """(match, '') or ({}, why it is refused)."""
    from .batch_scoring import prohibited_hits
    from .models import MatchAnalysis
    from .pre_application_scoring import expected_recommendation
    if str(item.get("source_url", "")).rstrip("/") != str(job.get("source_url", "")).rstrip("/"):
        return {}, "the result names a different posting"
    try:
        match = MatchAnalysis.model_validate({k: item[k] for k in MatchAnalysis.model_fields}).model_dump()
    except Exception as exc:
        return {}, f"not a valid score: {type(exc).__name__}"
    if match["recommendation"] != expected_recommendation(match["score"]):
        return {}, "the recommendation does not follow from the score"
    hits = prohibited_hits(match, root)
    return ({}, hits[0]) if hits else (match, "")


def import_results(root: Path, inbox: Path, state: dict) -> dict:
    from .job_packet import load_job_packet
    from .job_snapshot import score_is_stale, snapshot_description
    from .pre_application_scoring import SCORING_RUBRIC_VERSION
    totals = {"scored": 0, "rejected": 0, "ignored": 0}
    for path in sorted(inbox.glob(RESULT_GLOB)):
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError):
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in state["processed"] or not isinstance(data, dict) or data.get("schema") != RESULT_SCHEMA:
            continue
        for item in data.get("results") or []:
            entry = state["jobs"].get(str(item.get("job_id", "")))
            source = queue_file(root, str(item.get("job_id", ""))) if entry else None
            if not entry or entry["status"] != "waiting" or data.get("request_id") not in entry.get("request_ids", [entry["request_id"]]) or not source:
                totals["ignored"] += 1
                continue
            job = read_json(source)
            if _sent(root, job):                            # the application has gone: its score and history stay as they are
                entry["status"] = "sent"
                totals["ignored"] += 1
                continue
            if job.get("pre_application_match") and not score_is_stale(root, job):
                entry["status"] = "scored"
                totals["ignored"] += 1
                continue
            if not _answers_current_text(root, job, entry, data["request_id"]):
                totals["ignored"] += 1                      # the posting changed since; the new text is asked about instead
                continue
            match, problem = check_result(root, job, item)
            if problem:
                entry.update(status="rejected", reason=problem, rejections=entry.get("rejections", 0) + 1)
                totals["rejected"] += 1
                continue
            if job.get("pre_application_match"):                # the earlier score is kept
                job.setdefault("pre_application_match_history", []).append({
                    "match": job["pre_application_match"], "scored_at": job.get("pre_application_scored_at", ""),
                    "description_sha256": job.get("pre_application_description_sha256", ""), "replaced_at": now_iso()})
            job.update(pre_application_description_sha256=hashlib.sha256(snapshot_description(root, job).encode("utf-8")).hexdigest(),
                       pre_application_match=match, pre_application_match_source="scheduled_task_queue",
                       pre_application_scored_at=now_iso(), scoring_rubric_version=SCORING_RUBRIC_VERSION)
            write_json_atomic(source, job)
            load_job_packet(root, job)
            entry["status"] = "scored"
            totals["scored"] += 1
        state["processed"].append(digest)
    return totals


def write_request(root: Path, inbox: Path, state: dict, now: datetime) -> int:
    """Keep up to BATCH jobs waiting; rewrite the request only when the list changes. Returns how many are in it."""
    from .job_snapshot import snapshot_description
    jobs = {j["job_id"]: j for j in _eligible(root)}
    cutoff = (now - timedelta(days=RESEND_DAYS)).isoformat()
    hashes = {i: _text_hash(root, j) for i, j in jobs.items()}

    def changed(i: str) -> bool:
        entry = state["jobs"].get(i, {})
        last = (entry.get("texts") or {}).get(entry.get("request_id"))
        return bool(last) and last != hashes[i]

    waiting = [i for i, e in state["jobs"].items()
               if e["status"] == "waiting" and i in jobs and e["sent_at"] > cutoff and not changed(i)]
    fresh = [i for i in jobs if i not in waiting and (changed(i) or state["jobs"].get(i, {}).get("rejections", 0) < 2)][:max(0, BATCH - len(waiting))]
    ids = waiting + fresh
    target = inbox / REQUEST_NAME
    if not ids or (not fresh and target.is_file()):
        return len(ids)
    request_id = uuid.uuid4().hex[:12]
    rubric = root / "config" / "pre_application_scoring_rubric.txt"
    preferences = root / "00_profile" / "work_preferences.json"
    goals = (read_json(preferences) if preferences.is_file() else {}).get("target_roles") or []
    document = {
        "schema": REQUEST_SCHEMA, "request_id": request_id, "created_at": now.isoformat(timespec="seconds"),
        "career_goals": goals,          # context only: the rubric scores the work, not the title
        "rubric": rubric.read_text(encoding="utf-8") if rubric.is_file() else "",
        "jobs": [{"job_id": i, "source_url": jobs[i].get("source_url", ""), "title": jobs[i].get("title", ""),
                  "company": jobs[i].get("company", ""), "location": jobs[i].get("location", ""),
                  "compensation": jobs[i].get("compensation", ""), "description": snapshot_description(root, jobs[i])[:12000]} for i in ids],
    }
    temp = inbox / (REQUEST_NAME + ".tmp")
    temp.write_text(json.dumps(document, indent=1, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    for i in ids:
        earlier = state["jobs"].get(i, {})
        asked = earlier.get("request_ids") or ([earlier["request_id"]] if earlier.get("request_id") else [])
        texts = {**(earlier.get("texts") or {}), request_id: hashes[i]}
        state["jobs"][i] = {**earlier, "texts": {k: texts[k] for k in list(texts)[-10:]}, "status": "waiting", "request_id": request_id, "request_ids": (asked + [request_id])[-10:],
                            "sent_at": now.isoformat()}          # an answer to an earlier request for this job still counts
    return len(ids)


def sync(root: Path, now: datetime | None = None) -> dict:
    """Read any results, then top up the request. Without an inbox folder nothing happens and Get Score remains."""
    from .feedback import drive_inbox_path
    root = Path(root)
    inbox = drive_inbox_path(root)
    if inbox is None or not inbox.is_dir():
        return {"status": "no inbox"}
    state = _state(root)
    totals = import_results(root, inbox, state)
    totals["waiting"] = write_request(root, inbox, state, now or datetime.now(timezone.utc))
    write_json_atomic(root / STATE, state)
    return {"status": "ok", **totals}


def waiting_ids(root: Path) -> set[str]:
    return {i for i, e in _state(Path(root))["jobs"].items() if e["status"] == "waiting"}
