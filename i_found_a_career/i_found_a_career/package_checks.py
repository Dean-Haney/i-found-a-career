"""Deterministic hard checks on a generated PreparationResult, run BEFORE any model audit and again before a package is written.

These enforce rules that the prompt only asks for. Each finding names the rule and the offending text so it can be fed back to the
builder. Nothing here judges meaning; it checks structure, counts, exact copies and whether numbers, contacts and named tools appear
in the evidence the builder was given.

Installation-specific ordering (which fact IDs must lead a role) lives in config/package_checks.json (private, git-ignored):
  {"ordered_role": {"experience_id": "...", "lead_fact_ids": ["a","b"], "pool_fact_ids": ["c","d","e"], "max_pool": 3}}
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .models import PreparationResult
from .storage import read_json

_NUMBER = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"\(?\b\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9+#&.'-]*")
_OWNERSHIP = {"led", "lead", "leads", "leading", "managed", "manage", "manages", "managing", "owned", "owns", "own", "directed", "directs", "supervised",
              "supervises", "oversaw", "oversee", "oversees", "headed", "spearheaded", "responsible", "negotiated", "negotiate", "negotiates"}
_NUMBER_WORDS = {"two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "twenty", "thirty", "forty", "fifty",
                 "hundred", "thousand", "million", "billion", "dozen", "decade", "decades"}
_EMPLOYER_CUE = re.compile(r"\b(requires?|required|requirements?|requested|seeks?|seeking|looking for|your (?:posting|team|role|position|organi[sz]ation|company)|"
                           r"(?:the|this) (?:role|position|posting|job|team|employer)\b[^.]{0,40}\b(?:requires?|calls for|asks|needs|involves|includes|states))", re.IGNORECASE)
_APPLICANT_CLAIM = re.compile(r"\b(?:I|I'm|I've|I'd)\s*(?:also\s+|currently\s+|fully\s+)?(?:hold|have|had|possess|am|'m|'ve|speak|spoke|can|carry|maintain|meet|satisfy|work|worked|deliver)\b|\bmy\b|\bmyself\b",
                              re.IGNORECASE)
_MATCH_FIELDS = ("score", "recommendation", "strengths", "gaps", "risks", "rationale")


@dataclass(frozen=True)
class Finding:
    code: str
    message: str
    where: str = ""      # key from generated_strings(), e.g. "summary", "bullet:<role>:<n>", "competency_3", "cover_letter"
    token: str = ""      # the offending word / number / address, when the finding is about one
    sentence: str = ""   # the exact sentence, when only that sentence (not every sentence with the token) is at fault

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "where": self.where, "token": self.token, "sentence": self.sentence}


def load_check_config(root: Path) -> dict:
    default = json.loads((Path(__file__).resolve().parents[1] / "config" / "defaults" / "package_checks.default.json").read_text(encoding="utf-8"))
    local = root / "config" / "package_checks.json"
    if local.is_file():
        default.update({k: v for k, v in read_json(local).items() if not k.startswith("_")})
    return default


def _norm_number(token: str) -> str:
    return token.replace(",", "").lstrip("$").rstrip("%").rstrip(".")


def _numbers(text: str) -> set[str]:
    return {_norm_number(t) for t in _NUMBER.findall(text or "")}


def _words(text: str) -> set[str]:
    return {w.lower().strip(".'-") for w in _WORD.findall(text or "")}


def generated_strings(result: PreparationResult) -> dict[str, str]:
    """Every user-facing piece of text, keyed so findings and audits can point at it."""
    out = {"headline": result.resume.headline, "summary": result.resume.summary}
    for i, item in enumerate(result.resume.competencies):
        out[f"competency_{i + 1}"] = item
    for role in result.resume.roles:
        for i, bullet in enumerate(role.bullets):
            out[f"bullet:{role.experience_id}:{i + 1}"] = bullet.text
    out["cover_letter"] = result.cover_letter
    out["interview_opening"] = result.interview_opening
    out["follow_up_script"] = result.follow_up_script
    return out


def run_checks(result: PreparationResult, *, profile: dict, packet: dict, config: dict, include_cover_letter: bool,
               posting: str, preferences: dict | None = None) -> list[Finding]:
    found: list[Finding] = []
    profile_text = json.dumps(profile, ensure_ascii=False)
    evidence_text = " ".join([profile_text, posting or "", json.dumps(preferences or {}, ensure_ascii=False),
                              json.dumps({k: v for k, v in packet.items() if k != "description"}, ensure_ascii=False, default=str)])
    strings = generated_strings(result)

    # 1. competency cap
    cap = int(config.get("max_competencies") or 12)
    if len(result.resume.competencies) > cap:
        found.append(Finding("competency_cap", f"{len(result.resume.competencies)} competencies; the limit is {cap}. Keep the {cap} most relevant."))

    # 2. no AI tool / vendor names unless the approved profile itself names them
    approved_words = _words(profile_text)
    for name in config.get("forbidden_tool_names") or []:
        key = name.lower()
        if key in approved_words:
            continue
        pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(key) + r"(?![A-Za-z0-9])", re.IGNORECASE)
        for where, text in strings.items():
            if pattern.search(text or ""):
                found.append(Finding("ai_tool_name", f"'{name}' is named in {where}. Do not name AI tools, models or vendors.", where, name))

    # 3. pre-application match must be copied exactly when present
    pre = packet.get("pre_application_match")
    if pre:
        for field in _MATCH_FIELDS:
            if getattr(result.match, field) != pre.get(field):
                found.append(Finding("match_not_copied", f"result.match.{field} differs from pre_application_match. Copy pre_application_match exactly."))

    # 4. cover letter present iff requested
    if include_cover_letter and not result.cover_letter.strip():
        found.append(Finding("cover_letter_missing", "A cover letter was requested but cover_letter is empty."))
    if not include_cover_letter and result.cover_letter.strip():
        found.append(Finding("cover_letter_unrequested", "No cover letter was requested but cover_letter is not empty."))

    # 5. installation-specific role ordering
    ordered = config.get("ordered_role")
    if ordered:
        role = next((r for r in result.resume.roles if r.experience_id == ordered["experience_id"]), None)
        if role is not None:
            lead, pool = list(ordered["lead_fact_ids"]), list(ordered["pool_fact_ids"])
            cited = [list(b.source_fact_ids) for b in role.bullets]
            if cited[:len(lead)] != [[f] for f in lead]:
                found.append(Finding("bullet_order", f"The first {len(lead)} bullets of {role.experience_id} must cite exactly {lead} in that order, one fact each."))
            rest = cited[len(lead):]
            if len(rest) > int(ordered.get("max_pool", 3)):
                found.append(Finding("pool_limit", f"{role.experience_id} has {len(rest)} extra bullets; at most {ordered.get('max_pool', 3)} are allowed."))
            flat = [c[0] for c in rest if len(c) == 1]
            if len(flat) != len(rest) or any(f not in pool for f in flat) or flat != sorted(flat, key=pool.index if all(f in pool for f in flat) else str):
                found.append(Finding("pool_order", f"Bullets after the lead sequence must each cite one fact from {pool}, in that order."))

    # 6. numbers must appear in the evidence given to the builder
    evidence_numbers = _numbers(evidence_text)
    for where, text in strings.items():
        for token in _NUMBER.findall(text or ""):
            if _norm_number(token) and _norm_number(token) not in evidence_numbers:
                found.append(Finding("unsupported_number", f"'{token}' in {where} does not appear in the approved profile, posting or preferences.", where, token))

    # 7. contacts must be verified (profile identity, job packet contacts, posting)
    allowed_contacts = {m.lower() for m in _EMAIL.findall(evidence_text)} | {re.sub(r"\D", "", p) for p in _PHONE.findall(evidence_text)}
    for where in ("cover_letter", "follow_up_script", "interview_opening"):
        text = strings[where]
        for email in _EMAIL.findall(text):
            if email.lower() not in allowed_contacts:
                found.append(Finding("unverified_contact", f"E-mail '{email}' in {where} is not a verified contact.", where, email))
        for phone in _PHONE.findall(text):
            if re.sub(r"\D", "", phone) not in allowed_contacts:
                found.append(Finding("unverified_contact", f"Phone '{phone}' in {where} is not a verified contact.", where, phone))

    # 7b. internal fact IDs must never leak into prose (found in a real synthetic build: "... (syn_01, syn_02)" inside a cover letter)
    fact_ids = {f["id"] for role in profile.get("experience", []) for f in role.get("facts", [])}
    for where, text in strings.items():
        for fid in sorted(fact_ids):
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(fid) + r"(?![A-Za-z0-9_])", text or ""):
                found.append(Finding("fact_id_in_text", f"The internal fact ID '{fid}' appears in {where}. Citations belong only in source_fact_ids, never in the text.", where, fid))

    # 7c. ownership / leadership verbs and spelled-out quantities must be in the evidence the claim rests on
    # (the prompt forbids turning supporting work into ownership; a real model audit missed exactly this, so it is enforced here)
    facts = {f["id"]: f["text"] for role in profile.get("experience", []) for f in role.get("facts", [])}
    profile_words = _words(profile_text)
    evidence_words_all = _words(evidence_text)
    for role in result.resume.roles:
        for i, bullet in enumerate(role.bullets, 1):
            where, cited = f"bullet:{role.experience_id}:{i}", _words(" ".join(facts.get(fid, "") for fid in bullet.source_fact_ids))
            for verb in sorted(_OWNERSHIP & _words(bullet.text) - cited):
                found.append(Finding("ownership_claim", f"'{verb}' in {where} is not stated by the facts it cites ({', '.join(bullet.source_fact_ids)}). Do not turn supporting work into leadership or ownership.", where, verb))
            for word in sorted(_NUMBER_WORDS & _words(bullet.text) - cited):
                found.append(Finding("unsupported_number", f"The quantity '{word}' in {where} is not stated by the facts it cites.", where, word))
    for where in ("summary", "cover_letter", "interview_opening"):
        text = strings[where]
        for verb in sorted(_OWNERSHIP & _words(text) - profile_words):
            found.append(Finding("ownership_claim", f"'{verb}' in {where} appears nowhere in the approved profile. Do not claim leadership or ownership the facts do not state.", where, verb))
        if where == "summary":
            for word in sorted(_NUMBER_WORDS & _words(text) - evidence_words_all):
                found.append(Finding("unsupported_number", f"The quantity '{word}' in summary is not in the approved profile or posting.", where, word))

    # 7d. work-style / eligibility claims (supervision, autonomy, relocation, clearance, licence, fluency ...). A POSTING proves only what the EMPLOYER
    # wants; it never proves the candidate has it. So the word must come from the approved applicant facts (profile). The one exception is a sentence
    # that plainly DESCRIBES the employer's requirement ("the role requires a security clearance") and makes no first-person claim; that needs the
    # posting to contain the word. Real case: "delivering results without direct supervision".
    posting_words = _words(posting or "")
    for word in config.get("unsupported_claim_words") or []:
        key = word.lower()
        if key in profile_words:
            continue
        pattern = re.compile(r"(?<![A-Za-z0-9-])" + re.escape(key) + r"(?![A-Za-z0-9-])", re.IGNORECASE)
        for where, text in strings.items():
            prose = where in ("summary", "cover_letter", "interview_opening", "follow_up_script")
            for sentence in (_SENTENCE.split(text or "") if prose else [text or ""]):
                if not pattern.search(sentence):
                    continue
                describes_employer = prose and _EMPLOYER_CUE.search(sentence) and not _APPLICANT_CLAIM.search(sentence) and key in posting_words
                if not describes_employer:
                    found.append(Finding("unsupported_claim", f"'{word}' in {where} is not stated in the approved applicant facts (the posting only shows what the "
                                         "employer wants, not what the candidate has). Do not claim work style, qualification or eligibility the candidate facts do not state.",
                                         where, word, sentence.strip() if prose else ""))

    # 7e. wording the APPLICANT FACTS do not support (generic rules, not a single list)
    found.extend(_wording_findings(result, strings, profile, profile_text, posting or "", packet, config))

    # 8. capitalised terms in bullets that appear nowhere in the evidence (invented tools, employers, products)
    evidence_words = _words(evidence_text)
    for where, text in strings.items():
        if not where.startswith(("bullet:", "summary", "competency_")):
            continue
        for match in re.finditer(r"(?<![.!?]\s)(?<!^)\b([A-Z][A-Za-z0-9+#&]{2,})\b", text or ""):
            if match.group(1).lower() not in evidence_words:
                found.append(Finding("novel_term", f"'{match.group(1)}' in {where} appears nowhere in the approved profile or posting.", where, match.group(1)))
    return _dedupe(found)


_TOKEN = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
_PROSE_FIELDS = ("summary", "cover_letter", "interview_opening", "follow_up_script")


def _stem(word: str) -> str:
    return word.lower() if "-" in word else word.lower()[:5]


def _applicant_vocabulary(profile_text: str) -> set[str]:
    return {_stem(w) for w in _TOKEN.findall(profile_text) if len(w) >= 5 or "-" in w} | {w.lower() for w in _TOKEN.findall(profile_text) if "-" in w}


def _wording_findings(result: PreparationResult, strings: dict[str, str], profile: dict, profile_text: str, posting: str, packet: dict, config: dict) -> list[Finding]:
    """The candidate may be described only in words the approved applicant facts use. A posting shows what the EMPLOYER wants, so posting-only language,
    invented hyphenated modifiers, evaluative adjectives/adverbs and superlatives are findings, unless a sentence plainly describes the employer's
    requirement (cue words, no first-person claim). Bullets must additionally stay inside the facts they cite."""
    out: list[Finding] = []
    neutral = {_stem(w) for w in (config.get("neutral_words") or [])} | {w.lower() for w in config.get("evaluative_neutral") or []}
    ident = (packet.get("identity") or {}) if isinstance(packet, dict) else {}
    own = {_stem(w) for w in _TOKEN.findall(" ".join([str(ident.get("title", "")), str(ident.get("company", ""))]))}
    applicant = _applicant_vocabulary(profile_text)
    applicant_exact = {w.lower() for w in _TOKEN.findall(profile_text)}
    posting_only = {_stem(w) for w in _TOKEN.findall(posting) if len(w) >= 5 or "-" in w} - applicant - neutral - own
    posting_words_exact = {w.lower() for w in _TOKEN.findall(posting)}
    puffery = {w.lower() for w in config.get("puffery_words") or []}
    suffixes = tuple(config.get("evaluative_suffixes") or [])
    eval_neutral = {w.lower() for w in config.get("evaluative_neutral") or []}
    facts = {f["id"]: f["text"] for role in profile.get("experience", []) for f in role.get("facts", [])}

    def reasons(word: str, in_posting_exempt: bool) -> str:
        low, st = word.lower(), _stem(word)
        if low in puffery and low not in applicant_exact:
            return "a superlative or self-praise term the applicant facts do not use"
        if "-" in low:
            if low in applicant or st in neutral or st in own or (in_posting_exempt and low in posting_words_exact):
                return ""
            return "a hyphenated modifier the applicant facts do not use"
        if len(low) < 5 or st in applicant or st in neutral or st in own or low in eval_neutral:
            return ""
        if st in posting_only and not (in_posting_exempt and low in posting_words_exact):
            return "wording taken from the posting, which describes the employer, not the candidate"
        if suffixes and low.endswith(suffixes) and not (in_posting_exempt and low in posting_words_exact):
            return "an evaluative word the applicant facts do not use"
        return ""

    def scan(where: str, text: str, prose: bool, allowed_extra: set[str] | None = None) -> None:
        sentences = _SENTENCE.split(text or "") if prose else [text or ""]
        for sentence in sentences:
            describes = bool(prose and _EMPLOYER_CUE.search(sentence) and not _APPLICANT_CLAIM.search(sentence))
            for word in dict.fromkeys(_TOKEN.findall(sentence)):
                if allowed_extra and _stem(word) in allowed_extra:
                    continue
                why = reasons(word, describes)
                if why:
                    out.append(Finding("unsupported_wording", f"'{word}' in {where} is {why}. Describe the candidate only with the wording of the approved facts, or delete it.",
                                       where, word, sentence.strip() if prose else ""))

    for where, text in strings.items():
        if where.startswith("bullet:"):
            continue
        scan(where, text, where in _PROSE_FIELDS)
    for role in result.resume.roles:
        for i, bullet in enumerate(role.bullets, 1):
            cited = {_stem(w) for fid in bullet.source_fact_ids for w in _TOKEN.findall(facts.get(fid, "")) if len(w) >= 5 or "-" in w}
            scan(f"bullet:{role.experience_id}:{i}", bullet.text, False, cited)
    return out


_SALUTATION = re.compile(r"^\s*dear\b", re.I)
_SIGNOFF = re.compile(r"\n\s*(sincerely|regards|best regards|respectfully|kind regards|thank you)\b[^\n]*,?\s*\n", re.I)


def frame_cover_letter(text: str, candidate_name: str) -> tuple[str, list[str]]:
    """A letter needs a salutation and a sign-off. Adds only those (no claims), and says so."""
    notes: list[str] = []
    body = (text or "").strip()
    if not body:
        return text, notes
    if not _SALUTATION.search(body):
        body = "Dear Hiring Manager,\n\n" + body
        notes.append("cover letter: added the salutation 'Dear Hiring Manager,'")
    if not _SIGNOFF.search(body + "\n"):
        body = body + f"\n\nSincerely,\n{candidate_name}"
        notes.append("cover letter: added the sign-off 'Sincerely,' and the candidate's name")
    return body, notes


def _dedupe(findings: list[Finding]) -> list[Finding]:
    seen, out = set(), []
    for f in findings:
        if (f.code, f.message, f.sentence) not in seen:
            seen.add((f.code, f.message, f.sentence))
            out.append(f)
    return out


# ---------- conservative automatic repair ----------
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_PRUNABLE = {"ai_tool_name", "unsupported_number", "unverified_contact", "fact_id_in_text", "ownership_claim", "novel_term", "unsupported_claim", "unsupported_wording"}
REWRITE_FIRST = {"unsupported_wording", "unsupported_claim"}      # worth a writer rewrite before any removal


def _names(tokens: set[str]) -> list[str]:
    return sorted(("unsupported claim: " + t[1:]) if t.startswith("\0") else t for t in tokens if t)


def prune(result: PreparationResult, findings: list[Finding], profile: dict) -> tuple[PreparationResult, list[str], list[Finding]]:
    """Remove ONLY what the checks flagged; add nothing new.
      * a flagged sentence in the summary, cover letter, interview opening or follow-up script is deleted (never the last summary sentence);
      * a flagged competency is deleted;
      * a flagged resume bullet is replaced by the approved text of the fact it cites, verbatim.
    Returns (result, notes, findings that cannot be repaired this way)."""
    data = result.model_dump()
    facts = {f["id"]: f["text"] for role in profile.get("experience", []) for f in role.get("facts", [])}
    notes, remaining = [], []
    drop_sentence: dict[str, set[str]] = {}
    drop_comp: set[int] = set()
    fix_bullet: set[tuple[str, int]] = set()
    for f in findings:
        if f.code not in _PRUNABLE or not f.where:
            remaining.append(f)
        elif f.where.startswith("competency_"):
            drop_comp.add(int(f.where.split("_")[1]) - 1)
        elif f.where.startswith("bullet:"):
            _, role_id, n = f.where.split(":")
            fix_bullet.add((role_id, int(n) - 1))
        elif f.where in ("summary", "cover_letter", "interview_opening", "follow_up_script"):
            # a finding that names its exact sentence removes only that sentence (so a legitimate sentence that merely describes the
            # employer's requirement survives); otherwise every sentence containing the token goes
            drop_sentence.setdefault(f.where, set()).add(("\0" + f.sentence) if f.sentence else f.token)
        else:
            remaining.append(f)

    def strip(text: str, tokens: set[str]) -> tuple[str, int]:
        parts = [p for p in _SENTENCE.split(text) if p.strip()]
        exact = {t[1:] for t in tokens if t.startswith("\0")}
        words = [t for t in tokens if t and not t.startswith("\0")]
        keep = [p for p in parts if p.strip() not in exact and not any(re.search(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", p, re.IGNORECASE) for t in words)]
        return " ".join(keep), len(parts) - len(keep)

    for where, tokens in drop_sentence.items():
        if where == "summary":
            new, removed = strip(data["resume"]["summary"], tokens)
            if new and removed:
                data["resume"]["summary"] = new
                notes.append(f"summary: removed {removed} sentence(s) containing {_names(tokens)}")
            elif removed:
                remaining.extend(f for f in findings if f.where == "summary")
        elif where == "cover_letter":
            paragraphs, removed_total = [], 0
            for para in data["cover_letter"].split("\n\n"):
                new, removed = strip(para, tokens)
                removed_total += removed
                if new.strip():
                    paragraphs.append(new)
            data["cover_letter"] = "\n\n".join(paragraphs)
            notes.append(f"cover letter: removed {removed_total} sentence(s) containing {_names(tokens)}")
        else:
            new, removed = strip(data[where], tokens)
            data[where] = new
            notes.append(f"{where}: removed {removed} sentence(s) containing {_names(tokens)}")
    if drop_comp:
        data["resume"]["competencies"] = [c for i, c in enumerate(data["resume"]["competencies"]) if i not in drop_comp]
        notes.append(f"removed {len(drop_comp)} competency item(s) the approved profile does not support")
    for role in data["resume"]["roles"]:
        for i, bullet in enumerate(role["bullets"]):
            if (role["experience_id"], i) in fix_bullet:
                cited = bullet["source_fact_ids"][0]
                if cited in facts:
                    bullet["text"] = facts[cited]
                    bullet["source_fact_ids"] = [cited]
                    notes.append(f"bullet {role['experience_id']}#{i + 1}: replaced by the approved text of {cited}")
    return PreparationResult.model_validate(data), notes, remaining


def enforce_order(result: PreparationResult, config: dict, profile: dict) -> tuple[PreparationResult, list[str]]:
    """Installation-specific ordering, applied in code: the lead bullets of the ordered role are the model's own bullets citing exactly that
    fact (kept as written), or the approved fact text verbatim when the model skipped one; the optional pool bullets are the model's own valid
    ones in pool order, capped. Bullets that fit neither are dropped. Nothing is invented."""
    ordered = config.get("ordered_role")
    if not ordered:
        return result, []
    data = result.model_dump()
    role = next((r for r in data["resume"]["roles"] if r["experience_id"] == ordered["experience_id"]), None)
    if role is None:
        return result, []
    facts = {f["id"]: f["text"] for r in profile.get("experience", []) if r["id"] == ordered["experience_id"] for f in r.get("facts", [])}
    lead, pool = list(ordered["lead_fact_ids"]), list(ordered["pool_fact_ids"])
    by_fact: dict[str, dict] = {}
    for b in role["bullets"]:
        if len(b["source_fact_ids"]) == 1 and b["source_fact_ids"][0] in facts and b["source_fact_ids"][0] not in by_fact:
            by_fact[b["source_fact_ids"][0]] = b
    new = [by_fact.get(f) or {"text": facts[f], "source_fact_ids": [f]} for f in lead if f in facts]
    new += [by_fact[f] for f in pool if f in by_fact][:int(ordered.get("max_pool", 3))]
    notes = []
    if [(b["text"], b["source_fact_ids"]) for b in new] != [(b["text"], b["source_fact_ids"]) for b in role["bullets"]]:
        filled = [f for f in lead if f not in by_fact]
        notes.append(f"{role['experience_id']}: bullets put in the required order" + (f"; used approved text for {filled}" if filled else ""))
        role["bullets"] = new
    return PreparationResult.model_validate(data), notes
