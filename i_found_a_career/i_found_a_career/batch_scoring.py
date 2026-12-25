"""Provisional batch scoring with the local models (pilot first).

Qwen scores with the SAME prompt, rubric, verified profile and prohibited-claims rules as the manual ChatGPT handoff; Llama then audits every
sentence of the result. Anything that is invalid, over the window, or contains an unsupported claim stays UNSCORED. A result is only ever
PROVISIONAL: it is stored in its own file (07_agent_logs/provisional_scores/), never in pre_application_match, never replaces an existing score,
and changes no job status, folder or field. The manual scoring path is untouched. the owner accepts a provisional score explicitly.

Guards: the model client's quiet hours, RAM floor/hard stop and one-model check; this module's own run lock (also refused while the local search
runs); per-job saved progress so a stopped run resumes; and an approval file that must exist before a real run (written only after the owner approves).
No paid API is ever called; the writer and auditor models are the ones configured at the HQ gateway, and a different model answering stops the run.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import local_search as ls
from . import scoring_claims as sc
from .model_client import ModelUnavailable
from .search_settings import settings_for
from .pre_application_scoring import RUBRIC_RELATIVE_PATH, SCORING_RUBRIC_VERSION, scoring_prompt, scoring_required
from .storage import QUEUE_STATES, now_iso, queue_file, read_json, write_json_atomic

PILOT_SIZE = 12
MAX_ATTEMPTS = 2                      # per job, counting only attempts that reached a model
OUTPUT_RESERVE = {"build": 1800, "audit": 1200}   # the window also holds the answer; the gateway sets no separate output limit
CHARS_PER_TOKEN = 3.0                 # deliberately pessimistic for English plus JSON
FALLBACK_CTX = {"build": 16384, "audit": 12288}
PROVISIONAL_DIR = Path("07_agent_logs") / "provisional_scores"
STATE_PATH = Path("07_agent_logs") / "batch_scoring_state.json"
APPROVAL_PATH = Path("07_agent_logs") / "batch_scoring_approval.json"
LOCK_PATH = Path("runtime") / "batch_scoring.lock"
CHECKPOINT_DIR = PROVISIONAL_DIR / "_checkpoints"
DIAGNOSTIC_DIR = PROVISIONAL_DIR / "_diagnostics"
SCORING_TEMPERATURE = 0.2          # scoring requests only (writer and auditor); application building and every other caller keep their defaults
SESSION_MAX_SECONDS = 1200.0      # a grouped-residency session is admitted for at most 20 minutes
PROTECTED_MARKERS = ("daily_warehouse_run.py",)      # protected production work: scoring never runs beside it
UNLOAD_WAIT_SECONDS = 30.0
OFF_LANE_WORDS = ("sql", "excel", "access", "vba", "power bi", "reporting", "reconciliation", "data validation", "erp", "dashboard", "automation", "qa")

# ------------------------------------------------------------------------------------------------------------------------ the queue
def _jobs(root: Path):
    for path in sorted((Path(root) / "03_job_queue" / "new").glob("*.json")):
        try:
            yield read_json(path)
        except Exception:
            continue


def location_class(job: dict, *, root: Path) -> str:
    """oc (in the user's own area) | remote_ok | tied_remote | unresolved | outside | unclear: read-only, from the stored location and description."""
    settings = settings_for(root)
    verdict, reason = ls.classify_locations(job.get("location", ""), settings=settings)
    if verdict == "ok":
        return "oc" if reason.startswith(f"{settings.area_label} location") else "remote_ok"
    if verdict == "uncertain":
        return "tied_remote" if reason.startswith("remote, tied") else "unclear"
    return "unresolved" if ls.remote_evidence(job.get("description", "")) else "outside"


def board_of(job: dict) -> str:
    url = (job.get("source_url") or "").lower()
    for needle, name in (("myworkdayjobs", "workday"), ("greenhouse", "greenhouse"), ("lever.co", "lever"), ("ashbyhq", "ashby"),
                         ("governmentjobs", "governmentjobs"), ("roberthalf", "robert_half"), ("calcareers", "calcareers"), ("usajobs", "usajobs")):
        if needle in url:
            return name
    return "other"


def _rank(job: dict) -> str:
    return hashlib.sha1(job["job_id"].encode()).hexdigest()        # a fixed, reproducible tie-break, not a judgement of quality


def _overlap(job: dict) -> int:
    text = (job.get("description") or "").lower()
    return sum(1 for word in OFF_LANE_WORDS if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", text))


def candidates(root: Path) -> list[dict]:
    """Unscored jobs that this module may score. Location only orders the queue: nothing is excluded for it."""
    out = []
    for job in _jobs(root):
        if not scoring_required(job) or load_provisional(root, job["job_id"]):
            continue
        out.append(job)
    order = {"oc": 0, "remote_ok": 1, "unclear": 2, "tied_remote": 2, "unresolved": 2, "outside": 3}
    return sorted(out, key=lambda j: (order[location_class(j, root=root)], _rank(j)))


def select_pilot(root: Path, size: int = PILOT_SIZE) -> list[dict]:
    pool = candidates(root)
    chosen: dict[str, dict] = {}

    def pick(slot: str, why: str, test) -> None:
        options = [j for j in pool if j["job_id"] not in chosen and test(j)]
        if options:
            job = min(options, key=_rank)
            chosen[job["job_id"]] = {"job_id": job["job_id"], "title": job["title"], "company": job["company"], "location": job["location"],
                                     "board": board_of(job), "slot": slot, "reason": why, "location_class": location_class(job, root=root),
                                     "description_chars": len(job.get("description") or "")}

    settings = settings_for(root)
    area, home, town = settings.area_label, settings.home_state.title() or "home-state", settings.pilot_place
    fit = lambda j: ls.title_fit(j["title"], settings)
    good = lambda j: location_class(j, root=root) in ("oc", "remote_ok")
    pick("workday-named", "Workday board, a profile role title, eligible location", lambda j: board_of(j) == "workday" and fit(j) == "named" and good(j))
    pick("greenhouse", "Greenhouse board, eligible location", lambda j: board_of(j) == "greenhouse" and good(j))
    pick("lever", "Lever board, eligible location", lambda j: board_of(j) == "lever" and good(j))
    pick("ashby", "Ashby board, eligible location", lambda j: board_of(j) == "ashby" and good(j))
    pick("governmentjobs-named", f"{area} agency, a profile role title", lambda j: board_of(j) == "governmentjobs" and fit(j) == "named")
    pick("robert-half", "Staffing firm posting (Robert Half)", lambda j: board_of(j) == "robert_half")
    if town:
        pick(f"{town}-mixed-location", f"Lists {town.title()} among several places: the corrected location rule keeps it", lambda j: town in j["location"].lower() and location_class(j, root=root) == "oc")
    pick("remote-wording-unresolved", f"Listed only outside {area} but the description says remote: eligibility unresolved", lambda j: location_class(j, root=root) == "unresolved")
    pick("remote-tied-to-a-state", f"Remote, tied to another state: {home} eligibility not stated", lambda j: location_class(j, root=root) == "tied_remote")
    pick("confirmed-outside", f"No {area} place and no remote wording: the rubric caps this at 49 (tests PASS)", lambda j: location_class(j, root=root) == "outside")
    pick("off-lane", "Broad 'analyst' title with the least overlap with the profile's work (tests PASS)", lambda j: fit(j) == "broad" and _overlap(j) <= 2)
    longest = max((j for j in pool if j["job_id"] not in chosen), key=lambda j: len(j.get("description") or ""), default=None)
    if longest is not None:
        chosen[longest["job_id"]] = {"job_id": longest["job_id"], "title": longest["title"], "company": longest["company"], "location": longest["location"],
                                     "board": board_of(longest), "slot": "longest-description", "reason": "Longest description: stresses the model's window",
                                     "location_class": location_class(longest, root=root), "description_chars": len(longest.get("description") or "")}
    rows = list(chosen.values())
    spare = [j for j in pool if j["job_id"] not in chosen]
    for job in sorted(spare, key=_rank):                     # fill any unfilled slot with the next job by the fixed rule
        if len(rows) >= size:
            break
        rows.append({"job_id": job["job_id"], "title": job["title"], "company": job["company"], "location": job["location"], "board": board_of(job),
                     "slot": "filler", "reason": "A slot had no match; next job by the fixed rule", "location_class": location_class(job, root=root),
                     "description_chars": len(job.get("description") or "")})
    return rows[:size]


# ------------------------------------------------------------------------------------------------------------------------ stores
def provisional_path(root: Path, job_id: str) -> Path:
    return Path(root) / PROVISIONAL_DIR / f"{job_id}.json"


def load_provisional(root: Path, job_id: str) -> dict | None:
    path = provisional_path(root, job_id)
    return read_json(path) if path.is_file() else None


def load_state(root: Path) -> dict:
    path = Path(root) / STATE_PATH
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": 1, "jobs": {}}


def save_state(root: Path, state: dict) -> None:
    write_json_atomic(Path(root) / STATE_PATH, state)


def read_context(root: Path) -> dict:
    """The context sizes and models the HQ gateway will actually use (config/machine.json, ai.machine_num_ctx / machine_models), not the model's advertised maximum."""
    from .model_client import load_access
    access = load_access(root)
    hq = access.get("hq") or {}
    path = Path(hq["machine_config"]) if hq.get("machine_config") else None
    if path and path.is_file():
        ai = json.loads(path.read_text(encoding="utf-8-sig")).get("ai", {})
        ctx = {r: int((ai.get("machine_num_ctx") or {}).get(f"career_services.{r}", FALLBACK_CTX[r])) for r in ("build", "audit")}
        models = {r: (ai.get("machine_models") or {}).get(f"career_services.{r}", "") for r in ("build", "audit")}
        return {"ctx": ctx, "models": models, "source": str(path)}
    return {"ctx": dict(FALLBACK_CTX), "models": {"build": "", "audit": ""}, "source": "built-in defaults (machine config not found)"}


# ------------------------------------------------------------------------------------------------------------------------ checks
def prohibited_hits(match: dict, root: Path) -> list[str]:
    """Deterministic backstop for rules shaped like 'Never claim X experience': X must not appear in a strength or the rationale."""
    path = Path(root) / "00_profile" / "prohibited_claims.json"
    rules = (read_json(path).get("rules") or []) if path.is_file() else []
    text = " ".join(list(match["strengths"]) + [match["rationale"]]).lower()
    hits = []
    for rule in rules:
        found = re.search(r"never claim (.+?) experience", str(rule), flags=re.I)
        for term in re.split(r"\s+or\s+|,\s*|\s+and\s+", found.group(1).lower()) if found else []:
            term = term.strip()
            if term and re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", text):
                hits.append(f"mentions '{term}' as a strength or in the rationale; the profile rules forbid claiming it")
    return hits


def _sha(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def _profile_file(root: Path, name: str):
    path = Path(root) / "00_profile" / name
    return read_json(path) if path.is_file() else {}


def writer_prompt(root: Path, job: dict) -> str:
    """The existing scoring prompt (rubric, job, description, profile, preferences, prohibited claims) with its output schema replaced by the claims schema."""
    from .job_snapshot import snapshot_description
    base = scoring_prompt(root, job)
    description = snapshot_description(root, job)
    marker = "FULL JOB DESCRIPTION:\n" + description
    if base.count(marker) != 1:
        raise ValueError("the job description could not be located in the scoring prompt to number its sentences")
    base = base.replace(marker, "FULL JOB DESCRIPTION, NUMBERED (cite sentences by these numbers):\n" + sc.numbered_posting(description))
    return base.rsplit("\n\nREQUIRED JSON SCHEMA:", 1)[0] + sc.WRITER_SCHEMA


def fingerprint(root: Path, job: dict, context: dict, prompt: str) -> dict:
    from .job_snapshot import snapshot_description
    rubric = (Path(root) / RUBRIC_RELATIVE_PATH).read_text(encoding="utf-8") if (Path(root) / RUBRIC_RELATIVE_PATH).is_file() else ""
    return {"prompt": _sha(prompt), "rubric": _sha(rubric, SCORING_RUBRIC_VERSION),
            "job": _sha(job.get("title", ""), job.get("company", ""), job.get("location", ""), job.get("source_url", ""), job.get("compensation", ""), snapshot_description(root, job)),
            "profile": _sha(*[json.dumps(_profile_file(root, n), sort_keys=True) for n in ("verified_experience.json", "work_preferences.json", "prohibited_claims.json")]),
            "writer_model": context["models"].get("build", ""), "audit_model": context["models"].get("audit", ""),
            "writer_digest": (context.get("digests") or {}).get(context["models"].get("build", ""), ""),
            "audit_digest": (context.get("digests") or {}).get(context["models"].get("audit", ""), ""),
            "temperature": SCORING_TEMPERATURE, "schema": sc.SCHEMA_VERSION, "audit_rules": _sha(sc.AUDIT_RULES)}


def checkpoint_path(root: Path, job_id: str) -> Path:
    return Path(root) / CHECKPOINT_DIR / f"{job_id}.json"


def load_checkpoint(root: Path, job_id: str) -> dict | None:
    path = checkpoint_path(root, job_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def stale_reason(checkpoint: dict, current: dict) -> str:
    old = checkpoint.get("fingerprint") or {}
    changed = [k for k in current if old.get(k) != current[k]]
    return ("changed since the checkpoint was written: " + ", ".join(changed)) if changed else ""


def invalidate_checkpoint(root: Path, job_id: str, reason: str) -> None:
    """Explicit and kept: the stale checkpoint moves to _invalidated with the reason; nothing is deleted."""
    ck = load_checkpoint(root, job_id) or {}
    ck["invalidated_at"], ck["invalidated_reason"] = now_iso(), reason
    write_json_atomic(Path(root) / CHECKPOINT_DIR / "_invalidated" / f"{job_id}_{int(time.time())}.json", ck)
    checkpoint_path(root, job_id).unlink(missing_ok=True)


def diagnostic(root: Path, job_id: str, kind: str, payload: dict) -> None:
    """Complete-but-rejected answers and stop events, kept as evidence only. Never read back as a score."""
    write_json_atomic(Path(root) / DIAGNOSTIC_DIR / f"{job_id}_{kind}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.json", {"diagnostic_only": True, "at": now_iso(), **payload})


# ------------------------------------------------------------------------------------------------------------------------ resource coordination
def protected_processes() -> list[str]:
    """Command lines of protected production work that is running right now (read-only). Raises ModelUnavailable when it cannot tell: fail closed."""
    script = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.ProcessId -ne $PID -and ($_.Name -notlike 'powershell*') -and (" + " -or ".join(f"$_.CommandLine -like '*{m}*'" for m in PROTECTED_MARKERS)
              + ") } | ForEach-Object { \"$($_.ProcessId) $($_.Name)\" }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ModelUnavailable(f"Cannot tell whether protected work is running ({type(exc).__name__}); scoring stays blocked.") from None
    if out.returncode != 0:
        raise ModelUnavailable("Cannot tell whether protected work is running (the process listing failed); scoring stays blocked.")
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def wait_unloaded(client, seconds: float = UNLOAD_WAIT_SECONDS, cancel: threading.Event | None = None, *, clock=time.monotonic, sleep=time.sleep) -> None:
    """Wait until no model other than one this run is deliberately holding is loaded. Bounded, cancellable, and a failure is explicit:
    the run stops instead of continuing beside a loaded model."""
    reader = getattr(client, "loaded_models", None)
    if reader is None:
        return
    allowed = set(getattr(client, "allow_resident", ()) or ())
    end = clock() + seconds
    while True:
        names = [n for n in reader() if n not in allowed]
        if not names:
            return
        if cancel is not None and cancel.is_set():
            raise ModelUnavailable("Cancelled while waiting for a loaded model to unload: " + ", ".join(names))
        if clock() >= end:
            raise ModelUnavailable(f"Still loaded after {seconds:.0f} s: {', '.join(names)}. Stopping rather than continuing beside it; another program may be using it.")
        sleep(0.5)


def call_model(client, context: dict, role: str, prompt: str, job_id: str):
    """EVERY model request goes through here (first attempts, retries and each audit batch): the run's guard (cancellation, model digests, protected work)
    is checked immediately before the call, not only when the session or the job started. Completed checkpoints are already on disk when it stops the run."""
    guard = context.get("guard")
    if guard is not None and (why := guard()):
        raise ModelUnavailable(why)
    return client.complete(role, prompt, job_id=job_id, temperature=SCORING_TEMPERATURE)


def effective_options(client, models: dict) -> dict:
    """What the scoring requests actually run with, for the evidence: the temperature this run requests, and each model's own other defaults (notably the
    presence penalty, which this run does NOT change)."""
    reader = getattr(client, "model_parameters", None)
    out = {}
    for role in ("build", "audit"):
        defaults = reader(models.get(role, "")) if reader and models.get(role) else {}
        out[role] = {"temperature_requested": SCORING_TEMPERATURE, "presence_penalty_effective": defaults.get("presence_penalty"),
                     "model_default_temperature": defaults.get("temperature"), "other_model_defaults": {k: v for k, v in defaults.items() if k not in ("temperature", "presence_penalty")}}
    return out


def fits(prompt: str, ctx: int, role: str = "build") -> bool:
    """The WHOLE input plus this model's reserved output must fit that model's effective window."""
    return len(prompt) / CHARS_PER_TOKEN + OUTPUT_RESERVE[role] <= ctx


# ------------------------------------------------------------------------------------------------------------------------ stage 1: Qwen writes, code validates, the complete result is checkpointed
def stage_write(root: Path, job: dict, client, context: dict, cancel=None) -> dict:
    """-> {"state": "checkpointed"|"unscored", "reason", "reached_model"}. Raises ModelUnavailable (nothing recorded)."""
    root, job_id = Path(root), job["job_id"]
    try:
        prompt = writer_prompt(root, job)
    except (ValueError, FileNotFoundError) as exc:
        return {"state": "unscored", "reason": f"not scorable: {exc}", "reached_model": False}
    current = fingerprint(root, job, context, prompt)
    existing = load_checkpoint(root, job_id)
    if existing:
        why = stale_reason(existing, current)
        if not why and existing.get("state") == "validated":
            return {"state": "checkpointed", "reason": "reused a validated checkpoint", "reached_model": False}
        invalidate_checkpoint(root, job_id, why or f"checkpoint state was {existing.get('state')!r}")
    if not fits(prompt, context["ctx"]["build"], "build"):
        return {"state": "unscored", "reason": f"the writer prompt (~{int(len(prompt) / CHARS_PER_TOKEN)} tokens) plus its {OUTPUT_RESERVE['build']}-token answer does not fit the {context['ctx']['build']}-token window", "reached_model": False}
    kind, feedback, last = location_class(job, root=root), "", ""
    for attempt in range(2):                                              # one retry, with the specific problems named
        full = prompt + feedback
        if not fits(full, context["ctx"]["build"], "build"):
            return {"state": "unscored", "reason": "the retry prompt no longer fits the writer's window", "reached_model": attempt > 0}
        wait_unloaded(client, cancel=cancel)
        writer = call_model(client, context, "build", full, job_id)
        if context["models"].get("build") and writer.model != context["models"]["build"]:
            raise ModelUnavailable(f"the writer answered as {writer.model!r}, not the configured {context['models']['build']!r}; the run stops (no silent model switch)")
        draft, problems = sc.validate_draft(writer.text, job, root, kind)
        if not problems:
            write_json_atomic(checkpoint_path(root, job_id), {"schema_version": 2, "job_id": job_id, "state": "validated", "created_at": now_iso(),
                                                            "fingerprint": current, "writer": {"model": writer.model, "seconds": round(writer.seconds, 1), "options": (context.get("options") or {}).get("build")},
                                                            "response_text": writer.text, "draft": draft})
            return {"state": "checkpointed", "reason": "", "reached_model": True}
        diagnostic(root, job_id, "writer_rejected", {"attempt": attempt + 1, "problems": problems, "response_text": writer.text})
        last = "; ".join(problems)[:600]
        feedback = f"\n\nYour previous answer was rejected: {last}. Return ONLY the corrected JSON object."
    return {"state": "unscored", "reason": f"rejected after one retry: {last}", "reached_model": True}


# ------------------------------------------------------------------------------------------------------------------------ stage 2: Llama audits every claim
def stage_audit(root: Path, job: dict, client, context: dict, cancel=None) -> dict:
    root, job_id = Path(root), job["job_id"]
    ck = load_checkpoint(root, job_id)
    prompt = writer_prompt(root, job)
    current = fingerprint(root, job, context, prompt)
    if not ck or ck.get("state") != "validated":
        return {"state": "unscored", "reason": "no validated checkpoint to audit", "reached_model": False}
    if why := stale_reason(ck, current):
        invalidate_checkpoint(root, job_id, why)
        return {"state": "unscored", "reason": "checkpoint invalidated, " + why, "reached_model": False}
    from .job_snapshot import snapshot_description
    profile = _profile_file(root, "verified_experience.json")
    facts = sc.profile_facts(profile)
    claims = sc.audit_claims(ck["draft"], facts)
    posting, preferences, prohibited = snapshot_description(root, job), _profile_file(root, "work_preferences.json"), _profile_file(root, "prohibited_claims.json")

    def build(subset: dict) -> str:
        return sc.audit_prompt(subset, profile, preferences, prohibited, posting)
    batches, why_not = plan_audit_batches(claims, build, context["ctx"]["audit"])
    if why_not:
        return {"state": "unscored", "reason": why_not, "reached_model": False}
    return audit_batches(root, job, client, context, ck, claims, batches, build, current, cancel)


def plan_audit_batches(claims: dict, build, ctx: int):
    """-> (batches, reason). Split the CLAIMS only: every batch carries the complete facts, posting, preferences and rules (the whole of `build`'s prompt), and
    every claim is in exactly one batch. Greedy in claim order, using the configured window and the reserved output. No evidence is ever shortened; if even
    one claim does not fit with the full evidence the job is not scored."""
    ids = list(claims)
    batches, current = [], []
    for cid in ids:
        trial = current + [cid]
        if fits(build({k: claims[k] for k in trial}), ctx, "audit"):
            current = trial
            continue
        if not current:
            size = int(len(build({cid: claims[cid]})) / CHARS_PER_TOKEN)
            return [], (f"claim {cid} with its full required evidence (~{size} tokens) plus the {OUTPUT_RESERVE['audit']}-token answer does not fit the {ctx}-token audit window; "
                        "nothing was truncated and no score was recorded")
        batches.append(current)
        current = [cid]
        if not fits(build({cid: claims[cid]}), ctx, "audit"):
            size = int(len(build({cid: claims[cid]})) / CHARS_PER_TOKEN)
            return [], (f"claim {cid} with its full required evidence (~{size} tokens) plus the {OUTPUT_RESERVE['audit']}-token answer does not fit the {ctx}-token audit window; "
                        "nothing was truncated and no score was recorded")
    if current:
        batches.append(current)
    return [{k: claims[k] for k in b} for b in batches], ""


def audit_batches(root, job, client, context, ck, claims, batches, build, current, cancel):
    job_id = job["job_id"]
    objections, auditor, seconds = [], None, 0.0
    seen: dict[str, bool] = {}
    for number, subset in enumerate(batches, 1):
        prompt = build(subset)
        problems, batch_objections = ["not run"], []
        for attempt in range(2):
            wait_unloaded(client, cancel=cancel)
            auditor = call_model(client, context, "audit", prompt, job_id)
            seconds += auditor.seconds
            if context["models"].get("audit") and auditor.model != context["models"]["audit"]:
                raise ModelUnavailable(f"the auditor answered as {auditor.model!r}, not the configured {context['models']['audit']!r}; the run stops")
            batch_objections, problems = sc.parse_verdicts(auditor.text, subset)
            if not problems:
                break
            diagnostic(root, job_id, "audit_incomplete", {"batch": number, "attempt": attempt + 1, "problems": problems, "response_text": auditor.text})
        if problems:
            return {"state": "unscored", "reason": f"the audit was incomplete in batch {number} of {len(batches)} (" + "; ".join(problems)[:300] + "); no score is trusted without exactly one verdict on every claim", "reached_model": True}
        for cid in subset:
            if cid in seen:
                return {"state": "unscored", "reason": f"claim {cid} received more than one verdict across batches; the audit is contradictory", "reached_model": True}
            seen[cid] = True
        objections += batch_objections
    if set(seen) != set(claims):
        return {"state": "unscored", "reason": "the batches did not cover every claim exactly once; no score recorded", "reached_model": True}
    return finish_audit(root, job, ck, claims, objections, auditor, seconds, current, len(batches), context)


def finish_audit(root, job, ck, claims, objections, auditor, seconds, current, batch_count, context):
    job_id = job["job_id"]
    record = {"schema_version": 2, "job_id": job_id, "status": "provisional", "accepted": False, "match": ck["draft"]["match"],
              "factors": ck["draft"]["factors"], "total_before_caps": ck["draft"]["total_before_caps"], "claims": ck["draft"]["claims"],
              "rubric_version": SCORING_RUBRIC_VERSION, "scored_at": now_iso(), "fingerprint": current,
              "writer": ck["writer"], "auditor": {"model": auditor.model, "seconds": round(seconds, 1), "options": (context.get("options") or {}).get("audit")},
              "audit": {"claims_audited": len(claims), "batches": batch_count, "objections": objections}, "title": job["title"], "company": job["company"]}
    ck["state"] = "audited"
    write_json_atomic(checkpoint_path(root, job_id), ck)
    if objections:
        write_json_atomic(root / PROVISIONAL_DIR / "_rejected" / f"{job_id}.json", {**record, "status": "rejected_by_audit"})
        return {"state": "unscored", "reason": f"the audit rejected {len(objections)} claim(s): " + "; ".join(f"{o['id']} ({o['why'][:60]})" for o in objections[:3]), "reached_model": True}
    write_json_atomic(provisional_path(root, job_id), record)
    return {"state": "provisional", "reason": "", "reached_model": True, "score": record["match"]["score"]}


def score_one(root: Path, job: dict, client, context: dict, cancel=None) -> dict:
    """Both stages for one job (the alternation arm)."""
    first = stage_write(root, job, client, context, cancel)
    return first if first["state"] != "checkpointed" else {**stage_audit(root, job, client, context, cancel), "reached_model": True}


# ------------------------------------------------------------------------------------------------------------------------ the run
class BatchLock(ls.RunLock):
    def __init__(self, root: Path):
        super().__init__(root)
        self.path = Path(root) / LOCK_PATH


def approved_scope(root: Path) -> str:
    try:
        data = json.loads((Path(root) / APPROVAL_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return data.get("scope", "") if data.get("approved_by") else ""


def run(root: Path, client, job_ids: list[str], *, require_approval: str | None = "pilot", context: dict | None = None, max_jobs: int | None = None,
        group_size: int = 1, hold_models: bool = False, protected_check=protected_processes, cancel: threading.Event | None = None) -> dict:
    """Score the listed jobs, saving after every stage. group_size 1 alternates Qwen and Llama per job; N writes N jobs (separate requests) then audits those N.
    hold_models (benchmark only) keeps the stage's model resident across its group and unloads exactly that model at the switch.
    Stops (resumably) on ModelUnavailable, a protected process, or cancel. Never rescores a job that already has a result."""
    root = Path(root)
    if require_approval and approved_scope(root) not in (require_approval, "all"):
        return {"status": "refused", "message": f"No approval on file for scope '{require_approval}' ({APPROVAL_PATH}). Nothing was called."}
    if ls.lock_is_held(root):
        return {"status": "refused", "message": "The local job search is running; scoring waits for it to finish. Nothing was called."}
    lock = BatchLock(root)
    if not lock.acquire():
        return {"status": "refused", "message": "Another scoring run is already in progress. Nothing was called."}
    summary = {"status": "finished", "scored": 0, "unscored": 0, "message": ""}
    models = None
    try:
        context = dict(context or read_context(root))
        models = context["models"]
        names = sorted({models.get("build", ""), models.get("audit", "")})
        resolver = getattr(client, "model_digests", None)
        if resolver is None:
            return {"status": "stopped", "scored": 0, "unscored": 0, "message": "This client cannot resolve model digests, so checkpoints could not be tied to the exact models. Nothing was called."}
        try:
            context["digests"] = resolver(names)
        except ModelUnavailable as exc:
            return {"status": "stopped", "scored": 0, "unscored": 0, "message": f"{exc} Nothing was called."}
        context["options"] = effective_options(client, models)
        summary["effective_options"] = context["options"]
        state = load_state(root)

        live_session = {"s": None}

        def blocked() -> str:
            if cancel is not None and cancel.is_set():
                return "Cancelled."
            active = live_session["s"]
            if active is not None and getattr(active, "cancelled", None) is not None and active.cancelled.is_set():
                return "The model-lock session reached its deadline or was cancelled; no new call is started."
            try:
                if resolver(names) != context["digests"]:
                    return "An installed model's digest changed during the run; stopping so no score mixes two versions."
                running = protected_check()
            except ModelUnavailable as exc:
                return str(exc)
            return ("Protected work is running (" + "; ".join(running) + "); scoring stays blocked until it finishes.") if running else ""

        context["guard"] = blocked          # checked before EVERY model request, including retries and audit batches

        def record(job_id, entry, result):
            state["jobs"][job_id] = {"state": result["state"], "reason": result["reason"], "attempts": entry.get("attempts", 0) + (1 if result["reached_model"] and result["state"] == "unscored" else 0),
                                     "at": now_iso()}
            save_state(root, state)
            if result["state"] == "provisional":
                summary["scored"] += 1
            elif result["state"] == "unscored":
                summary["unscored"] += 1

        todo = []
        for job_id in job_ids:
            entry = state["jobs"].get(job_id, {})
            source = queue_file(root, job_id)
            job = read_json(source) if source else None
            if entry.get("state") == "provisional" or entry.get("attempts", 0) >= MAX_ATTEMPTS or not job or not scoring_required(job) or load_provisional(root, job_id):
                continue
            todo.append(job)
        if max_jobs is not None:
            todo = todo[:max_jobs]
        def do_group(group) -> bool:
            """Write the group's jobs (separate requests), then audit them (separate requests). True = the run stopped (summary says why)."""
            ready = []
            if hold_models and models.get("build"):
                client.allow_resident = frozenset({models["build"]})
            for job in group:
                if why := blocked():
                    summary.update(status="stopped", message=why + " Progress is saved; run again to resume.")
                    return True
                try:
                    result = stage_write(root, job, client, context, cancel)
                except ModelUnavailable as exc:
                    diagnostic(root, job["job_id"], "stopped_in_writer", {"reason": str(exc)})
                    summary.update(status="stopped", message=f"Stopped before {job['title'][:50]}: {exc}. Progress is saved; run again to resume.")
                    return True
                if result["state"] == "checkpointed":
                    ready.append(job)
                else:
                    record(job["job_id"], state["jobs"].get(job["job_id"], {}), result)
            if hold_models and models.get("build"):
                client.unload_model(models["build"])
                client.allow_resident = frozenset({models["audit"]}) if models.get("audit") else frozenset()
            for job in ready:
                if why := blocked():
                    summary.update(status="stopped", message=why + " Progress is saved; run again to resume.")
                    return True
                try:
                    result = stage_audit(root, job, client, context, cancel)
                except ModelUnavailable as exc:
                    diagnostic(root, job["job_id"], "stopped_in_audit", {"reason": str(exc)})
                    summary.update(status="stopped", message=f"Stopped before auditing {job['title'][:50]}: {exc}. The writer's validated result is checkpointed; run again to resume.")
                    return True
                record(job["job_id"], state["jobs"].get(job["job_id"], {}), result)
            if hold_models and models.get("audit"):
                client.unload_model(models["audit"])
            client.allow_resident = frozenset()
            return False

        for start in range(0, len(todo), max(1, group_size)):
            group = todo[start:start + max(1, group_size)]
            if not hold_models:
                if do_group(group):
                    return summary
                continue
            opener = getattr(client, "open_session", None)
            if opener is None:
                summary.update(status="refused", message="Grouped residency needs the model-lock session, which this client does not provide. Nothing was called.")
                return summary
            try:
                session = opener([m for m in names if m], cancel=cancel, max_hold_seconds=SESSION_MAX_SECONDS)
                with session:
                    live_session["s"] = session
                    stopped = do_group(group)
            except (ModelUnavailable, RuntimeError) as exc:                  # includes ModelBusy / SessionRefused from the lock module
                summary.update(status="stopped", message=f"The model-lock session could not be used: {exc}. Progress is saved; run again to resume.")
                return summary
            finally:
                live_session["s"] = None
                client.allow_resident = frozenset()
            report = getattr(session, "report", {"confirmed": True, "message": ""})
            if not report["confirmed"]:
                summary.update(status="stopped", message=(summary["message"] + " " if summary["message"] else "") + report["message"])
                return summary
            if stopped:
                return summary
        return summary
    finally:
        if hold_models and hasattr(client, "allow_resident"):
            client.allow_resident = frozenset()
        lock.release()


def accept_provisional(root: Path, job_id: str) -> dict:
    """the owner's explicit decision: copy a provisional score into pre_application_match through the existing validated path. Never overwrites a score."""
    record = load_provisional(root, job_id)
    if not record:
        raise ValueError("There is no provisional score for this job.")
    from .pre_application_scoring import save_pre_application_match
    match = save_pre_application_match(root, job_id, json.dumps(record["match"]))
    source = queue_file(root, job_id)
    job = read_json(source)
    job["pre_application_match_source"] = "local_model_provisional_accepted"
    write_json_atomic(source, job)
    record["accepted"], record["accepted_at"] = True, now_iso()
    write_json_atomic(provisional_path(root, job_id), record)
    return match


def plan(root: Path) -> dict:
    """Read-only: the pilot selection and prompt sizes. Calls no model."""
    root = Path(root)
    context = read_context(root)
    rows = select_pilot(root)
    for row in rows:
        job = read_json(queue_file(root, row["job_id"]))
        try:
            prompt = writer_prompt(root, job)
            row["writer_prompt_tokens_est"] = int(len(prompt) / CHARS_PER_TOKEN)
            row["fits_writer_window"] = fits(prompt, context["ctx"]["build"], "build")
        except (ValueError, FileNotFoundError) as exc:
            row["writer_prompt_tokens_est"], row["fits_writer_window"] = 0, False
            row["problem"] = str(exc)
    return {"context": context, "pilot": rows, "queue": len(candidates(root))}


if __name__ == "__main__":      # python -m i_found_a_career.batch_scoring plan|pilot  (run needs the approval file)
    app_root = Path(__file__).resolve().parents[1]
    command = sys.argv[1] if len(sys.argv) > 1 else "plan"
    if command == "plan":
        print(json.dumps(plan(app_root), indent=1, ensure_ascii=False))
    elif command == "pilot":
        from .model_client import make_client
        ids = [r["job_id"] for r in select_pilot(app_root)]
        print(json.dumps(run(app_root, make_client(app_root), ids, require_approval="pilot"), indent=1, ensure_ascii=False))
    else:
        raise SystemExit("usage: python -m i_found_a_career.batch_scoring plan|pilot")
