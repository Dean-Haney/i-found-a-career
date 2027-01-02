from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import pay
from .storage import now_iso, read_json, slug, write_json_atomic


SECTION_HEADINGS = {
    "responsibilities": ("responsibilities", "what you will do", "what you'll do", "duties", "the role"),
    "required_qualifications": ("required qualifications", "requirements", "what you need", "what you will bring", "minimum qualifications", "must have"),
    "preferred_qualifications": ("preferred qualifications", "preferred", "nice to have", "bonus"),
}
STOP_HEADINGS = ("what we offer", "about", "compensation information", "work authorization")


def packet_path(root: Path, job_id: str) -> Path:
    return root / "03_job_queue" / "records" / job_id / "job_packet.json"


def _lines(text: str) -> list[str]:
    return [re.sub(r"^[\s•*\-–—]+", "", line).strip() for line in text.splitlines() if line.strip()]


def _sections(text: str) -> dict[str, list[str]]:
    result = {key: [] for key in SECTION_HEADINGS}
    active = ""
    for line in _lines(text):
        normalized = re.sub(r"[^a-z ]", "", line.lower()).strip()
        heading = next((
            key for key, names in SECTION_HEADINGS.items()
            if any(normalized == name or normalized.startswith(name + " at ") for name in names)
        ), None)
        if heading:
            active = heading
            continue
        if any(normalized == name or normalized.startswith(name + " ") for name in STOP_HEADINGS):
            active = ""
            continue
        if active:
            result[active].append(line)
    return result


def ensure_job_packet(root: Path, job: dict) -> Path:
    path = packet_path(root, job["job_id"])
    if path.exists():
        return path
    description_path = path.parent / "job_description.txt"
    description = description_path.read_text(encoding="utf-8").strip() if description_path.exists() else (job.get("description") or "").strip()
    sections = _sections(description)
    source_url = job.get("source_url", "")
    platform = urlsplit(source_url).netloc.lower().removeprefix("www.") if source_url else ""
    packet = {
        "schema_version": 1,
        "job_id": job["job_id"],
        "identity": {"company": job.get("company", ""), "title": job.get("title", ""),
                     "requisition": job.get("requisition", "")},
        "application": {"source_url": source_url, "source_platform": platform,
                        "captured_at": now_iso()},
        "work_terms": {"location": job.get("location", ""), "remote_status": job.get("remote_status", ""),
                       "compensation": job.get("compensation", ""), "employment_type": job.get("employment_type", ""),
                       "schedule": job.get("schedule", "")},
        "role": {"description": description, "responsibilities": sections["responsibilities"],
                 "required_qualifications": sections["required_qualifications"],
                 "preferred_qualifications": sections["preferred_qualifications"]},
        "match": {"reason": job.get("match_reason", ""), "gaps": []},
        "pre_application_match": job.get("pre_application_match"),
        "contacts": [], "contact_status": "not_researched",
        "contact_research": {"attempted_at": "", "sources_checked": [], "errors": []},
        "audit": {"first_seen": job.get("first_seen", job.get("created_at", "")),
                  "last_seen": job.get("last_seen", job.get("created_at", "")),
                  "times_seen": int(job.get("times_seen", 1)), "packet_created_at": now_iso()},
    }
    write_json_atomic(path, packet)
    return path


def rebuild_job_packet(root: Path, job: dict, description: str) -> Path:
    """Refresh description-derived fields without discarding packet audit or contacts."""
    path = packet_path(root, job["job_id"])
    packet = read_json(path) if path.exists() else read_json(ensure_job_packet(root, job))
    sections = _sections(description)
    packet["role"] = {
        "description": description,
        "responsibilities": sections["responsibilities"],
        "required_qualifications": sections["required_qualifications"],
        "preferred_qualifications": sections["preferred_qualifications"],
    }
    packet.setdefault("audit", {})["description_enriched_at"] = now_iso()
    write_json_atomic(path, packet)
    return path


def load_job_packet(root: Path, job: dict) -> dict:
    path = ensure_job_packet(root, job)
    packet = read_json(path)
    from .job_snapshot import score_is_stale
    stale = score_is_stale(root, job)
    incoming_match = None if stale else job.get('pre_application_match')
    if (incoming_match or stale) and packet.get('pre_application_match') != incoming_match:
        packet['pre_application_match'] = incoming_match
        write_json_atomic(path, packet)
    terms = packet.get("work_terms", {})
    if pay.missing(terms.get("compensation")) and not pay.missing(job.get("compensation")):
        terms["compensation"] = job["compensation"]          # pay found after the packet was written
        write_json_atomic(path, packet)
    return packet


def sync_sighting_audit(root: Path, job: dict) -> None:
    packet = load_job_packet(root, job)
    packet["audit"].update({"last_seen": job.get("last_seen", packet["audit"].get("last_seen", "")),
                            "times_seen": int(job.get("times_seen", packet["audit"].get("times_seen", 1)))})
    write_json_atomic(packet_path(root, job["job_id"]), packet)


def contact_id(contact: dict) -> str:
    seed = "|".join(str(contact.get(key, "")).strip().lower()
                    for key in ("name", "phone", "email", "organization", "source_url"))
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def save_contacts(root: Path, job: dict, contacts: list[dict], research: dict) -> dict:
    packet = load_job_packet(root, job)
    unique: dict[str, dict] = {}
    for contact in contacts:
        if contact.get("employer_relationship_verified") is not True:
            continue
        contact["contact_id"] = contact_id(contact)
        unique[contact["contact_id"]] = contact
    packet["contacts"] = list(unique.values())
    packet["contact_status"] = "found" if unique else ("research_incomplete" if research.get("errors") else "not_found")
    packet["contact_research"] = research
    write_json_atomic(packet_path(root, job["job_id"]), packet)

    company_path = root / "11_contact_directory" / "companies" / f"{slug(job.get('company', 'Unknown'), 80)}.json"
    company = read_json(company_path) if company_path.exists() else {"company": job.get("company", ""), "contacts": []}
    directory_contacts = {
        item["contact_id"]: item for item in company.get("contacts", [])
        if item.get("employer_relationship_verified") is True
    }
    directory_contacts.update(unique)
    company["contacts"] = list(directory_contacts.values())
    company["updated_at"] = now_iso()
    write_json_atomic(company_path, company)
    return packet
