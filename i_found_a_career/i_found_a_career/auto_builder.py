"""One-click application package: Qwen writes, deterministic checks gate, Llama audits, the existing package builder assembles.

Pipeline (strictly sequential, one model call at a time):
  preparing  existing request_preparation() -> the SAME prompt the manual GPT handoff uses (prompt rules, approved facts, schema)
  writing    builder model returns the JSON; parsed with the existing normaliser, PreparationResult and _validate_sources
  checking   package_checks (deterministic): order, caps, tool names, exact match copy, numbers, contacts, novel terms
  auditing   auditor model gets explicit rules + the approved facts + every claim; each objection must quote a real claim to count
  assembling existing finalize_result()/create_package (documents, PDFs) -> APPLIED/<folder>
Bounded retries: up to MAX_WRITES writer calls in total; audit objections that quote real text trigger at most one revision.
Honesty rules: audit objections are findings to be checked, never established rules. An objection with no matching claim is recorded
as "unmatched" and ignored. Objections that survive the revision are written into the package as AUDIT_NOTES.md for the human reviewer.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .model_client import Completion, ModelUnavailable
from .models import MatchAnalysis, PreparationResult
from .package_checks import REWRITE_FIRST, Finding, enforce_order, frame_cover_letter, generated_strings, load_check_config, prune, run_checks
from .preparation_queue import (_normalize_markdown_json, _validate_sources, finalize_result, preparation_prompt, request_preparation)
from .storage import application_folder_name, now_iso, queue_file, read_json, write_json_atomic

MAX_WRITES = 3
WRITER_EVIDENCE_RULES = """
EVIDENCE RULES FOR THIS DRAFT (checked by code after you answer):
- The job posting describes the EMPLOYER. It is never evidence about the candidate. Describe the candidate ONLY with wording and facts found in the approved
  factual profile. Do not borrow the posting's adjectives, nouns or phrases (for example self-service, scalable, reusable, enable) to describe the candidate.
- No superlatives, self-praise or intensifiers (expert, extensive, proven track record, perfectly, highly, exceptional, passionate, and similar).
- Do not add qualities to a fact: no new adjectives, adverbs or hyphenated modifiers (scalable, rigorous, real-time, end-to-end, cross-functional, reliable).
  A resume bullet restates its cited fact; you may shorten or reorder it, but not intensify or extend it.
