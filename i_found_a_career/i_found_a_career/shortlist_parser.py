from __future__ import annotations

import re

FIELD_NAMES = {
    "company": "company", "employer": "company", "title": "title",
    "job title": "title", "role": "title", "location": "location",
    "work location": "location", "compensation": "compensation",
    "pay": "compensation", "salary": "compensation", "rate": "compensation",
    "requisition": "requisition", "requisition number": "requisition",
    "job number": "requisition", "job id": "requisition",
    "url": "source_url", "link": "source_url", "job posting": "source_url",
    "source": "source_url", "description": "description",
    "job description": "description",
}

def _clean(value: str) -> str:
    return re.sub(r"^\s*[-*#>]+\s*", "", value.strip()).replace("**", "").strip()

def parse_shortlist(text: str) -> list[dict[str, str]]:
    text = text.replace("\r\n", "\n").strip()
    if not text:
        return []
    pattern = r"(?im)^(?=\s*(?:#{1,4}\s*)?(?:\d+[.)]\s+)?(?:\*\*)?(?:company|employer)\s*[:\-])"
    starts = list(re.finditer(pattern, text))
    jobs: list[dict[str, str]] = []
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        block = text[match.start():end].strip("\n -")
        job = {key: "" for key in set(FIELD_NAMES.values())}
        description_lines: list[str] = []
        active_description = False
        for raw_line in block.splitlines():
            line = _clean(raw_line)
            field_match = re.match(r"(?i)^([^:]{2,30})\s*:\s*(.*)$", line)
            if field_match and FIELD_NAMES.get(field_match.group(1).strip().lower()):
                target = FIELD_NAMES[field_match.group(1).strip().lower()]
                value = field_match.group(2).strip()
                job[target] = value
                active_description = target == "description"
                if active_description and value:
                    description_lines.append(value)
                continue
            url_match = re.search(r"https?://\S+", line)
            if url_match and not job["source_url"]:
                job["source_url"] = url_match.group(0).rstrip(").,]")
            if active_description or line:
                description_lines.append(line)
        job["description"] = "\n".join(x for x in description_lines if x).strip()
        if job["company"] and job["title"]:
            jobs.append(job)
    return jobs
