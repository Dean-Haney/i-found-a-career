from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path


HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; IFoundACareer/0.1; personal-use)"}

# Minimum readable posting text. Matches job_snapshot.MIN_FULL_DESCRIPTION_CHARACTERS so a
# capture that passes here is also complete enough for scoring.
MIN_POSTING_CHARACTERS = 500
ACCESS_CONTROL_STATUSES = {401, 403, 429}
RENDER_NAVIGATION_TIMEOUT_MS = 20000
RENDER_NETWORK_IDLE_TIMEOUT_MS = 8000
RENDER_STABILIZE_SECONDS = 6.0
_RENDER_LOCK = threading.Lock()  # at most one Chromium at a time

_ACCESS_CHECK = re.compile(
    r"verify (?:that )?you are (?:a )?human|are you a robot|captcha|just a moment\.\.\."
    r"|checking your browser|access denied|attention required|unusual traffic"
    r"|(?:sign|log) in to (?:view|see|continue|apply)",
    re.IGNORECASE,
)
_JAVASCRIPT_REQUIRED = re.compile(
    r"enable javascript|javascript (?:is )?(?:required|disabled)|requires javascript|turn on javascript",
    re.IGNORECASE,
)


class PostingFetchBlocked(ValueError):
    """The posting site refused, or did not expose readable text to, an automated request."""


def _blocked(url: str, reason: str, access_control: bool = True) -> PostingFetchBlocked:
    from urllib.parse import urlsplit
    host = urlsplit(url or "").netloc.lower()
    host = (host[4:] if host.startswith("www.") else host) or "The posting site"
    what = "blocked automated reading of this posting" if access_control else "- the job description could not be captured"
    return PostingFetchBlocked(f"{host} {what} ({reason}). Paste the job description instead; the link is kept.")


@dataclass
class PostingPage:
    html: str
    text: str
    method: str  # "http" or "browser_rendered"


def page_text(html: str) -> str:
    """Visible page text, one stripped line per text block."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    for element in soup(["script", "style", "noscript", "svg"]):
        element.decompose()
    return "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())


def job_posting_jsonld(html: str) -> dict | None:
    """First schema.org JobPosting object embedded as JSON-LD, or None."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")

    def walk(value):
        if isinstance(value, dict):
            yield value
            for child in value.values():
                yield from walk(child)
        elif isinstance(value, list):
            for child in value:
                yield from walk(child)

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or script.get_text() or "{}")
        except Exception:
            continue
        posting = next((obj for obj in walk(payload) if obj.get("@type") == "JobPosting"), None)
        if posting:
            return posting
    return None


def _jsonld_description(posting: dict | None) -> str:
    if not posting:
        return ""
    from bs4 import BeautifulSoup
    return BeautifulSoup(str(posting.get("description", "")), "html.parser").get_text("\n", strip=True)


def _assess(html: str) -> str:
    """'complete', 'closed', 'access_check', or 'incomplete' for a fetched or rendered page."""
    text = page_text(html)
    if len(_jsonld_description(job_posting_jsonld(html))) >= MIN_POSTING_CHARACTERS:
        return "complete"
    if len(text) >= MIN_POSTING_CHARACTERS and not _JAVASCRIPT_REQUIRED.search(text):
        return "complete"
    if closed_posting_indicator(text):
        return "closed"
    if _ACCESS_CHECK.search(text):
        return "access_check"
    return "incomplete"


def _load_playwright():
    from playwright.sync_api import Error, TimeoutError, sync_playwright
    return sync_playwright, TimeoutError, Error