- You may state what the employer requires, as the employer's requirement ("the role requires..."), without claiming the candidate has it.
- Never write that the candidate has a clearance, licence, language fluency, eligibility or work style unless an approved fact says so.
- If a sentence cannot be written from approved facts alone, leave it out. A shorter truthful document is correct.
"""
MAX_RESTORED_BULLETS = 2
HEARTBEAT_STALE_S = 60
_START_LOCK = threading.Lock()

AUDIT_RULES = """You are an independent fact auditor for a job-application package. You do not write or improve anything.
RULES:
1. A claim is SUPPORTED only if the APPROVED FACTS (or, for statements about the employer, the POSTING) state it or a faithful paraphrase of it.
2. A claim is UNSUPPORTED if it adds a duty, tool, employer, title, date, metric, scope, ownership or outcome that the evidence does not state.
3. Tailoring wording to the posting's terminology is allowed when the facts describe equivalent work. Style, tone and length are NOT your concern.
4. Do not invent requirements. Report only claims that break rule 2. If every claim is supported, return an empty list.
5. For every objection quote the exact words of the claim and name the claim id. Do not quote anything that is not in the claim.
Return ONLY this JSON: {"unsupported":[{"id":"<claim id>","quote":"<exact words from the claim>","reason":"<one sentence>"}]}"""


# ---------- run tracking ----------
def runs_dir(root: Path) -> Path:
    return root / "10_agent_tasks" / "build_runs"


def run_path(root: Path, job_id: str) -> Path:
    return runs_dir(root) / f"{job_id}.json"


def _pid_alive(pid: int) -> bool:
    """True only while the process is actually running. OpenProcess alone also succeeds for an exited process that something still holds a
    handle to (a child, a debugger), which kept dead builds 'Building'; the exit code must be STILL_ACTIVE."""
    if not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259     # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def read_run(root: Path, job_id: str) -> dict | None:
    path = run_path(root, job_id)
    for attempt in range(6):       # on Windows a reader can hit the instant a writer replaces the file; one more try almost always succeeds
        try:
            return read_json(path) if path.is_file() else None
        except (OSError, ValueError):
            time.sleep(0.03)
    return None


def _age(stamp: str) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return 1e9


def is_live(run: dict | None) -> bool:
    """Running AND heartbeat fresh AND the owning process still exists. Anything else is not 'Building'."""
    return bool(run and run.get("status") == "running" and _age(run.get("heartbeat_at", "")) <= HEARTBEAT_STALE_S
                and (run.get("pid") == os.getpid() or _pid_alive(run.get("pid", 0))))


def reconcile_runs(root: Path) -> list[str]:
    """Mark every stale 'running' record interrupted so a crash or restart never leaves a job stuck in Building."""
    changed = []
    directory = runs_dir(root)
    if not directory.is_dir():
        return changed
    for path in directory.glob("*.json"):
        try:
            run = read_json(path)
        except (OSError, ValueError):
            continue
        if run.get("status") == "running" and not is_live(run):
            run.update(status="interrupted", ended_at=now_iso(), error="The build was interrupted before it finished (the app restarted or stopped). "
                                                                      "Nothing was lost: no partial package exists. Click Build Application Package to start again.")
            write_json_atomic(path, run)
            changed.append(run.get("job_id", path.stem))
    return changed


def any_live_run(root: Path) -> dict | None:
    directory = runs_dir(root)
    for path in (directory.glob("*.json") if directory.is_dir() else []):
        try:
            run = read_json(path)
        except (OSError, ValueError):
            continue
        if is_live(run):
            return run
    return None


class _Run:
    def __init__(self, root: Path, job: dict, mode: str):
        self.root, self.job_id = root, job["job_id"]
        self.data = {"run_id": uuid.uuid4().hex[:12], "job_id": self.job_id, "title": job.get("title", ""), "company": job.get("company", ""),
                     "status": "running", "stage": "starting", "detail": "", "mode": mode, "pid": os.getpid(), "started_at": now_iso(),
                     "heartbeat_at": now_iso(), "writes": 0, "audits": 0, "events": [], "error": "", "folder": ""}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.flush()
        threading.Thread(target=self._beat, daemon=True).start()

    def flush(self):
        with self._lock:
            write_json_atomic(run_path(self.root, self.job_id), self.data)

    def _beat(self):
        while not self._stop.wait(5.0):
            self.data["heartbeat_at"] = now_iso()
            try:
                self.flush()
            except OSError:
                pass

    def stage(self, stage: str, detail: str = ""):
        self.data.update(stage=stage, detail=detail, heartbeat_at=now_iso())
        self.data["events"].append({"at": now_iso(), "stage": stage, "detail": detail})
        self.flush()

    def finish(self, status: str, error: str = "", folder: str = ""):
        self._stop.set()
        self.data.update(status=status, error=error, folder=folder, ended_at=now_iso(), heartbeat_at=now_iso())
        self.flush()


# ---------- helpers ----------
def repair_structure(payload: dict, profile: dict) -> tuple[dict, list[str]]:
    """Fix ONLY structural slips that change no wording and no citation: a role emitted twice is merged (bullets kept, in order), and a
    complete set of roles is put back into canonical order. Missing roles are never invented. Returns (payload, notes) for the run record."""
    notes: list[str] = []
    roles = (payload.get("resume") or {}).get("roles")
    if not isinstance(roles, list):
        return payload, notes
    merged: dict[str, dict] = {}
    for role in roles:
        if not isinstance(role, dict) or "experience_id" not in role:
            return payload, notes
        key = role["experience_id"]
        if key in merged:
            merged[key]["bullets"] = list(merged[key].get("bullets", [])) + list(role.get("bullets", []))
            notes.append(f"merged a duplicate '{key}' role entry (bullets kept in the order written)")
        else:
            merged[key] = {**role, "bullets": list(role.get("bullets", []))}
    canonical = [r["id"] for r in profile.get("experience", [])]
    for role in profile.get("experience", []):      # an omitted role is restored from the approved facts, verbatim, never written by a model
        if role["id"] not in merged and role.get("facts"):
            merged[role["id"]] = {"experience_id": role["id"],
                                  "bullets": [{"text": f["text"], "source_fact_ids": [f["id"]]} for f in role["facts"][:MAX_RESTORED_BULLETS]]}
            notes.append(f"restored omitted role '{role['id']}' from approved facts, verbatim ({min(len(role['facts']), MAX_RESTORED_BULLETS)} bullet(s))")
    ordered = list(merged)
    if set(ordered) == set(canonical) and ordered != canonical:
        ordered = canonical
        notes.append("restored canonical role order")
    elif len(ordered) != len(roles) or ordered != [r["experience_id"] for r in roles]:
        pass
    payload["resume"]["roles"] = [merged[k] for k in ordered]
    return payload, notes


def parse_result(raw: str, profile: dict, notes: list[str] | None = None) -> PreparationResult:
    value = (raw or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        value = fenced.group(1).strip()
    value = _normalize_markdown_json(value)
    if not value:
        raise ValueError("The writer returned nothing.")
    start = value.find("{")
    if start == -1:
        raise ValueError("The writer's answer contains no JSON object.")
    try:
        payload, _end = json.JSONDecoder().raw_decode(value[start:])      # the FIRST complete object; trailing commentary is ignored
    except json.JSONDecodeError as exc:
        raise ValueError(f"The writer's answer is not valid JSON: {exc.msg} at line {exc.lineno}.") from exc
    payload, repairs = repair_structure(payload, profile)
    if notes is not None:
        notes.extend(repairs)
    result = PreparationResult.model_validate(payload)
    _validate_sources(profile, result)
    return result


def _facts_block(profile: dict) -> str:
    lines = []
    for role in profile.get("experience", []):
        lines.append(f"[{role['id']}] {role.get('title', '')} | {role.get('employer') or role.get('company', '')} | {role.get('dates', '')}")
        lines += [f"  {fact['id']}: {fact['text']}" for fact in role.get("facts", [])]
    lines.append("SKILLS: " + "; ".join(profile.get("skills", [])))
    return "\n".join(lines)


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    return [p.strip() for p in parts if len(p.strip()) > 25]


def claims_of(result: PreparationResult) -> dict[str, str]:
    """Sentence-level claims: every resume bullet, each summary sentence, each cover-letter and opening sentence."""
    claims: dict[str, str] = {}
    for key, text in generated_strings(result).items():
        if key.startswith("bullet:"):
            claims[key] = text
    for i, s in enumerate(_sentences(result.resume.summary), 1):
        claims[f"summary:{i}"] = s
    for i, s in enumerate(_sentences(result.cover_letter), 1):
        claims[f"letter:{i}"] = s
    for i, s in enumerate(_sentences(result.interview_opening), 1):
        claims[f"opening:{i}"] = s
    return claims


def build_audit_prompt(result: PreparationResult, profile: dict, posting: str) -> str:
    claims = claims_of(result)
    cited = {}
    for role in result.resume.roles:
        for i, bullet in enumerate(role.bullets, 1):
            cited[f"bullet:{role.experience_id}:{i}"] = list(bullet.source_fact_ids)
    claim_lines = [f"{cid}{' (cites ' + ','.join(cited[cid]) + ')' if cid in cited else ''}: {text}" for cid, text in claims.items()]
    return "\n".join([AUDIT_RULES, "", "APPROVED FACTS (complete):", _facts_block(profile), "",
                      "POSTING (complete, for statements about the employer only):", posting, "",
                      "CLAIMS TO AUDIT:", *claim_lines, "", "Return the JSON now."])


def parse_audit(raw: str, claims: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """-> (matched objections, unmatched objections). An objection counts only if its claim id exists and its quote is inside that claim."""
    try:
        start, end = raw.find("{"), raw.rfind("}")
        items = json.loads(raw[start:end + 1]).get("unsupported", [])
    except (ValueError, AttributeError):
        raise ValueError("The auditor did not return the required JSON.") from None
    matched, unmatched = [], []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        cid, quote = str(item.get("id", "")), str(item.get("quote", "")).strip()
        text = claims.get(cid)
        entry = {"id": cid, "quote": quote, "reason": str(item.get("reason", ""))[:400]}
        if text is not None and quote and re.sub(r"\s+", " ", quote.lower()) in re.sub(r"\s+", " ", text.lower()):
            entry["claim"] = text
            matched.append(entry)
        else:
            unmatched.append(entry)
    return matched, unmatched


_STOP = {"that", "this", "with", "from", "have", "been", "will", "your", "their", "them", "they", "into", "also", "which", "while", "such",
         "than", "then", "when", "what", "where", "more", "most", "other", "about", "through", "across", "within", "using", "used", "like"}


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9+#&-]{3,}", (text or "").lower()) if w not in _STOP}


def lexical_support(claim: str, evidence: str) -> float:
    """Share of the claim's content words found in the evidence (0..1). A cheap, deterministic check of an objection, not of meaning."""
    words = _content_words(claim)
    return 1.0 if not words else len(words & _content_words(evidence)) / len(words)


