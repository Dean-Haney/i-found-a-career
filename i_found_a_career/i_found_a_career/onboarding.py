from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from docx import Document
from pypdf import PdfReader

from .storage import now_iso, read_json, slug, write_json_atomic


STEPS = ("identity", "resume", "preferences", "experience", "review")


def state_path(root: Path) -> Path:
    return root / "00_profile" / "onboarding_state.json"


def load_state(root: Path) -> dict:
    path = state_path(root)
    if path.exists():
        return read_json(path)
    return {"schema_version": 1, "step": "identity", "started_at": now_iso()}


def save_state(root: Path, state: dict) -> None:
    state["updated_at"] = now_iso()
    write_json_atomic(state_path(root), state)


def safe_upload_name(value: str) -> str:
    source = Path(value).name
    stem = slug(Path(source).stem, 70) or "resume"
    suffix = Path(source).suffix.lower()
    if suffix not in {".docx", ".pdf"}:
        raise ValueError("Resume must be a DOCX or PDF file.")
    return f"{stem}{suffix}"


def extract_resume_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        document = Document(path)
        parts = [paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for row in table.rows:
                text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                if text:
                    parts.append(text)
        return "\n".join(parts)
    if path.suffix.lower() == ".pdf":
        return "\n".join((page.extract_text() or "").strip() for page in PdfReader(path).pages).strip()
    raise ValueError("Unsupported resume format.")


def store_resume(root: Path, uploaded) -> tuple[str, str]:
    filename = safe_upload_name(uploaded.filename or "")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    source = root / "00_profile" / "source_documents" / f"{stamp}_{filename}"
    uploaded.save(source)
    if source.stat().st_size > 10 * 1024 * 1024:
        source.unlink(missing_ok=True)
        raise ValueError("Resume exceeds the 10 MB local upload limit.")
    text = extract_resume_text(source)
    if not text.strip():
        source.unlink(missing_ok=True)
        raise ValueError("No readable text could be extracted from that resume.")
    baseline = root / "01_baseline_resume" / f"Original_Baseline_{stamp}{source.suffix.lower()}"
    shutil.copy2(source, baseline)
    text_path = root / "00_profile" / "source_documents" / f"{stamp}_resume_text.txt"
    text_path.write_text(text.rstrip() + "\n", encoding="utf-8")
    return str(baseline.relative_to(root)).replace("\\", "/"), str(text_path.relative_to(root)).replace("\\", "/")


# ---------------------------------------------------------------- suggestions from the résumé text (no model, no network)
_HEADINGS = {
    "experience": ("experience", "work experience", "professional experience", "relevant experience", "employment", "employment history", "work history", "projects"),
    "education": ("education", "education and training", "education and certifications", "certifications", "training"),
    "skills": ("skills", "technical skills", "core skills", "core competencies", "skills and tools", "key skills"),
    "service": ("military service", "community involvement", "volunteer experience", "volunteering", "service"),
    "other": ("summary", "professional summary", "profile", "objective", "references", "interests", "awards", "publications", "contact"),
}
_MONTH = r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+|\d{1,2}/)?"
_DATES = re.compile(rf"\(?\b{_MONTH}(?:19|20)\d\d\s*(?:-|–|—|to)\s*(?:{_MONTH}(?:19|20)\d\d|present|current|now)\b\)?", re.I)
_BULLET = re.compile(r"^\s*(?:[•●▪◦‣∙*]|-\s)\s*")
_PLACE = re.compile(r"^(?:[A-Z][\w .'-]+,\s*(?:[A-Z]{2}|[A-Z][a-z]+)|remote)$", re.I)
_COMPANY = re.compile(r"\b(inc|llc|ltd|corp|corporation|company|group|university|college|district|county|city of|bank|hospital|school|services|solutions)\b", re.I)


def _heading(line: str) -> str | None:
    text = re.sub(r"[^a-z ]", "", line.lower().replace("&", "and")).strip()
    return next((key for key, names in _HEADINGS.items() if text in names), None) if len(line) <= 45 else None


def _header_like(line: str) -> bool:
    return len(line) <= 90 and not _BULLET.match(line) and not line.rstrip().endswith((".", ";", ":"))


def _split_header(text: str) -> list[str]:
    return [p.strip(" ,|()-–—") for p in re.split(r"\s+[|—–]\s+|\s+-\s+|\s*\t+\s*|\s{3,}|\s+at\s+|\s*\|\s*", text) if p.strip(" ,|()-–—")]


def _roles(section: list[str]) -> list[dict]:
    dated = [i for i, line in enumerate(section) if _DATES.search(line) and not _BULLET.match(line)]
    blocks = []
    for index in dated:
        start = index
        inline = _DATES.sub("", section[index]).strip(" ,|()-–—")
        wanted = 2 if not inline else (1 if len(_split_header(inline)) < 2 else 0)
        while wanted and start > 0 and start - 1 not in dated and _header_like(section[start - 1]) and (not blocks or start - 1 > blocks[-1][1]):
            start, wanted = start - 1, wanted - 1
        blocks.append((start, index))
    roles = []
    for number, (start, index) in enumerate(blocks):
        end = blocks[number + 1][0] if number + 1 < len(blocks) else len(section)
        header = [*section[start:index], _DATES.sub("", section[index])]
        body = section[index + 1:end]
        parts = [p for line in header for p in _split_header(line)]
        if len(parts) < 2 and body and _header_like(body[0]) and len(body[0].split()) <= 8:
            parts += _split_header(body.pop(0))
        if len(parts) == 1 and not _PLACE.match(parts[0]) and not re.search(r",\s*(inc|llc|ltd)\b", parts[0], re.I):
            parts = [p.strip() for p in parts[0].split(",", 1)]          # "Title, Employer" on one line
        place = next((p for p in parts if _PLACE.match(p)), "")
        names = [p for p in parts if p != place]
        title, employer = (names + ["", ""])[:2]
        if _COMPANY.search(title) and not _COMPANY.search(employer):
            title, employer = employer, title
        facts = [_BULLET.sub("", line).strip() for line in body if len(line.strip()) > 3]
        roles.append({"employer": employer, "title": title, "dates": _DATES.search(section[index]).group(0).strip("() "),
                      "location": place, "facts": [{"text": fact} for fact in facts]})
    return roles