def render_posting_html(source_url: str) -> str:
    """Render a JavaScript posting in headless Chromium and return the rendered HTML.

    Legitimate rendering only: default browser identity, no fingerprint changes, no challenge
    solving, no login. Every step is time-bounded and the browser always closes.
    """
    try:
        sync_playwright, PlaywrightTimeout, PlaywrightError = _load_playwright()
    except ImportError:
        raise _blocked(source_url, "browser rendering is not installed", access_control=False)
    with _RENDER_LOCK, sync_playwright() as playwright:
        browser = None
        try:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            response = page.goto(source_url, wait_until="domcontentloaded", timeout=RENDER_NAVIGATION_TIMEOUT_MS)
            status = response.status if response is not None else 0
            if status in ACCESS_CONTROL_STATUSES:
                raise _blocked(source_url, f"HTTP {status}")
            try:
                page.wait_for_load_state("networkidle", timeout=RENDER_NETWORK_IDLE_TIMEOUT_MS)
            except PlaywrightTimeout:
                pass  # busy pages never go idle; the stabilization check below still bounds the wait
            deadline = time.monotonic() + RENDER_STABILIZE_SECONDS
            previous, stable = -1, 0
            while time.monotonic() < deadline and stable < 2:
                length = len(page.inner_text("body"))
                stable = stable + 1 if length == previous else 0
                previous = length
                time.sleep(0.5)
            return page.content()
        except PostingFetchBlocked:
            raise
        except PlaywrightTimeout:
            raise _blocked(source_url, "the page did not finish loading in time", access_control=False)
        except PlaywrightError:
            raise _blocked(source_url, "the browser could not load the page", access_control=False)
        finally:
            if browser is not None:
                browser.close()


def fetch_posting(source_url: str, headers: dict | None = None) -> PostingPage:
    """Stage 1 plain HTTP; Stage 2 headless render only for JavaScript shells or incomplete pages.

    Explicit access control (401/403/429, human checks, sign-in walls) goes straight to the
    manual-paste fallback. Closed postings are returned so the closed-posting gate can flag them.
    """
    html = fetch_posting_html(source_url, headers)
    state = _assess(html)
    if state in {"complete", "closed"}:
        return PostingPage(html, page_text(html), "http")
    if state == "access_check":
        raise _blocked(source_url, "the site requires a human check or sign-in")
    rendered = render_posting_html(source_url)
    state = _assess(rendered)
    if state in {"complete", "closed"}:
        return PostingPage(rendered, page_text(rendered), "browser_rendered")
    if state == "access_check":
        raise _blocked(source_url, "the site requires a human check or sign-in")
    raise _blocked(source_url, "no job description was found, even after rendering the page", access_control=False)


def posting_description(page: PostingPage) -> tuple[str, str]:
    """(description, capture_method). Structured JobPosting text wins when complete."""
    structured = _jsonld_description(job_posting_jsonld(page.html))
    if len(structured) >= MIN_POSTING_CHARACTERS:
        return structured[:50000], "json_ld" if page.method == "http" else "browser_rendered"
    return page.text[:50000], page.method


# where sites send a removed posting: PageUp "?jobnotfound=true", Robert Half "?ref=invalid_job..."
_NOT_FOUND_ADDRESS = re.compile(r"jobnotfound|invalid_jo|job[-_]not[-_]found", re.I)


def fetch_posting_html(source_url: str, headers: dict | None = None) -> str:
    """GET a posting page. Refusals, rate limits, and connection failures raise PostingFetchBlocked."""
    import requests
    try:
        response = requests.get(source_url, headers=headers or HEADERS, timeout=20)
        response.raise_for_status()
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "error"
        reason = getattr(exc.response, "reason", "") or ""
        raise _blocked(source_url, f"HTTP {status} {reason}".strip(),
                       access_control=status in ACCESS_CONTROL_STATUSES) from exc
    except requests.RequestException as exc:
        raise _blocked(source_url, "could not connect") from exc
    if _NOT_FOUND_ADDRESS.search(str(getattr(response, "url", ""))):
        raise _blocked(source_url, "the posting is no longer on the board", access_control=False)
    return response.text


def read_description(description_file: str | None, source_url: str | None,
                     provenance: dict | None = None) -> str:
    """Posting description from a file or URL. ``provenance['capture_method']`` records how."""
    if description_file:
        return Path(description_file).read_text(encoding="utf-8").strip()
    if not source_url:
        raise ValueError("Provide --description-file or --url.")
    description, method = posting_description(fetch_posting(source_url))
    if provenance is not None:
        provenance["capture_method"] = method
    return description