def split_by_evidence(objections: list[dict], result: PreparationResult, profile: dict, posting: str, threshold: float = 0.85) -> tuple[list[dict], list[dict]]:
    """-> (open, disputed). An objection is DISPUTED when the objected claim is already (almost) entirely made of words from the evidence it
    should rest on: a bullet against the facts it cites, anything else against the whole profile plus the posting. Disputed objections are
    recorded but neither trigger a revision nor reach the reviewer's notes as if they were findings."""
    facts = {f["id"]: f["text"] for role in profile.get("experience", []) for f in role.get("facts", [])}
    cited = {f"bullet:{role.experience_id}:{i}": " ".join(facts.get(fid, "") for fid in b.source_fact_ids)
             for role in result.resume.roles for i, b in enumerate(role.bullets, 1)}
    whole = _facts_block(profile) + "\n" + (posting or "")
    open_, disputed = [], []
    for item in objections:
        evidence = cited.get(item["id"], whole)
        support = lexical_support(item["claim"], evidence)
        (disputed if support >= threshold else open_).append({**item, "evidence_word_overlap": round(support, 2)})
    return open_, disputed


def _feedback(findings: list[Finding], objections: list[dict]) -> str:
    lines = ["", "CORRECTIONS REQUIRED. Return the COMPLETE corrected JSON object again (same schema, nothing else). Fix only these problems:"]
    lines += [f"- {f.message}" for f in findings]
    lines += [f"- Reviewer flagged this sentence as possibly unsupported: \"{o['quote']}\" ({o['id']}). Rewrite it strictly from the cited facts, "
              f"or remove it. Do not invent support." for o in objections]
    return "\n".join(lines)


