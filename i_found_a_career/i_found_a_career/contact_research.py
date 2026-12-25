from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote_plus, urlsplit

import requests
from bs4 import BeautifulSoup

from .fetcher import HEADERS
from .job_packet import load_job_packet, save_contacts
from .storage import now_iso


PHONE = re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?([2-9]\d{2})\)?[ .-](\d{3})[ .-](\d{4})(?:\s*(?:x|ext\.?)[ ]*(\d{1,6}))?(?!\d)", re.I)
EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
CONTACT_WORDS = ("recruit", "talent", "career", "hiring", "human resources", "account executive", "branch", "staffing")
COMPANY_SUFFIXES = {"and", "the", "inc", "llc", "ltd", "corp", "corporation", "company", "co", "group"}


def _company_tokens(company: str) -> set[str]:
    return {
        token for token in re.findall(r"[a-z0-9]+", company.lower())
        if len(token) >= 3 and token not in COMPANY_SUFFIXES
    }


def _employer_relationship_verified(text: str, company: str, email: str = "") -> bool:
    tokens = _company_tokens(company)
    compact_text = re.sub(r"[^a-z0-9]+", "", text.lower())
    if not tokens or not any(token in compact_text for token in tokens):
        return False
    if email:
        domain = email.rsplit("@", 1)[-1].lower()
        compact_domain = re.sub(r"[^a-z0-9]+", "", domain)
        if not any(token in compact_domain for token in tokens):
            return False
    return True




def _source_domain_matches_company(url: str, company: str) -> bool:
    """Require public-search contact pages to belong to the named employer.

    This deliberately favors false negatives over cross-company phone/email matches.
    For multi-token employers, one shared word is not enough (for example,
    Kahana & Feld must not match kahanabeach.com).
    """
    tokens = _company_tokens(company)
    host = re.sub(r"[^a-z0-9]+", "", urlsplit(url).netloc.lower().removeprefix("www."))
    if not tokens or not host:
        return False
    matches = [token for token in tokens if token in host]
    required = 2 if len(tokens) >= 2 else 1
    return len(matches) >= required

def _page_text(url: str) -> str:
    response = requests.get(url, headers=HEADERS, timeout=8)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    for element in soup(["script", "style", "noscript", "svg"]):
        element.decompose()
    return "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())[:100000]


def _search(query: str) -> list[str]:
    url = "https://www.bing.com/search?format=rss&q=" + quote_plus(query)
    response = requests.get(url, headers=HEADERS, timeout=8)
    response.raise_for_status()
    root = ET.fromstring(response.content)
    return [item.text.strip() for item in root.findall(".//item/link") if item.text][:5]


def _near_contact_word(text: str, start: int, end: int) -> bool:
    context = text[max(0, start - 240):min(len(text), end + 240)].lower()
    return any(word in context for word in CONTACT_WORDS)


def _contact_name(text: str, position: int) -> str:
    context = text[max(0, position - 220):position + 80]
    matches = list(re.finditer(
        r"(?:Account Executive|Recruiter|Job Poster|Contact)\s*:?\s*\n([A-Z][A-Za-z'\-]+(?:[ \t]+[A-Z][A-Za-z'\-]+){0,2})(?=\n)",
        context,
    ))
    return matches[-1].group(1).strip() if matches else ""


def _merge_contacts(contacts: list[dict]) -> list[dict]:
    merged: dict[tuple[str, str, str], dict] = {}
    for item in contacts:
        key = (item.get("source_url", ""), item.get("name", "").lower(), item.get("contact_type", ""))
        candidate = merged.setdefault(key, dict(item))
        for field in ("phone", "email", "profile_url", "professional_title"):
            if not candidate.get(field) and item.get(field):
                candidate[field] = item[field]
    return list(merged.values())


def _extract(text: str, url: str, company: str, source_kind: str) -> list[dict]:
    contacts = []
    if source_kind == "public_search" and not _source_domain_matches_company(url, company):
        return contacts
    lower = text.lower()
    is_staffing = any(name in lower for name in ("appleone", "robert half", "staffing", "employment services"))
    contact_type = "STAFFING_BRANCH" if is_staffing else ("TALENT_ACQUISITION" if any(x in lower for x in ("talent acquisition", "recruiting", "careers")) else "CORPORATE_MAIN")
    confidence = "posting_contact" if source_kind == "original_posting" else ("agency_office" if is_staffing else "company_recruiting")
    captured = now_iso()
    for match in PHONE.finditer(text):
        if not _near_contact_word(text, match.start(), match.end()):
            continue
        if not _employer_relationship_verified(text, company):
            continue
        phone = f"({match.group(1)}) {match.group(2)}-{match.group(3)}" + (f" ext. {match.group(4)}" if match.group(4) else "")
        contacts.append({"name": _contact_name(text, match.start()), "professional_title": "",
                         "phone": phone, "email": "", "profile_url": "",
                         "organization": company, "contact_type": contact_type,
                         "confidence": confidence, "relationship_to_job": source_kind,
                         "employer_relationship_verified": True,
                         "source_url": url, "captured_at": captured})
    for match in EMAIL.finditer(text):
        if not _near_contact_word(text, match.start(), match.end()):
            continue
        if not _employer_relationship_verified(text, company, match.group(0)):
            continue
        contacts.append({"name": _contact_name(text, match.start()), "professional_title": "",
                         "phone": "", "email": match.group(0), "profile_url": "",
                         "organization": company, "contact_type": contact_type,
                         "confidence": confidence, "relationship_to_job": source_kind,
                         "employer_relationship_verified": True,
                         "source_url": url, "captured_at": captured})
    return _merge_contacts(contacts)[:10]


def research_job_contacts(root, job: dict) -> dict:
    packet = load_job_packet(root, job)
    if packet.get("contact_status") in {"found", "not_found"} and packet.get("contact_research", {}).get("attempted_at"):
        if packet.get("contact_status") == "found":
            verified = [item for item in packet.get("contacts", []) if item.get("employer_relationship_verified") is True]
            if len(verified) != len(packet.get("contacts", [])):
                return save_contacts(root, job, verified, packet["contact_research"])
        return packet
    source_url = packet["application"].get("source_url", "")
    company = packet["identity"].get("company", "")
    title = packet["identity"].get("title", "")
    requisition = packet["identity"].get("requisition", "")
    urls: list[tuple[str, str]] = []
    if source_url.startswith(("http://", "https://")):
        urls.append((source_url, "original_posting"))
    research = {"attempted_at": now_iso(), "sources_checked": [], "errors": [],
                "policy": "public_professional_sources_only", "automatic_contact": False}
    queries = [f'"{company}" "{title}" recruiter contact', f'"{company}" careers recruiting contact']
    if requisition:
        queries.insert(0, f'"{company}" "{requisition}"')
    for query in queries[:3]:
        try:
            for url in _search(query):
                if url.startswith(("http://", "https://")) and url not in [item[0] for item in urls]:
                    urls.append((url, "public_search"))
        except Exception as exc:
            research["errors"].append(f"Search unavailable for {query}: {exc}")
    urls = urls[:8]
    pages: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(_page_text, url): (url, kind) for url, kind in urls}
        for future, (url, kind) in futures.items():
            try:
                pages[url] = future.result()
                research["sources_checked"].append(url)
            except Exception as exc:
                research["errors"].append(f"Page unavailable ({urlsplit(url).netloc}): {exc}")
    contacts = []
    for url, kind in urls:
        if url in pages:
            contacts.extend(_extract(pages[url], url, company, kind))
    return save_contacts(root, job, _merge_contacts(contacts), research)
