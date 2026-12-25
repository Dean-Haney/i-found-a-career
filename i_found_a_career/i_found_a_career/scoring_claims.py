"""Source-linked claims for provisional batch scoring: the writer's output shape, its deterministic validation, the rubric arithmetic, and the
claim-by-claim audit.

Why this replaces word matching: a claim is only usable when it names the evidence it rests on (profile fact ids, or a verbatim posting quote),
code proves the evidence EXISTS, code does the rubric arithmetic and caps, and the auditor model must return a verdict for EVERY claim about
whether that evidence SUPPORTS it. A quote that exists does not prove support; that judgement is the audit's, and an incomplete audit is refused.
Missing-evidence claims (gaps) are handled separately from positive claims (strengths), and a gap about something the profile does document is
rejected by code.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .models import MatchAnalysis
from .pre_application_scoring import expected_recommendation
from .search_settings import SearchSettings, settings_for
from .storage import read_json

SCHEMA_VERSION = "claims-v1"
FACTOR_MAX = {"A": 35, "B": 20, "C": 10, "D": 10, "E": 5}
PAY_TABLE = {"hi": 10, "mid": 7, "low": 4, "none": 0}      # rubric Factor F
STATES = {"alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
          "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky",
          "louisiana": "la", "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms", "missouri": "mo",
          "montana": "mt", "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
          "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa", "rhode island": "ri",
          "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa",
          "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy", "district of columbia": "dc"}
PLACE = re.compile(r"\b([A-Z][A-Za-z.]+(?: [A-Z][A-Za-z.]+)*),\s*([A-Z]{2})\b")
NOT_PLACES = {"remote", "us", "usa", "united states", "anywhere", "hybrid", "onsite"}
PAY = re.compile(r"\b(compensation|salary|pay|wage|per hour|hourly)\b|\$\s?\d|/\s?hr\b", re.I)
VERDICT_WORDS = re.compile(r"\b(APPLY_FIRST|APPLY|SAVE|PASS)\b|\bscore of \d+|\b\d{2,3}\s*/\s*100\b")

def posting_segments(posting: str) -> list[str]:
    """Every sentence or line of the posting, in order, none dropped. The writer cites them by number and the PROGRAM copies the exact text."""
    return [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", posting or "") if p.strip()]


def numbered_posting(posting: str) -> str:
    return "\n".join(f"[S{i}] {text}" for i, text in enumerate(posting_segments(posting), 1))


def quote_from_source(item: dict, segments: list[str]) -> tuple[str, str]:
    """-> (quote, problem). A claim cites posting sentences by number ("src": 7 or [7, 8]); the program copies those sentences exactly. A verbatim "quote"
    is still accepted when no number is given. Whether the quote SUPPORTS the claim is the audit's judgement, never this function's."""
    src = item.get("src")
    if src not in (None, "", []):
        refs = src if isinstance(src, list) else [src]
        numbers = []
        for ref in refs:
            ref = int(re.sub(r"\D", "", str(ref)) or 0) if not isinstance(ref, bool) else 0
            numbers.append(ref)
        if not numbers or len(numbers) > 3 or any(n < 1 or n > len(segments) for n in numbers):
            return "", f"src must name 1 to 3 existing posting sentence numbers (S1 to S{len(segments)})"
        return " ".join(segments[n - 1] for n in numbers), ""
    return str(item.get("quote") or "").strip(), ""


WRITER_SCHEMA = """