# ---------- the build ----------
def build_package(root: Path, job_id: str, client, *, include_cover_letter: bool = True,
                  on_done: Callable[[Path], None] | None = None, run: _Run | None = None, dest: Path | None = None, correction_notes: str = "") -> dict:
    """Runs the whole pipeline in the calling thread and returns the final run record. Never raises for expected failures."""
    source = queue_file(root, job_id)
    if not source:
        raise FileNotFoundError(f"Unknown job ID: {job_id}")
    job = read_json(source)
    own_run = run is None
    run = run or _Run(root, job, getattr(client, "mode", ""))
    try:
        folder = root / "APPLIED" / application_folder_name(job)
        if dest is None and (folder / "preparation_result.json").is_file():
            run.finish("completed", folder=str(folder))
            return run.data
        run.stage("preparing", "Building the prompt from the approved facts and prompt rules")
        request_preparation(root, job, include_cover_letter)
        prompt = preparation_prompt(root, job_id)
        profile = read_json(root / "00_profile" / "verified_experience.json")
        prefs_path = root / "00_profile" / "work_preferences.json"
        preferences = read_json(prefs_path) if prefs_path.is_file() else {}
        from .job_packet import load_job_packet
        from .job_snapshot import ensure_legacy_snapshot, snapshot_description
        ensure_legacy_snapshot(root, job)
        posting = snapshot_description(root, job)
        packet = load_job_packet(root, {**job, "description": posting})
        config = load_check_config(root)
        run.stage("checking resources", "Quiet hours, free memory and model availability")
        client.preflight()

        prompt = prompt + "\n" + WRITER_EVIDENCE_RULES + (("\n" + correction_notes + "\n") if correction_notes else "")
        result, feedback, revised, objections, unmatched, disputed, history = None, "", False, [], [], [], []
        candidates: list[tuple[int, PreparationResult]] = []     # drafts that failed only the wording checks: (finding count, draft)
        kept = None          # the last draft that passed every hard check AND was audited; an optional revision must never throw it away
        auto_edits: list[str] = []
        revision_failed = False
        while True:
            if run.data["writes"] >= MAX_WRITES:
                if kept:
                    result, objections, unmatched, disputed, auto_edits = kept
                    revision_failed = True
                    run.stage("repairing", "The revision attempts did not produce a valid package; keeping the earlier draft that passed every hard check and the audit. "
                              "Its audit objections are listed in AUDIT_NOTES.md.")
                    break
                raise ModelUnavailable("The writer could not produce a package that passes the hard checks after "
                                       f"{MAX_WRITES} attempts. Last problems: " + "; ".join(h for h in history[-1:]) + " Nothing was built.")
            run.data["writes"] += 1
            run.stage("writing", f"Writer model drafting (attempt {run.data['writes']} of {MAX_WRITES})")
            completion: Completion = client.complete("build", prompt + feedback, job_id=job_id)
            try:
                repairs: list[str] = []
                result = parse_result(completion.text, profile, repairs)
                if repairs:
                    run.stage("repairing", "; ".join(repairs))
            except ValueError as exc:
                history.append(str(exc))
                run.stage("retrying", f"Attempt {run.data['writes']} rejected: {str(exc)[:240]}")
                feedback = _feedback([Finding("format", str(exc))], [])
                result = None
                continue
            pre = packet.get("pre_application_match")
            if pre:       # the rule is "copy pre_application_match EXACTLY": the saved match is that object, not the model's retelling of it
                exact = MatchAnalysis(**{k: pre[k] for k in ("score", "recommendation", "strengths", "gaps", "risks", "rationale")})
                if exact != result.match:
                    result = result.model_copy(update={"match": exact})
                    run.stage("repairing", "Replaced the writer's match analysis with the saved pre-application match, exactly as the rules require")
            run.stage("checking", "Deterministic checks on structure, order, numbers, contacts and names")
            auto_edits: list[str] = []
            result, order_notes = enforce_order(result, config, profile)
            auto_edits += order_notes
            check = lambda r: run_checks(r, profile=profile, packet=packet, config=config, include_cover_letter=include_cover_letter,    # noqa: E731
                                         posting=posting, preferences=preferences)
            findings = check(result)
            if findings and any(f.code in REWRITE_FIRST for f in findings):
                candidates.append((len(findings), result))
                if run.data["writes"] < MAX_WRITES:     # ask the writer to rewrite from approved facts before anything is removed
                    history.append("; ".join(f.message for f in findings[:6]))
                    run.stage("retrying", f"Attempt {run.data['writes']} used wording the applicant facts do not support ({len(findings)}); asking the writer to rewrite: "
                              + "; ".join(f.message for f in findings[:3])[:300])
                    feedback = _feedback(findings[:40], [])
                    continue
                result = min(candidates, key=lambda c: c[0])[1]     # last attempt: take the draft with the fewest problems, then remove what is left
                findings = check(result)
            if findings:
                pruned, prune_notes, _unrepairable = prune(result, findings, profile)
                again = check(pruned)
                if len(again) < len(findings):          # accept only edits that actually reduce the problems
                    result, findings = pruned, again
                    auto_edits += prune_notes
            if auto_edits:
                run.stage("repairing", "Automatic edits (removals and approved-text restorations only): " + "; ".join(auto_edits)[:900])
            if findings:
                history.append("; ".join(f.message for f in findings[:6]))
                run.stage("retrying", f"Attempt {run.data['writes']} rejected by hard checks ({len(findings)}): " + "; ".join(f.message for f in findings[:3])[:300])
                feedback = _feedback(findings, [])
                continue
            run.data["audits"] += 1
            run.stage("auditing", "Auditor model checking every claim against the approved facts")
            claims = claims_of(result)
            audit = client.complete("audit", build_audit_prompt(result, profile, posting), job_id=job_id)
            try:
                matched, unmatched = parse_audit(audit.text, claims)
            except ValueError as exc:
                raise ModelUnavailable(f"The auditor's answer could not be read ({exc}). The package was not built; nothing was substituted.") from None
            objections, disputed = split_by_evidence(matched, result, profile, posting)
            kept = (result, objections, unmatched, disputed, list(auto_edits))
            if objections and not revised:
                revised = True
                history.append(f"{len(objections)} audit objection(s)")
                feedback = _feedback([], objections)
                continue
            break
        if include_cover_letter and result.cover_letter:
            framed, frame_notes = frame_cover_letter(result.cover_letter, profile["identity"]["name"])
            if frame_notes:
                result = result.model_copy(update={"cover_letter": framed})
                auto_edits = list(auto_edits) + frame_notes
        run.stage("assembling", "Writing the résumé, cover letter and package files")
        if dest is not None:        # a corrected COPY next to an existing package: never finalize_result (that would touch the queue files)
            from .package_writer import create_application_package
            folder = create_application_package(root, {**job, "description": posting}, result, include_cover_letter, dest=dest)
        else:
            result_path = root / "10_agent_tasks" / "preparation_results" / f"{job_id}.json"
            write_json_atomic(result_path, result.model_dump())
            try:
                folder = finalize_result(root, job_id)
            except Exception:
                result_path.unlink(missing_ok=True)
                raise
            if folder is None:
                raise RuntimeError("The validated result could not be assembled into a package.")
        needs_review = bool(objections) or revision_failed
        report = {"built_at": now_iso(), "mode": getattr(client, "mode", ""), "writer_attempts": run.data["writes"], "audit_runs": run.data["audits"],
                  "deterministic_checks": "passed", "automatic_edits": auto_edits, "audit_objections_remaining": objections, "audit_objections_disputed_by_evidence": disputed, "audit_objections_unmatched_ignored": unmatched,
                  "revision": "failed; the first draft that passed all hard checks and the audit was kept" if revision_failed else "not needed or completed",
                  "note": "Audit objections are second-opinion findings, not established rules. Unmatched objections quote text that is not in the package; "
                  "disputed ones quote claims whose words are already in the evidence they cite."}
        report["review_status"] = "needs_review" if needs_review else "deterministic_checks_passed_audit_raised_no_open_objection"
        write_json_atomic(folder / "audit_report.json", report)
        status_path = folder / "application_status.json"
        status = read_json(status_path) if status_path.is_file() else {}
        status.update(review_status=report["review_status"], needs_review=needs_review, open_audit_findings=len(objections),
                      audit_approved=False)         # the audit model is advisory; nothing here is ever "audit-approved"
        write_json_atomic(status_path, status)
        if needs_review:
            (folder / "NEEDS_REVIEW.txt").write_text(
                "NEEDS REVIEW. This package passed the program's deterministic checks, but it is NOT audit-approved.\n"
                f"{len(objections)} audit finding(s) remain open" + ("; the revision step failed, so an earlier draft was kept" if revision_failed else "") +
                ". Read AUDIT_NOTES.md and check every sentence against your approved facts before using any document.\n", encoding="utf-8")
            (folder / "AUDIT_NOTES.md").write_text(
                "# NEEDS REVIEW: not audit-approved\n\nThe auditing model still questioned these sentences. They are advisory findings, not proven errors, and "
                "many are false alarms; but they are unresolved, so check each against the approved facts.\n\n"
                + "\n".join(f"- {o['id']}: \"{o['quote']}\": {o['reason']}" for o in objections) + "\n", encoding="utf-8")
        run.finish("completed", folder=str(folder))
        if on_done:
            try:
                on_done(folder)
            except Exception:
                pass
        return run.data
    except ModelUnavailable as exc:
        run.finish("failed", str(exc))
    except Exception as exc:
        run.finish("failed", f"{type(exc).__name__}: {exc}")
    finally:
        if own_run:
            run._stop.set()
    return run.data


def start_build(root: Path, job_id: str, client, *, include_cover_letter: bool = True, on_done=None, threaded: bool = True) -> dict:
    """Duplicate-click protection: refuses when ANY build is live (one at a time, no fake queue). Returns the run record."""
    with _START_LOCK:
        live = any_live_run(root)
        if live:
            same = live.get("job_id") == job_id
            raise ModelUnavailable("This job is already being built." if same else
                                   f"Another package is being built right now ({live.get('title')}, {live.get('company')}). One build runs at a time; "
                                   "try again when it finishes. Nothing is queued.")
        source = queue_file(root, job_id)
        if not source:
            raise FileNotFoundError(f"Unknown job ID: {job_id}")
        job = read_json(source)
        run = _Run(root, job, getattr(client, "mode", ""))
    if not threaded:
        return build_package(root, job_id, client, include_cover_letter=include_cover_letter, on_done=on_done, run=run)
    threading.Thread(target=build_package, args=(root, job_id, client),
                     kwargs={"include_cover_letter": include_cover_letter, "on_done": on_done, "run": run}, daemon=True).start()
    return run.data