_CLOSED_POSTING = re.compile(
    r"\b(?:post is closed|(?:this |the )?job (?:is|has been) closed|no longer accepting applications"
    r"|(?:this |the )?position has been filled|position filled"
    r"|(?:this |the )?(?:job|position|posting|job posting) is no longer available"
    r"|(?:job|posting) (?:is )?unavailable)\b",
    re.IGNORECASE,
)


def closed_posting_indicator(text: str) -> str:
    """Return the line stating the posting is closed, or '' when no known indicator is present.

    Only explicit closure statements count. Absence of an indicator never proves the
    posting is open, and an unreadable page is never treated as closed.
    """
    for line in (text or "").splitlines():
        if _CLOSED_POSTING.search(line):
            return line.strip()[:200]
    return ""


def deadline_passed(valid_through, today: str) -> str:
    """Return a closure reason when JSON-LD validThrough is a date before today, else ''."""
    value = str(valid_through or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return ""
    return f"Application deadline passed (validThrough {value})" if value < today else ""


_PAY_UNITS = {
    "HOUR": "hour", "HR": "hour", "HOURLY": "hour",
    "YEAR": "year", "YR": "year", "ANNUM": "year", "ANNUALLY": "year", "ANNUAL": "year",
    "MONTH": "month", "MO": "month", "WEEK": "week", "WK": "week", "DAY": "day",
}
_AMOUNT = r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s?([kK])?"
_PAY_TEXT = re.compile(
    r"(up\s+to\s+)?" + _AMOUNT + r"(?:\s*(?:-|–|—|to)\s*" + _AMOUNT.replace(r"\$\s?", r"\$?\s?", 1) + r")?"
    r"(?:\s*(?:/|per|an|a)\s*(hour|hourly|hr|year|yr|annum|annually|month|mo|week|wk|day)\b)?",
    re.IGNORECASE,
)


def _money(whole: str, cents: str | None, k: str | None) -> str:
    value = float(whole.replace(",", "") + (f".{cents}" if cents else ""))
    if k:
        value *= 1000
    return f"${value:,.2f}".replace(".00", "") if value != int(value) else f"${int(value):,}"


def extract_compensation(text: str = "", base_salary=None) -> str:
    """Return compensation as '$65-$75/hour' style text, or '' when none is stated.

    Structured JobPosting.baseSalary wins; otherwise the first explicit dollar pay
    stated in the text. A bare figure without a pay unit is only accepted when it
    is a salary-sized range, to avoid picking up unrelated dollar amounts.
    """
    if isinstance(base_salary, dict):
        currency = str(base_salary.get("currency") or "USD").upper()
        value = base_salary.get("value", base_salary)
        unit_text = ""
        low = high = None
        if isinstance(value, dict):
            unit_text = str(value.get("unitText") or "")
            low, high = value.get("minValue"), value.get("maxValue")
            if low is None and high is None:
                low = value.get("value")
        elif isinstance(value, (int, float, str)):
            low = value
        unit_text = unit_text or str(base_salary.get("unitText") or "")
        try:
            nums = [float(str(v).replace(",", "")) for v in (low, high) if v not in (None, "")]
        except ValueError:
            nums = []
        if nums and currency == "USD":
            fmt = [f"${n:,.2f}".replace(".00", "") if n != int(n) else f"${int(n):,}" for n in nums]
            amount = "-".join(dict.fromkeys(fmt))
            unit = _PAY_UNITS.get(unit_text.strip().upper(), "")
            return f"{amount}/{unit}" if unit else amount
    for match in _PAY_TEXT.finditer(text or ""):
        up_to = "Up to " if match.group(1) else ""
        low = _money(match.group(2), match.group(3), match.group(4))
        high = _money(match.group(5), match.group(6), match.group(7)) if match.group(5) else ""
        unit = _PAY_UNITS.get((match.group(8) or "").upper(), "")
        if not unit:
            if not high or float(high[1:].replace(",", "")) < 10000:
                continue
            unit = "year"
        return f"{low}-{high}/{unit}" if high else f"{up_to}{low}/{unit}"
    return ""