def suggest_profile(text: str) -> dict:
    """Best-effort reading of a résumé. These are SUGGESTIONS for the user to correct: nothing here is saved or treated as fact
    until the user submits the form and approves the review step."""
    sections: dict[str, list[str]] = {}
    current = None
    for line in (l.strip() for l in (text or "").splitlines()):
        if not line:
            continue
        found = _heading(line)
        if found:
            current = found
        elif current and current != "other":
            sections.setdefault(current, []).append(line)
    skills: list[str] = []
    for line in sections.get("skills", []):
        line = _BULLET.sub("", line)
        line = line.split(":", 1)[1] if ":" in line[:40] else line
        skills += [s.strip(" .") for s in re.split(r"[,;|•·]", line) if 1 < len(s.strip(" .")) <= 50]
    education = []
    for line in sections.get("education", []):
        parts = _split_header(_DATES.sub("", _BULLET.sub("", line))) or [line]
        if len(parts) == 1 and "," in parts[0]:
            parts = [p.strip() for p in parts[0].split(",", 1)]
        education.append({"degree": parts[0], "school": parts[1] if len(parts) > 1 else ""})
    return {"experience": _roles(sections.get("experience", [])), "skills": list(dict.fromkeys(skills))[:60],
            "education": education[:8], "service": [_BULLET.sub("", l) for l in sections.get("service", [])][:10]}


def lines(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[\r\n,]+", value or "") if item.strip()]


def fact_lines(value: str) -> list[str]:
    """Keep commas inside factual resume bullets; only a new line starts a new fact."""
    return [item.strip().lstrip("•-* ").strip() for item in (value or "").splitlines()
            if item.strip().lstrip("•-* ").strip()]


def build_experience(form) -> list[dict]:
    employers = form.getlist("employer")
    titles = form.getlist("title")
    dates = form.getlist("dates")
    locations = form.getlist("role_location")
    facts = form.getlist("facts")
    experience = []
    for index in range(max(len(employers), len(titles), len(facts))):
        employer = employers[index].strip() if index < len(employers) else ""
        title = titles[index].strip() if index < len(titles) else ""
        role_facts = fact_lines(facts[index] if index < len(facts) else "")
        if not employer and not title and not role_facts:
            continue
        if not employer or not title or not role_facts:
            raise ValueError(f"Role {index + 1} needs an employer, title, and at least one factual bullet.")
        experience_id = f"role_{index + 1:02d}_{slug(employer, 24)}"
        experience.append({
            "id": experience_id, "employer": employer,
            "location": locations[index].strip() if index < len(locations) else "",
            "title": title, "dates": dates[index].strip() if index < len(dates) else "",
            "facts": [{"id": f"role_{index + 1:02d}_fact_{number + 1:02d}", "text": text}
                      for number, text in enumerate(role_facts)],
        })
    if not experience:
        raise ValueError("Add at least one employment or project role before continuing.")
    return experience


def finish(root: Path, state: dict) -> None:
    identity = state.get("identity", {})
    experience = state.get("experience", [])
    if not identity.get("name") or not experience or not state.get("baseline_resume"):
        raise ValueError("Onboarding is incomplete. Return to the missing step.")
    profile = {
        "schema_version": 1, "approved": True, "approved_at": now_iso(),
        "identity": identity, "education": state.get("education", []),
        "service": state.get("service", []), "skills": state.get("skills", []),
        "experience": experience,
    }
    preferences = state.get("preferences", {})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    write_json_atomic(root / "00_profile" / "verified_experience.json", profile)
    write_json_atomic(root / "00_profile" / "work_preferences.json", preferences)
    write_json_atomic(root / "00_profile" / "versions" / f"profile_{stamp}.json", profile)
    write_json_atomic(root / "00_profile" / "versions" / f"preferences_{stamp}.json", preferences)
    prohibited = root / "00_profile" / "prohibited_claims.json"
    if not prohibited.exists():
        write_json_atomic(prohibited, {"claims": [], "rule": "Never invent or strengthen unsupported claims."})
    config_path = root / "config" / "agent_config.json"
    config = read_json(config_path) if config_path.exists() else {
        "agent_name": "I FOUND A CAREER", "interface": "local_web",
        "human_review_required": True, "allow_application_submission": False,
        "allow_external_contact": False, "timezone": "America/Los_Angeles",
    }
    config["baseline_resume"] = state["baseline_resume"]
    config["onboarding_completed_at"] = now_iso()
    write_json_atomic(config_path, config)
    state["step"] = "complete"
    state["completed_at"] = now_iso()
    save_state(root, state)