BATCH OUTPUT (this replaces REQUIRED JSON SCHEMA above; the rubric, facts and rules above are unchanged):
Return ONLY one JSON object. You score the factors; the program adds them up, applies the hard-rule caps and sets the recommendation, so do NOT
write a total score, a recommendation, or the cap in your answer.
{
  "factors": {"A": <0-35>, "B": <0-20>, "C": <0-10>, "D": <0-10>, "E": <0-5>, "F": <only when the listed pay is a range: 0, 4, 7 or 10 from the compensation table; otherwise leave F out, the program sets it>},
  "claims": [
    {"kind": "strength", "text": "<one short sentence>", "fact_ids": ["<id from the APPROVED FACTUAL PROFILE>"]},
    {"kind": "gap", "text": "<one short sentence>", "topic": "<the missing requirement in 1-5 words, as the posting words it>", "src": <number of the posting sentence that states it, e.g. 7>},
    {"kind": "risk", "text": "<one short sentence>", "src": <number of the posting sentence that creates the risk, e.g. 12>}
  ],
  "essential_mismatch": null,
  "rationale": "<two or three sentences explaining the factor scores>"
}
Rules:
- Every strength must cite the fact ids that document it. Never name an employer, tool, metric or date the cited facts do not contain.
- The posting is shown as numbered sentences [S1], [S2] and so on. Cite them ONLY by number in "src" (one number, or a list of up to three); never retype posting text.
- A gap is a posting requirement the profile does not document. Give the missing thing as "topic" and the number of the sentence that states it. Never list as a gap anything the profile documents.
- A risk is a real tradeoff (schedule, eligibility, contract length, travel, commute), citing the sentence number in "src". Workplace or employment arrangement alone, and pay, are never risks.
- essential_mismatch stays null unless the posting makes a qualification indispensable AND the profile shows the candidate lacks it; then use {"src": <posting sentence number>, "fact_ids": ["<ids>"]}.
- Name a place only if it appears in JOB FACTS or the posting, copied exactly. Keep every list item to one short sentence."""

AUDIT_RULES = """You audit a job-match assessment written by another model. You get a numbered list of CLAIMS; each shows the evidence it cites.
Return a verdict for EVERY claim id, no exceptions. Judge only against the text given.
- strength: ok only if the cited FACT TEXT really says what the claim says the candidate has. Not ok if the claim adds an employer, tool, metric, date or scope the facts do not state.
- gap: ok only if the QUOTE states a requirement or preference of the posting AND the APPROVED FACTS below do not document it. Not ok if the facts do document it.
- risk: ok only if the QUOTE shows a genuine tradeoff (schedule, eligibility, contract length, travel, commute). Not ok if it is only the workplace or employment arrangement, or about pay.
- essential_mismatch: ok only if the QUOTE makes a qualification indispensable and the cited facts show the candidate lacks it.
- rationale: ok only if every statement in the sentence is supported by the APPROVED FACTS or the POSTING and it invents nothing.
Return ONLY JSON: {"verdicts": [{"id": "<claim id>", "ok": true}, {"id": "<claim id>", "ok": false, "why": "<at most 12 words>"}]}. Give "why" only when ok is false."""


# ------------------------------------------------------------------------------------------------------------------------ helpers
def squash(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def profile_facts(profile: dict) -> dict[str, str]:
    """Every {id, text} pair anywhere in the verified profile, by id."""
    found: dict[str, str] = {}

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("id"), str) and isinstance(node.get("text"), str):
                found[node["id"]] = node["text"]
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(profile)
    return found


def profile_text(profile: dict) -> str:
    return squash(json.dumps(profile, ensure_ascii=False))


def mentions(text: str, topic: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(squash(topic)) + r"(?![a-z0-9])", squash(text)) is not None


def normalise_places(text: str) -> str:
    t = squash(text)
    for name in sorted(STATES, key=len, reverse=True):
        t = re.sub(rf"(?<![a-z]){name}(?![a-z])", STATES[name], t)
    return re.sub(r"[^a-z0-9 ]", " ", re.sub(r"\b\d{5}(-\d{4})?\b", " ", t)).replace("  ", " ")


def place_problems(texts: list[str], posting: str) -> list[str]:
    haystack = re.sub(r"\s+", " ", normalise_places(posting))
    out = []
    for text in texts:
        for city, state in PLACE.findall(str(text)):
            if squash(city) in NOT_PLACES:
                continue
            if re.sub(r"\s+", " ", normalise_places(f"{city} {state}")) not in haystack:
                out.append(f"'{city}, {state}' is not a place named in this posting")
    return out


def hourly_points(value: float, thresholds: tuple) -> int:
    full, high, mid = thresholds
    return 10 if value >= full else 7 if value >= high else 4 if value >= mid else 0


def pay_choices(compensation: str, *, settings: SearchSettings) -> set[int]:
    """The Factor F values the listed pay allows (rubric table; annual / 2,080). 'Not listed' is exactly 5; a range allows everything between its ends."""
    if not settings.pay_points_hourly:          # no pay target stated: the rubric gives 5 whatever is listed
        return {5}
    text = (compensation or "").lower()
    numbers = []
    for amount, k in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(k)?", text):
        value = float(amount.replace(",", "")) * (1000 if k else 1)
        numbers.append(value / 2080 if value >= 1000 else value)
    if not numbers:
        return {5} if re.search(r"not listed|not stated|unknown|^$", text) or not text.strip() else {0, 4, 5, 7, 10}
    points = [hourly_points(v, settings.pay_points_hourly) for v in numbers]
    return {p for p in (0, 4, 7, 10) if min(points) <= p <= max(points)}


# ------------------------------------------------------------------------------------------------------------------------ the writer's draft
def validate_draft(raw: str, job: dict, root: Path, location_kind: str) -> tuple[dict, list[str]]:
    """-> (draft, problems). The draft has the factors, claims, the computed MatchAnalysis and the score arithmetic. Problems are sent back on the one retry."""
    from .batch_scoring import prohibited_hits          # local import: batch_scoring imports this module
    value = (raw or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, flags=re.DOTALL | re.IGNORECASE)
    value = fenced.group(1).strip() if fenced else value
    try:
        payload = json.loads(value[value.find("{"):value.rfind("}") + 1])
    except ValueError:
        return {}, ["the answer is not a valid JSON object"]
    if not isinstance(payload, dict):
        return {}, ["the answer is not a JSON object"]
    profile = read_json(Path(root) / "00_profile" / "verified_experience.json") if (Path(root) / "00_profile" / "verified_experience.json").is_file() else {}
    facts, known = profile_facts(profile), profile_text(profile)
    from .job_snapshot import snapshot_description
    posting = snapshot_description(root, job)
    posting_squashed = squash(posting)
    segments = posting_segments(posting)
    problems: list[str] = []

    factors = payload.get("factors") if isinstance(payload.get("factors"), dict) else {}
    values = {}
    for key, top in FACTOR_MAX.items():
        v = factors.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= top:
            problems.append(f"factor {key} must be an integer from 0 to {top}")
        else:
            values[key] = v
    allowed_f = pay_choices(job.get("compensation", ""), settings=settings_for(root))
    f_value = factors.get("F")
    if len(allowed_f) == 1:
        values["F"] = next(iter(allowed_f))                  # the listed pay allows exactly one value: the program sets it, whatever the writer wrote
    elif isinstance(f_value, bool) or f_value not in allowed_f:
        problems.append(f"factor F must be one of {sorted(allowed_f)} for the listed pay ({job.get('compensation') or 'not listed'})")
    else:
        values["F"] = f_value
    values["G"] = 0 if location_kind == "outside" else 7 if location_kind in ("oc", "remote_ok", "tied_remote", "unresolved") else (
        factors.get("G") if factors.get("G") in (0, 7) else 7)
    values["H"] = 3                                                                  # rubric: every listed arrangement scores 3

    claims, texts = [], []
    raw_claims = payload.get("claims") if isinstance(payload.get("claims"), list) else []
    if not raw_claims:
        problems.append("claims must be a non-empty list")
    counts = {"strength": 0, "gap": 0, "risk": 0}
    for item in raw_claims:
        if not isinstance(item, dict) or item.get("kind") not in counts or not str(item.get("text", "")).strip():
            problems.append("every claim needs a kind (strength, gap or risk) and text")
            continue
        kind, text = item["kind"], str(item["text"]).strip()[:300]
        counts[kind] += 1
        claim = {"kind": kind, "text": text}
        texts.append(text)
        quote, src_problem = quote_from_source(item, segments) if kind != "strength" else ("", "")
        if src_problem:
            problems.append(f"{kind} '{text[:60]}': {src_problem}")
        if kind == "strength":
            ids = item.get("fact_ids") if isinstance(item.get("fact_ids"), list) else []
            missing = [i for i in ids if i not in facts]
            if not ids or missing:
                problems.append(f"strength '{text[:60]}' must cite fact ids from the profile" + (f" ({missing} do not exist)" if missing else ""))
            claim["fact_ids"] = [i for i in ids if i in facts]
        else:
            if not quote or squash(quote) not in posting_squashed:
                problems.append(f"{kind} '{text[:60]}': the quote is missing or is not copied exactly from the posting")
            claim["quote"] = quote
            if kind == "gap":
                topic = str(item.get("topic") or "").strip()
                if not topic or len(topic.split()) > 6:
                    problems.append(f"gap '{text[:60]}' needs a topic of 1 to 6 words")
                # Phrase presence or absence is only a HINT for the auditor, never a verdict: the absence of a phrase does not prove a skill is missing
                # (the profile may say it differently) and its presence does not prove it is held (it may say "learning X"). Llama judges the meaning.
                claim["topic"] = topic
                claim["topic_in_quote"] = mentions(quote, topic)
                claim["profile_hits"] = [i for i, fact in facts.items() if mentions(fact, topic)] or ([] if not mentions(known, topic) else ["profile skills list"])
            if kind == "risk" and PAY.search(text):
                problems.append("a risk is about pay; the rubric scores pay in Factor F and says pay is never a risk")
        claims.append(claim)
    if not counts["strength"]:
        problems.append("at least one strength citing profile facts is required")

    mismatch = payload.get("essential_mismatch")
    if mismatch not in (None, ""):
        ids = mismatch.get("fact_ids") if isinstance(mismatch, dict) and isinstance(mismatch.get("fact_ids"), list) else []
        quote, src_problem = quote_from_source(mismatch, segments) if isinstance(mismatch, dict) else ("", "")
        if src_problem:
            problems.append(f"essential_mismatch: {src_problem}")
        if not quote or squash(quote) not in posting_squashed or any(i not in facts for i in ids):
            problems.append("essential_mismatch needs an exact posting quote and real fact ids, or must be null")
            mismatch = None
        else:
            mismatch = {"quote": quote, "fact_ids": ids}
    else:
        mismatch = None

    rationale = str(payload.get("rationale") or "").strip()
    if not rationale:
        problems.append("a rationale is required")
    elif VERDICT_WORDS.search(rationale):
        problems.append("the rationale states a score or recommendation; the program computes those")
    texts.append(rationale)
    problems += place_problems(texts, posting + " " + job.get("location", ""))
    strengths = [c["text"] for c in claims if c["kind"] == "strength"]
    problems += prohibited_hits({"strengths": strengths, "rationale": rationale}, root)
    if problems:
        return {}, list(dict.fromkeys(problems))

    total = sum(values.values())
    score, notes = min(100, total), []
    if location_kind == "outside":
        if score > 49:
            notes.append(f"Capped at 49: onsite or hybrid role outside {settings_for(root).area_label} (rubric hard rule 1).")
        score = min(score, 49)
    if mismatch:
        if score > 59:
            notes.append("Capped at 59: the posting makes a qualification indispensable that the profile does not document (rubric hard rule 2).")
        score = min(score, 59)
    match = {"score": score, "recommendation": expected_recommendation(score), "strengths": strengths,
             "gaps": [c["text"] for c in claims if c["kind"] == "gap"], "risks": [c["text"] for c in claims if c["kind"] == "risk"],
             "rationale": " ".join([rationale] + notes)}
    MatchAnalysis.model_validate(match)
    return {"factors": values, "total_before_caps": total, "claims": claims, "essential_mismatch": mismatch, "rationale": rationale, "match": match}, []


# ------------------------------------------------------------------------------------------------------------------------ the audit
def audit_claims(draft: dict, facts: dict[str, str]) -> dict[str, dict]:
    """claim id -> {kind, text, evidence}. Everything the auditor must judge: every strength, gap, risk, essential_mismatch and rationale sentence."""
    from .auto_builder import _sentences
    out: dict[str, dict] = {}
    n = {"strength": 0, "gap": 0, "risk": 0}
    for claim in draft["claims"]:
        n[claim["kind"]] += 1
        cid = f"{claim['kind']}:{n[claim['kind']]}"
        if claim["kind"] == "strength":
            evidence = " | ".join(f"{i}: {facts.get(i, '')}" for i in claim["fact_ids"])
        elif claim["kind"] == "gap":
            hits = claim.get("profile_hits") or []
            evidence = (f"missing topic: {claim['topic']} | posting quote: {claim['quote']} | "
                        + ("the exact topic phrase is NOT in the quote, so judge whether the quote really requires it (or a synonym) | " if not claim.get("topic_in_quote", True) else "")
                        + (f"the profile text contains this phrase at {', '.join(hits)}: judge whether it shows the skill is held or only mentioned"
                           if hits else "no exact phrase match in the profile (NOT proof it is missing): judge against ALL approved facts, including synonyms and related experience"))
        else:
            evidence = f"posting quote: {claim['quote']}"
        out[cid] = {"kind": claim["kind"], "text": claim["text"], "evidence": evidence}
    if draft.get("essential_mismatch"):
        m = draft["essential_mismatch"]
        out["essential_mismatch:1"] = {"kind": "essential_mismatch", "text": "The posting makes a qualification indispensable that the profile lacks.",
                                       "evidence": f"posting quote: {m['quote']} | cited facts: " + " | ".join(f"{i}: {facts.get(i, '')}" for i in m["fact_ids"])}
    for i, sentence in enumerate(_sentences(draft["rationale"]), 1):
        out[f"rationale:{i}"] = {"kind": "rationale", "text": sentence, "evidence": "judge against APPROVED FACTS and POSTING"}
    return out


def audit_prompt(claims: dict[str, dict], profile: dict, work_preferences: dict, prohibited: dict, posting: str) -> str:
    from .auto_builder import _facts_block
    lines = [f"{cid} [{c['kind']}] {c['text']}\n    evidence -> {c['evidence']}" for cid, c in claims.items()]
    return "\n".join([AUDIT_RULES, "", "APPROVED FACTS (complete):", _facts_block(profile), "", "WORK PREFERENCES:", json.dumps(work_preferences, ensure_ascii=False),
                      "", "PROHIBITED CLAIMS:", json.dumps(prohibited, ensure_ascii=False), "", "POSTING (complete):", posting, "", "CLAIMS TO AUDIT:", *lines,
                      "", "Return the JSON now, with a verdict for every claim id."])


def parse_verdicts(raw: str, claims: dict[str, dict]) -> tuple[list[dict], list[str]]:
    """-> (objections, problems). Problems (unparsable, a claim without a verdict, an unknown id, a duplicate) make the audit incomplete."""
    try:
        data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        items = data.get("verdicts")
    except ValueError:
        return [], ["the auditor did not return valid JSON"]
    if not isinstance(items, list):
        return [], ["the auditor's JSON has no verdicts list"]
    seen, objections, problems = set(), [], []
    for item in items:
        cid = item.get("id") if isinstance(item, dict) else None
        if cid not in claims:
            problems.append(f"verdict for unknown claim {cid!r}")
        elif cid in seen:
            problems.append(f"two verdicts for {cid}")
        elif not isinstance(item.get("ok"), bool):
            problems.append(f"verdict for {cid} is not true or false")
        else:
            seen.add(cid)
            if not item["ok"]:
                objections.append({"id": cid, "kind": claims[cid]["kind"], "claim": claims[cid]["text"], "why": str(item.get("why", ""))[:160]})
    missing = [c for c in claims if c not in seen]
    if missing:
        problems.append(f"no verdict for: {', '.join(missing)}")
    return objections, problems
