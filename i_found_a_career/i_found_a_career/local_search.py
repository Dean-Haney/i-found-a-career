"""Local, model-free job search started by the dashboard's Sync & Refresh button (Phase 1).

What it does: reads the public job interfaces that work from this machine without a login, keeps the postings that fit this user's
own preferences (job titles, places, remote or not; see search_settings.py), drops the ones already in the queue, and
hands the rest to the SAME inbox importer the morning search uses. New jobs arrive unscored ("scoring required"); nothing here scores,
prepares, or changes an existing job. No paid service and no model call is used.

What it is NOT: complete coverage. Every required source stays in the ledger with one honest status, and the ledger says
"incomplete" while any listing source is blocked, not wired, failed or skipped. The scheduled ChatGPT search is a separate thing.
"""
from __future__ import annotations

from functools import lru_cache

import hashlib
import html as html_lib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlsplit

from . import geo
from .search_settings import US_STATES, SearchSettings, names_state, settings_for
from .storage import QUEUE_STATES, now_iso, read_json, write_json_atomic

PRODUCER = "local_board_search"
STATUS_PATH = Path("07_agent_logs") / "local_search_status.json"
LOCK_PATH = Path("runtime") / "local_search.lock"

# Statuses. They are different on purpose: a source that failed is not a source that was searched and had nothing.
SEARCHED, ZERO, PARTIAL = "searched", "zero_results", "partial"
RUNNING, WAITING = "running", "waiting"
FAILED, BLOCKED, SKIPPED = "failed", "blocked", "skipped"
NEEDS_CREDENTIAL, NOT_WIRED, RESEARCH, NOT_RUN = "needs_credential", "not_wired", "research", "not_run"
LABELS = {SEARCHED: "Searched", ZERO: "Searched, zero results", PARTIAL: "Searched with failures", FAILED: "Failed", BLOCKED: "Blocked",
          SKIPPED: "Skipped", NEEDS_CREDENTIAL: "Needs credential", NOT_WIRED: "Not wired", RESEARCH: "Research resource, not a job source",
          NOT_RUN: "Not run yet", RUNNING: "Searching", WAITING: "Waiting"}
COVERED = {SEARCHED, ZERO}          # only these count as "this source was really searched"

BROWSER_MIN_FREE_GB = 2.7           # 2.0 GB floor + about 0.7 GB measured for the headless browser
HARD_STOP_FREE_GB = 1.0
RUN_BUDGET_SECONDS = 25 * 60
DETAIL_CAP_PER_SOURCE = 40
DETAIL_CAP_PER_WORKDAY_BOARD = 8
MIN_DESCRIPTION_CHARS = 500         # the profile: at least 500 characters of real posting text before scoring or preparing

GOVJOBS_PAGES = 3
BROAD_FLAG = "Title is not one of your named job titles but contains '{word}'; check the fit."
# Countries and regions outside the U.S. "Georgia" is left out because it is also a state.
FOREIGN = tuple(c.strip() for c in """canada, india, united kingdom, uk, england, scotland, wales, ireland, spain, españa, france, germany, italy, portugal, netherlands,
belgium, luxembourg, switzerland, austria, denmark, sweden, norway, finland, iceland, poland, czechia, czech republic, slovakia, hungary,
romania, bulgaria, greece, croatia, serbia, slovenia, bosnia, albania, ukraine, russia, estonia, latvia, lithuania, cyprus, malta, turkey,
israel, egypt, morocco, tunisia, algeria, nigeria, kenya, ghana, south africa, uae, united arab emirates, dubai, saudi arabia, qatar, kuwait,
bahrain, jordan, pakistan, bangladesh, sri lanka, nepal, china, hong kong, taiwan, japan, south korea, korea, vietnam, thailand, malaysia,
singapore, indonesia, philippines, australia, new zealand, mexico, guatemala, honduras, el salvador, nicaragua, costa rica, panama,
dominican republic, jamaica, brazil, argentina, chile, colombia, peru, ecuador, uruguay, paraguay, bolivia, venezuela, europe, european union,
emea, apac, latam, asia, africa, chennai, hyderabad, bengaluru, bangalore, vilnius, mississauga, dusseldorf, latin america""".replace("\n", " ").split(",") if c.strip())


# ------------------------------------------------------------------------------------------------------------------------ errors / http
class SourceError(Exception):
    """kind: blocked (refused, 401/403), rate_limited (429 after retries), failed (anything else)."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message


USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"


class Http:
    """Polite GET/POST with a minimum gap per host, one 429 back-off, and certificate verification left ON."""

    def __init__(self, *, sleep=time.sleep, clock=time.monotonic, min_gap: float = 1.5, host_gaps: dict | None = None, session=None):
        self.sleep, self.clock, self.min_gap, self.host_gaps = sleep, clock, min_gap, host_gaps or {"myworkdayjobs.com": 2.0}
        self._last: dict[str, float] = {}
        self._session = session

    def _gap(self, host: str) -> float:
        for suffix, gap in self.host_gaps.items():
            if host.endswith(suffix):
                return gap
        return self.min_gap

    def request(self, method: str, url: str, *, json_body=None, headers: dict | None = None, timeout: int = 25) -> str:
        import requests
        session = self._session or requests
        host = urlsplit(url).netloc.lower()
        head = {"User-Agent": USER_AGENT, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8", **(headers or {})}
        for attempt in range(3):
            wait = self._gap(host) - (self.clock() - self._last.get(host, -1e9))
            if wait > 0:
                self.sleep(wait)
            self._last[host] = self.clock()
            try:
                response = session.request(method, url, json=json_body, headers=head, timeout=timeout)
            except requests.exceptions.SSLError:
                raise SourceError("failed", "TLS certificate verification failed (verification stays on)") from None
            except requests.exceptions.RequestException as exc:
                raise SourceError("failed", f"{type(exc).__name__}") from None
            code = response.status_code
            if code == 429:
                if attempt < 2:
                    self.sleep(5 * (attempt + 1))
                    continue
                raise SourceError("rate_limited", "HTTP 429 (rate limit) after two back-offs")
            if code in (401, 403):
                raise SourceError("blocked", f"HTTP {code}")
            if code >= 400:
                raise SourceError("failed", f"HTTP {code}")
            return response.text
        raise SourceError("rate_limited", "HTTP 429")

    def get(self, url: str, **kw) -> str:
        return self.request("GET", url, **kw)

    def get_json(self, url: str, **kw):
        try:
            return json.loads(self.get(url, **kw))
        except json.JSONDecodeError:
            raise SourceError("failed", "the answer was not JSON") from None

    def post_json(self, url: str, body: dict, **kw):
        try:
            return json.loads(self.request("POST", url, json_body=body, **kw))
        except json.JSONDecodeError:
            raise SourceError("failed", "the answer was not JSON") from None


# ------------------------------------------------------------------------------------------------------------------------ text helpers
def html_to_text(raw: str) -> str:
    from .fetcher import page_text
    return page_text(html_lib.unescape(raw or "") if "&lt;" in (raw or "") else (raw or ""))


def loose_key(url: str) -> str:
    """One stable identity per posting, so the same job is recognised across URL spellings (locale segments, tracking parameters)."""
    from .inbox import canonical_url
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    host, path, query = parts.netloc.lower(), parts.path, parse_qs(parts.query)
    if "myworkdayjobs.com" in host:
        last = path.rstrip("/").split("/")[-1].lower()
        req = re.search(r"_([a-z]*-?\d+)(?:-\d+)?$", last)
        return f"wd:{host.split('.')[0]}:{req.group(1) if req else last}"
    if "greenhouse.io" in host or "gh_jid" in query:
        found = re.search(r"/jobs/(\d+)", path) or None
        gid = found.group(1) if found else (query.get("gh_jid") or [""])[0]
        if gid:
            return f"gh:{gid}"
    if host == "jobs.lever.co":
        found = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})", path)
        if found:
            return f"lv:{found.group(1)}"
    if host == "jobs.ashbyhq.com":
        found = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})", path)
        if found:
            return f"ab:{found.group(1)}"
    if host.endswith("governmentjobs.com"):
        found = re.search(r"/jobs/(\d+)", path)
        if found:
            return f"gj:{found.group(1)}"
    if host.endswith("calcareers.ca.gov"):
        jc = (query.get("JobControlId") or query.get("jobcontrolid") or [""])[0]
        if jc:
            return f"cc:{jc}"
    if host.endswith("usajobs.gov"):
        found = re.search(r"/job/(\d+)", path)
        if found:
            return f"uj:{found.group(1)}"
    if host.endswith("roberthalf.com"):
        return f"rh:{path.rstrip('/').split('/')[-1].lower()}"
    return canonical_url(url)


def known_keys(root: Path) -> set[str]:
    keys: set[str] = set()
    for state in QUEUE_STATES:
        for path in (root / "03_job_queue" / state).glob("*.json"):
            try:
                keys.add(loose_key(read_json(path).get("source_url", "")))
            except Exception:
                continue
    return keys


def _word(term: str, text: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None


def title_fit(title: str, settings: SearchSettings) -> str | None:
    """'named' when the title contains one of the user's job titles, 'broad' when it only contains one of their broad words,
    None otherwise (or when it hits an explicit do-not-select term)."""
    t = (title or "").lower()
    if any(_word(term, t) for term in settings.exclude_terms):
        return None
    if any(_word(term, t) for term in (*settings.role_terms, *settings.goal_terms)):
        return "named"
    if any(_word(word, t) for word in settings.short_role_words):
        return "named"
    if any(_word(word, t) for word in settings.broad_words):
        return "broad"
    return None


def _in_area_term(term: str, t: str) -> bool:
    """A county, area or whole state. One stated with its state does not match the same name in another state."""
    name, _, state = term.partition(", ")
    if not state and name in US_STATES:
        return names_state(t, name)
    if name not in t:
        return False
    return not state or names_state(t, state) or not any(names_state(t, other) for other in US_STATES)


def _in_place(entry: str, t: str, settings: SearchSettings) -> bool:
    """A town, matched only next to its own state (the home state when the preference named none)."""
    place, _, state = entry.partition(", ")
    listed = settings.home_state_codes if not state or state == settings.home_state else (US_STATES[state], state)
    codes = "|".join(map(re.escape, listed))
    if codes and (re.search(rf"(?<![a-z]){re.escape(place)}\W+({codes})(?![a-z])", t)
                  or re.search(rf"(?<![a-z])({codes})\W+{re.escape(place)}(?![a-z])", t)):     # "United States of America, California, Brea"
        return True
    return t == place and place not in settings.ambiguous_places


# "United States (except Hawaii)": the states after these words are ruled out, not offered
EXCEPTIONS = re.compile(r"\b(?:except(?:ing)?|excluding)\b[^);|/]*")


def _us_remote_tied_elsewhere(text: str, t: str, settings: SearchSettings) -> tuple[str, str] | None:
    """A posting that says United States AND names other states, but not the user's, does not show the user may take it. Two-letter codes
    count only when written in capitals, so words such as 'in' or 'or' are not read as states."""
    home = settings.home_state
    ruled_out = " ".join(EXCEPTIONS.findall(t))
    if home and ruled_out and names_state(ruled_out, home):
        return "out", f"remote, but {home.title()} is excluded"
    offered = EXCEPTIONS.sub(" ", t)
    if home and (names_state(offered, home) or any(re.search(rf"(?<![a-z]){re.escape(c)}(?![a-z])", offered) for c in settings.home_state_codes[:1])):
        return None
    capitals = re.sub(EXCEPTIONS.pattern, " ", text or "", flags=re.I)
    named = [s for s, code in US_STATES.items() if s != home and (re.search(rf"(?<![a-z]){s}(?![a-z])", offered)
             or re.search(rf"[,(\-]\s*{code.upper()}(?![A-Za-z])", capitals))]
    if not named:
        return None
    known = f"{home.title()} eligibility is not stated" if home else "your state of residence is not in your profile"
    return "uncertain", f"remote, tied to {', '.join(named[:3])}; {known}"


BARE_REMOTE = "remote, but the posting does not say"
BARE_REMOTE_OK = "remote (no restriction stated)"


def _within_radius(text: str, t: str, settings: SearchSettings) -> tuple[str, str]:
    """Onsite or hybrid against the saved ZIP: confirmed only for a named city inside the straight-line distance."""
    if not settings.allow_local:
        return "out", "onsite/hybrid; you selected remote work only"
    points = geo.locate(t, US_STATES)
    if points and settings.relocate and min(geo.miles(settings.origin, p) for p in points) > settings.radius_miles:
        return "uncertain", "outside your search area; you said you would relocate"
    if points:
        nearest = min(geo.miles(settings.origin, p) for p in points)
        if nearest <= settings.radius_miles:
            return "ok", f"{nearest:.0f} miles straight-line from {settings.zip_code}"
        return "out", f"{nearest:.0f} miles straight-line from {settings.zip_code}"
    if names_foreign(t, settings.other_countries):
        return "out", "another country"
    return "uncertain", f"distance unknown ({(text or '').strip()[:60] or 'blank'})"


@lru_cache(maxsize=None)
def _foreign_pattern(permitted: tuple) -> re.Pattern:
    words = "|".join(re.escape(w) for w in FOREIGN if w not in permitted)
    return re.compile(rf"(?<![a-z])(?:{words})(?![a-z])" if words else r"(?!)")


def names_foreign(text: str, permitted: tuple = ()) -> bool:
    t = (text or "").lower().replace("new mexico", "")
    return bool(_foreign_pattern(tuple(permitted)).search(t))


def classify_location(text: str, *, settings: SearchSettings, workplace: str = "", remote: bool | None = None) -> tuple[str, str]:
    """('ok' | 'uncertain' | 'out', reason), against the user's own places: onsite/hybrid only inside their area; remote anywhere in the
    U.S. if their state may work it. Anything that cannot be decided is 'uncertain' and flagged, never silently dropped or accepted."""
    t = re.sub(r"\s+", " ", (text or "").lower()).strip()
    wp = (workplace or "").lower()
    is_remote = bool(remote) or "remote" in t or wp == "remote" or bool(settings.zip_code and re.search(r"work (at|from) home", t))
    if settings.zip_code and not is_remote:      # within the distance OR in a city or county also named
        if settings.allow_local and (any(_in_area_term(a, t) for a in settings.area_terms) or any(_in_place(p, t, settings) for p in settings.places)):
            return "ok", "in a city or county you included"
        return _within_radius(text, t, settings)
    anywhere = settings.allow_local and not settings.area_terms and not settings.places and not settings.home_state      # nothing to compare with
    in_area = settings.allow_local and (anywhere and not is_remote and bool(t) or any(_in_area_term(a, t) for a in settings.area_terms)
                                        or any(_in_place(p, t, settings) for p in settings.places))
    if in_area:
        return "ok", f"{settings.area_label} location"
    home = settings.home_state.title()
    if is_remote:
        if not settings.allow_remote:
            return "out", "remote role; you did not select remote work"
        american = (settings.home_state and settings.home_state in t) or "united states" in t or "u.s" in t or re.search(
            rf"(?<![a-z])({'|'.join(map(re.escape, (*settings.home_state_codes[:1], 'us', 'usa')))})(?![a-z])", t)
        if not american and names_foreign(t, settings.other_countries):
            return "out", "remote role in another country"
        if american:
            tied = _us_remote_tied_elsewhere(text, t, settings)
            if tied:
                return tied
            return "ok", f"remote, available to a {home} worker" if home else "remote, U.S."
        named = [s for s in US_STATES if s != settings.home_state and re.search(rf"(?<![a-z]){s}(?![a-z])", t)]
        short = [c for c in (*US_STATES.values(), "dc") if c not in settings.home_state_codes and re.search(rf"[,(\-]\s*{c}(?![a-z])", t)]
        if named or short:
            tied = f"remote, tied to {', '.join((named or short)[:3])}; "
            return "uncertain", tied + (f"{home} eligibility is not stated" if home else "your state of residence is not in your profile")
        if settings.zip_code:
            return "uncertain", f"{BARE_REMOTE} that a {home} worker is eligible"
        return "ok", BARE_REMOTE_OK
    if not t or re.search(r"\b\d+\s+locations?\b|multiple|various|negotiable|nationwide|anywhere", t):
        return "uncertain", f"location not stated clearly ({(text or '').strip()[:60] or 'blank'})"
    if not settings.places and not settings.area_terms and settings.allow_local:
        return "uncertain", "no search area is confirmed (see Settings)"
    if not settings.allow_local:
        return "out", f"onsite/hybrid; you selected remote work only ({(text or '').strip()[:60]})"
    return "out", f"onsite/hybrid outside {settings.area_label} ({(text or '').strip()[:60]})"


def classify_locations(text: str, *, settings: SearchSettings, workplace: str = "", remote: bool | None = None) -> tuple[str, str]:
    """A posting can list several places ("Houston, TX / Brea, CA"). It is kept when ANY listed place is in the user's area or is an eligible
    remote option, flagged when none qualifies but one is unclear, and out only when every listed place is clearly outside the rule."""
    parts = [p.strip() for p in re.split(r"\s+/\s+|;|\|", text or "") if p.strip()] or [text or ""]
    verdicts = [classify_location(p, settings=settings, workplace=workplace, remote=remote) for p in parts]
    if any(names_foreign(p, settings.other_countries) for p in parts):     # "Madrid, Spain / ESP Work at Home": a bare remote entry belongs to that country
        verdicts = [v for v in verdicts if v[1] != BARE_REMOTE_OK and not v[1].startswith(BARE_REMOTE)] or [("out", "remote role in another country")]
    for want in ("ok", "uncertain"):
        for verdict, reason in verdicts:
            if verdict == want:
                return verdict, reason + (f" (one of {len(parts)} listed places)" if len(parts) > 1 else "")
    return verdicts[0][0], verdicts[0][1] if len(parts) == 1 else f"all {len(parts)} listed places are outside {settings.area_label} ({(text or '').strip()[:60]})"


REMOTE_EVIDENCE = re.compile(r"fully remote|100% remote|\bremote[- ](?:position|role|opportunity|work arrangement|eligible)|\bthis is a (?:full[- ]time |part[- ]time )?remote", re.I)


def remote_evidence(description: str) -> bool:
    """True when the description itself says the role is remote. Used only to keep, and flag, a posting whose listed places are all outside
    the user's area (an aggregator often lists the employer's state for a remote role); never to accept one."""
    return bool(REMOTE_EVIDENCE.search(description or ""))


RESIDENCY = re.compile(r"must (?:currently )?(?:be )?(?:reside|residing|live|living|located|based)\b|(?:only )?(?:open|available) (?:only )?to (?:residents|candidates)\b"
                       r"|(?:residents|candidates) (?:of|in) [^.]{0,60}\bonly\b|\b(?:in|within|from) the following states|position is remote for candidates", re.I)
ATTENDANCE = re.compile(r"\b(?:[1-5]|one|two|three|four|five)(?:\s*(?:-|to)\s*[1-5])? days? (?:a|per|each) week (?:in|at|on)[- ](?:the |our )?(?:office|site)"
                        r"|\bdays? (?:a|per|each) week in[- ](?:the |our )?office", re.I)


PACIFIC_STATES = ("california", "washington", "oregon", "nevada")


def remote_limits(description: str, settings: SearchSettings) -> tuple[str, str] | None:
    """What the DESCRIPTION says that a 'remote' location line does not: a residency limit or required regular attendance.
    Occasional travel is not a limit. None when nothing restricts the user."""
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", description or ""):
        if ATTENDANCE.search(sentence):
            return "uncertain", "the posting requires regular office attendance"
        if not RESIDENCY.search(sentence):
            continue
        t = sentence.lower()
        codes = settings.home_state_codes[:1]
        if (settings.home_state and names_state(t, settings.home_state)) or any(re.search(rf"\b{c.upper()}\b", sentence) for c in codes) \
                or re.search(r"united states|\bu\.s\b|\bUS\b|\busa\b|north america|anywhere", sentence, re.I):
            continue
        if settings.home_state in PACIFIC_STATES and re.search(r"\bP[SD]?T\b|\b[Pp]acific\b", sentence):
            continue
        if names_foreign(t, settings.other_countries):
            return "out", "the posting limits this remote role to another country"
        return "uncertain", f"the posting limits where you may live: {sentence.strip()[:120]}"
    return None


def job_verdict(job: dict, settings: SearchSettings) -> tuple[str, str]:
    """The ONE geography decision for a stored job: the shortlist, the counts and the scoring order all use it."""
    description = job.get("description", "")
    verdict, reason = classify_locations(job.get("location", ""), settings=settings)
    if verdict == "out" and settings.allow_remote and reason.endswith(f"from {settings.zip_code}") and remote_evidence(description):
        return "uncertain", "the description says remote, but the listed place is outside your area"
    if verdict == "ok" and reason.startswith("remote"):
        return remote_limits(description, settings) or (verdict, reason)
    return verdict, reason


LEVER_PERIODS = {"per-year-salary": "per year", "per-hour-wage": "per hour", "per-month-salary": "per month",
                 "per-week-salary": "per week", "per-day-wage": "per day", "one-time": "one time"}


def lever_pay(pay: dict | None) -> str:
    """'$52,200 - $65,300 per year' from Lever's salaryRange; '' when the posting states none."""
    low, high = (pay or {}).get("min"), (pay or {}).get("max")
    if not low and not high:
        return ""
    money = "$" if (pay.get("currency") or "USD") == "USD" else f"{pay['currency']} "
    figures = " - ".join(f"{money}{value:,.2f}".removesuffix(".00") for value in dict.fromkeys(v for v in (low, high) if v))
    period = LEVER_PERIODS.get(pay.get("interval") or "", str(pay.get("interval") or "").replace("-", " "))
    return f"{figures} {period}".strip()


def greenhouse_pay(ranges: list | None) -> str:
    """One USD range from Greenhouse's pay_input_ranges; '' when there is none or several differ."""
    found = {(r.get("min_cents"), r.get("max_cents"), r.get("currency_type")) for r in ranges or []}
    if len(found) != 1:
        return ""
    low, high, currency = next(iter(found))
    if currency != "USD" or not low or not high:
        return ""
    return " - ".join(dict.fromkeys(f"${v / 100:,.2f}".removesuffix(".00") for v in (low, high)))


# ------------------------------------------------------------------------------------------------------------------------ rejection memory
REJECT_CONFIRMED_DAYS = 14         # a posting whose own page proved it outside the rules
REJECT_SOFT_DAYS = 3               # a page too thin to judge (often a half-rendered page)
BACKOFF_MINUTES = {"rate_limited": (30, 720), "failed": (60, 1440), "blocked": (360, 1440)}   # first wait, ceiling
DETAIL_ATTEMPT_FACTOR = 3          # hard ceiling on detail fetches per board = cap x 3, so confirmed exclusions cannot starve unseen postings


def posting_fingerprint(posting) -> str:
    """Identity of what the listing said. A changed title or place makes a remembered rejection void."""
    raw = "|".join([(posting.title or "").strip().lower(), re.sub(r"\s+", " ", (posting.location or "").lower()).strip(), posting.requisition or ""])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


class Rejections:
    """Postings whose detail page was read (or failed) and did not become candidates, so later runs do not spend the detail-page cap on
    them again. Confirmed exclusions are remembered 14 days, thin pages 3 days, failures back off 30 min to 24 h. Never touches jobs."""

    def __init__(self, path: Path, now=None):
        self.path, self._now, self.dirty = Path(path), now or (lambda: datetime.now(timezone.utc)), False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.items = data.get("items", {}) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.items = {}
        cutoff = (self._now() - timedelta(days=30)).isoformat()
        stale = [k for k, v in self.items.items() if str(v.get("retry_after", "")) < cutoff]
        for k in stale:
            del self.items[k]
        self.dirty = bool(stale)

    def blocked(self, key: str, fingerprint: str) -> bool:
        item = self.items.get(key)
        if not item or item.get("fp") != fingerprint:        # unknown, or the posting changed: eligible again
            return False
        return str(item.get("retry_after", "")) > self._now().isoformat()

    def record(self, key: str, fingerprint: str, kind: str, reason: str) -> None:
        old = self.items.get(key) or {}
        attempts = (old.get("attempts", 0) + 1) if old.get("fp") == fingerprint and old.get("kind") == kind else 1
        if kind == "confirmed":
            wait = timedelta(days=REJECT_CONFIRMED_DAYS)
        elif kind == "soft":
            wait = timedelta(days=REJECT_SOFT_DAYS)
        else:
            first, ceiling = BACKOFF_MINUTES.get(kind, BACKOFF_MINUTES["failed"])
            wait = timedelta(minutes=min(ceiling, first * 2 ** (attempts - 1)))
        self.items[key] = {"kind": kind, "reason": reason[:160], "fp": fingerprint, "attempts": attempts,
                           "at": self._now().isoformat(), "retry_after": (self._now() + wait).isoformat()}
        self.dirty = True

    def clear(self, key: str) -> None:
        if self.items.pop(key, None) is not None:
            self.dirty = True

    def save(self) -> None:
        if self.dirty:
            write_json_atomic(self.path, {"schema_version": 1, "items": self.items})
            self.dirty = False


# ------------------------------------------------------------------------------------------------------------------------ run state
@dataclass
class Posting:
    title: str
    company: str
    location: str
    url: str
    workplace: str = ""
    remote: bool | None = None
    requisition: str = ""
    compensation: str = ""
    description: str = ""
    detail: object = None          # callable() -> dict(description=, location=, compensation=, url=) fetched only for postings that survive triage
    flags: list = field(default_factory=list)


@dataclass
class SourceResult:
    key: str
    status: str = NOT_RUN
    detail: str = ""
    listed: int = 0                 # postings the source returned
    title_filtered: int = 0
    location_filtered: int = 0
    known: int = 0
    short_description: int = 0
    capped: int = 0
    recently_rejected: int = 0      # skipped without a fetch: read lately and excluded, or failed and still backing off
    uncertain_location: int = 0
    new: int = 0
    units_done: int = 0             # boards / agencies / queries finished, and how many there will be: the progress bar's input
    units_total: int = 0
    sub: list = field(default_factory=list)       # per board / agency / query: {"name","status","detail","listed"}
    jobs: list = field(default_factory=list)

    def to_dict(self) -> dict:
        data = {k: v for k, v in self.__dict__.items() if k != "jobs"}
        data["label"] = LABELS.get(self.status, self.status)
        return data


@dataclass(frozen=True)
class SourceDef:
    key: str
    label: str
    kind: str              # listing | research
    method: str
    runner: str = ""       # empty = never run by the button
    static_status: str = NOT_WIRED
    static_detail: str = ""
    aliases: tuple = ()


SOURCES: tuple = (
    SourceDef("employer_boards", "Direct employer boards (Workday, Greenhouse, Lever, Ashby)", "listing",
              "Public JSON feeds of every board already in your queue; Workday is paced (it rate-limits).", "employer_boards",
              aliases=("workday", "myworkdayjobs", "greenhouse", "lever", "ashby", "employer")),
    SourceDef("governmentjobs", "GovernmentJobs", "listing", "Per-agency listing pages (the keyword search needs JavaScript and returned nothing).",
              "governmentjobs", aliases=("governmentjobs", "government jobs", "neogov")),
    SourceDef("robert_half", "Robert Half", "listing", "Public search result pages and posting pages (plain HTTP).", "robert_half", aliases=("robert half", "roberthalf")),
    SourceDef("calcareers", "CalCareers", "listing", "Headless browser fills the keyword form (the page needs a server session), then plain HTTP for each posting.",
              "calcareers", aliases=("calcareers", "cal careers")),
    SourceDef("usajobs", "USAJOBS", "listing", "Official API when USAJOBS_API_KEY and USAJOBS_EMAIL are set; otherwise the public search page in a headless browser.",
              "usajobs", aliases=("usajobs",)),
    *(SourceDef(key, f"Staffing: {label}", "listing", "Checked 2026-12-23; no listing adapter yet.", "", status, detail, aliases)
      for key, label, status, detail, aliases in (
          ("staff_insight_global", "Insight Global", NOT_WIRED, "Current search page: insightglobal.com/jobs/find_a_job/ (the old jobs. address now returns 410). It loads, but the listings are not in the page source (script-rendered); a browser adapter is needed.", ("insight global",)),
          ("staff_kore1", "KORE1", NOT_WIRED, "kore1.com/jobs/ now leads to a guide article; no listing page was found.", ("kore1",)),
          ("staff_prosum", "Prosum", NOT_WIRED, "prosum.com loads but no listing page or posting links are in the page source.", ("prosum",)),
          ("staff_teksystems", "TEKsystems", NOT_WIRED, "teksystems.com/en/careers loads; job search is script-rendered (no posting links in the page).", ("teksystems",)),
          ("staff_vaco", "Vaco", NOT_WIRED, "Posting pages exist (jobs.vaco.com/job/<id>/...) but the listing page shows no postings without script.", ("vaco",)),
          ("staff_marquee", "Marquee Staffing", NOT_WIRED, "Listings are served by Bullhorn and rendered by script; a browser adapter is needed.", ("marquee",)),
          ("staff_caltek", "CalTek Staffing", NOT_WIRED, "Listings are served by a JobDiva portal and rendered by script; a browser adapter is needed.", ("caltek",)),
          ("staff_randstad", "Randstad", NOT_WIRED, "The results page loads (HTTP 200) but holds no posting links in the page source.", ("randstad",)),
          ("staff_staffmark", "Staffmark", NOT_WIRED, "Listings are served by Bullhorn and rendered by script; a browser adapter is needed.", ("staffmark",)),
          ("staff_motion", "Motion Recruitment", NOT_WIRED, "Listings are served by Bullhorn and rendered by script; the local office page returns 404.", ("motion recruitment",)),
          ("staff_ledgent", "Ledgent Technology", NOT_WIRED, "careers.ledgenttech.com loads, but no usable search address or standard posting links were found.", ("ledgent",)),
          ("staff_itc", "Irvine Technology Corporation", BLOCKED, "irvinetechnology.com refuses automated requests (HTTP 403).", ("irvine technology",)))),
    SourceDef("indeed", "Indeed", "listing", "None available.", "", BLOCKED,
              "Indeed refuses automated requests (HTTP 403), also from a headless browser. No supported search interface.", ("indeed",)),
    SourceDef("linkedin", "LinkedIn", "listing", "Deliberately left out of local collection.", "", NOT_WIRED,
              "Left out by your decision. LinkedIn's robots file and terms prohibit automated collection.", ("linkedin",)),
    SourceDef("caljobs", "CalJOBS", "listing", "None working.", "", BLOCKED,
              "The page stays blank in a headless browser (probably a login or bot check). Access is unresolved.", ("caljobs", "cal jobs")),
    SourceDef("careeronestop", "CareerOneStop job search", "listing", "Official API needs a free registration token.", "", NEEDS_CREDENTIAL,
              "No token is set and no adapter is built yet. Set it yourself (never in chat) if you want this source.", ("careeronestop", "career one stop")),
    SourceDef("job_finder", "Job Finder", "listing", "Unresolved.", "", NOT_WIRED,
              "Not wired until you confirm which service you mean (CareerOneStop's Job Finder, or Labor Finders). Not assumed.", ("job finder", "labor finders")),
    SourceDef("onet", "O*NET OnLine", "research", "Career-research resource (alternative job titles); it lists no postings.", "", RESEARCH,
              "Used only to widen titles. Never treated as a source of postings or of your skills.", ("o*net", "onet")),
)


def scheduled_view(root: Path, source: SourceDef) -> dict:
    """What the LAST SCHEDULED (ChatGPT) run said about this source. Kept apart from this button's results."""
    path = root / "07_agent_logs" / "latest_search_report.json"
    if not path.exists():
        return {"state": "no_report", "text": "No scheduled-search report yet."}
    try:
        data = read_json(path)
    except Exception:
        return {"state": "no_report", "text": "The scheduled-search report could not be read."}
    report = data.get("report")
    run = data.get("run_date", "")
    if not report:
        return {"state": "no_report", "text": f"{run}: that run carried no source report (older instructions)."}
    for failure in report.get("access_failures") or []:
        if any(alias in failure.lower() for alias in source.aliases):
            return {"state": "failure", "text": f"{run}: access problem reported: {failure[:140]}"}
    for searched in report.get("sources_searched") or []:
        if any(alias in searched.lower() for alias in source.aliases):
            return {"state": "searched", "text": f"{run}: reported as searched."}
    return {"state": "not_mentioned", "text": f"{run}: not mentioned in its report."}


def local_stamp(value) -> str:
    """'Dec 23, 2:15 PM' in this computer's time zone, from an ISO timestamp. Unreadable input is returned as it came."""
    try:
        moment = datetime.fromisoformat(str(value)).astimezone()
    except (TypeError, ValueError):
        return str(value or "")
    return f"{moment:%b} {moment.day}, {moment:%I:%M %p}".replace(" 0", " ")


def read_status(root: Path) -> dict:
    path = root / STATUS_PATH
    if not path.exists():
        return {"state": "never"}
    data = None
    for attempt in range(5):         # a writer may be replacing the file at this very moment
        try:
            data = read_json(path)
            break
        except Exception:
            time.sleep(0.05)
    if data is None:
        return {"state": "never"}
    if data.get("state") == "running" and not lock_is_held(root):
        data["state"] = "interrupted"
        data["note"] = "The last search stopped before it finished (the app was closed or restarted)."
    return data


def ledger(root: Path) -> dict:
    """Every required source with this run's result (or why there is none) and, separately, the last scheduled run's report."""
    status = read_status(root)
    state = status.get("state", "never")
    active = state == "running"
    ran = status.get("sources", {}) if state != "never" else {}
    rows = []
    for source in SOURCES:
        mine = ran.get(source.key)
        if source.runner and mine:
            current = mine.get("status", NOT_RUN)
            detail = mine.get("detail", "")
            if current == RUNNING and not active:             # the run died or errored while this source was working
                current, detail = SKIPPED, "Stopped before it finished."
            elif current == RUNNING:
                detail = f"{mine.get('units_done', 0)} of {mine.get('units_total', 0)} parts done." if mine.get("units_total") else "Working now."
            result = {"status": current, "detail": detail, "sub": mine.get("sub", []),
                      "counts": {k: mine.get(k, 0) for k in ("listed", "new", "known", "title_filtered", "location_filtered", "uncertain_location",
                                                              "short_description", "capped", "recently_rejected")}}
        elif source.runner and active:
            result = {"status": WAITING, "detail": "Waiting for its turn in this run.", "sub": [], "counts": {}}
        elif source.runner and state in ("error", "interrupted"):
            result = {"status": NOT_RUN, "detail": "The last run stopped before it got here.", "sub": [], "counts": {}}
        elif source.runner:
            result = {"status": NOT_RUN, "detail": "Starts when you click Sync & Refresh Jobs.", "sub": [], "counts": {}}
        else:
            result = {"status": source.static_status, "detail": source.static_detail, "sub": [], "counts": {}}
        rows.append({"key": source.key, "label": source.label, "kind": source.kind, "method": source.method, "can_start": bool(source.runner),
                     "status": result["status"], "status_label": LABELS.get(result["status"], result["status"]), "detail": result["detail"],
                     "sub": result["sub"], "counts": result["counts"], "scheduled": scheduled_view(root, source)})
    listing = [r for r in rows if r["kind"] == "listing"]
    missing = [r["label"] for r in listing if r["status"] not in COVERED]
    imported = status.get("import", {}) or {}
    progress = status.get("progress", {}) or {}
    return {"rows": rows, "missing": missing, "missing_count": len(missing), "listing_count": len(listing), "complete": not missing,
            "state": state, "active": active, "started_at": status.get("started_at", ""), "finished_at": status.get("finished_at", ""),
            "current": status.get("current", ""), "import": imported, "note": status.get("note", ""), "error": status.get("error", ""),
            "new_total": status.get("new_total", 0), "candidates": status.get("candidates", status.get("new_total", 0)),
            "elapsed": status.get("elapsed", 0), "percent": progress.get("percent", 0),
            "sources_done": progress.get("sources_done", 0), "sources_total": progress.get("sources_total", 0),
            "importing": active and str(status.get("current", "")).startswith("Importing"),
            "imported_added": imported.get("added", 0), "imported_known": imported.get("updated", 0)}


# ------------------------------------------------------------------------------------------------------------------------ lock
class RunLock:
    """OS-level non-blocking lock (released automatically if the process dies), so two clicks, two windows or a CLI run cannot overlap."""

    def __init__(self, root: Path):
        self.path = Path(root) / LOCK_PATH
        self.handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self) -> None:
        if not self.handle:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None


def lock_is_held(root: Path) -> bool:
    probe = RunLock(root)
    if probe.acquire():
        probe.release()
        return False
    return True


# ------------------------------------------------------------------------------------------------------------------------ pipeline
def _card_text(link) -> str:
    """Text of the smallest ancestor that holds exactly this one posting link (a result card)."""
    node, best = link, link
    while node.parent is not None and getattr(node.parent, "name", None):
        parent = node.parent
        if len(parent.select('a[href*="/us/en/job/"]')) > 1:
            break
        best = node = parent
    return best.get_text(" ", strip=True)


def parse_rh_card(text: str, title: str) -> tuple[str, str]:
    after = text.split(title, 1)[-1].strip() if title and title in text else text
    found = re.match(r"([A-Z][A-Za-z.\-' ]+, [A-Z]{2})\s*(onsite|hybrid|remote)?", after)
    return (found.group(1), (found.group(2) or "")) if found else ("", "")


def parse_calcareers_row(row: dict) -> dict:
    ctx = row["ctx"]

    def grab(label: str, stop: str) -> str:
        found = re.search(label + r":\s*(.*?)\s*(?:" + stop + r"|$)", ctx)
        return found.group(1).strip() if found else ""
    return {"title": row["title"], "id": row["id"], "department": grab("Department", r"Location:"),
            "location": grab("Location", r"Telework:|Publish Date:"), "telework": grab("Telework", r"Publish Date:|Filing Deadline:"),
            "salary": grab("Salary Range", r"Work Type")}


def parse_usajobs_card(card: dict) -> dict:
    ctx, title = card["context"].replace("\ufffd", "-"), card["title"] or ""
    after = ctx.split(title, 1)[-1].strip() if title and title in ctx else ctx
    found = re.search(r"^(.*?)\s+Open\s+\d{2}/\d{2}/\d{4}", after)
    segment = found.group(1).strip() if found else ""
    return {"id": card["id"], "title": title, "agency": re.split(r"\s+\S\s+Department|\s+-\s+", segment)[0][:120], "location": segment, "context": ctx}


class Run:
    def __init__(self, root: Path, *, http: Http | None = None, browser_factory=None, free_ram=None, clock=time.monotonic,
                 sleep=time.sleep, importer=None, env=None, wall_clock=None):
        self.root, self.http = Path(root), http or Http()
        self.browser_factory, self.clock, self.sleep = browser_factory, clock, sleep
        self.free_ram = free_ram or _default_free_ram
        self.importer, self.env = importer, env if env is not None else os.environ
        self.started = clock()
        self.settings = settings_for(self.root)
        self.known = known_keys(self.root)
        self.rejections = Rejections(self.root / "07_agent_logs" / "local_search_rejections.json", wall_clock)
        self.seen_this_run: set[str] = set()
        self.names = self._company_names()
        self.results: dict[str, SourceResult] = {}
        self.state: dict = {"state": "running", "started_at": now_iso(), "current": "starting", "sources": {}, "import": {}, "new_total": 0}
        self.browser = None

    # -- status
    def save(self, current: str | None = None) -> None:
        if current is not None:
            self.state["current"] = current
        self.state["elapsed"] = int(self.clock() - self.started)
        self.state["sources"] = {k: r.to_dict() for k, r in self.results.items()}
        runnable = [src for src in SOURCES if src.runner]
        finished = sum(1 for r in self.results.values() if r.status != RUNNING)
        running = [r for r in self.results.values() if r.status == RUNNING and r.units_total]
        fraction = (running[0].units_done / running[0].units_total) if running else 0.0
        self.state["progress"] = {"sources_done": finished, "sources_total": len(runnable),
                                  "percent": min(99, int(100 * (finished + min(fraction, 1.0)) / len(runnable))) if self.state.get("state") == "running" else 100}
        self.state["new_total"] = sum(r.new for r in self.results.values())
        try:
            write_json_atomic(self.root / STATUS_PATH, self.state)
        except OSError:
            pass

    def over_budget(self) -> bool:
        return self.clock() - self.started > RUN_BUDGET_SECONDS

    def _company_names(self) -> dict:
        names: dict[str, str] = {}
        for state in QUEUE_STATES:
            for path in (self.root / "03_job_queue" / state).glob("*.json"):
                try:
                    job = read_json(path)
                except Exception:
                    continue
                url, company = job.get("source_url", ""), (job.get("company") or "").strip()
                if not company:
                    continue
                parts = urlsplit(url)
                segs = [s for s in parts.path.split("/") if s]
                host = parts.netloc.lower()
                if "myworkdayjobs.com" in host:
                    names.setdefault("wd:" + host.split(".")[0], company)
                elif host.endswith("governmentjobs.com") and len(segs) > 1 and segs[0] == "careers":
                    names.setdefault("gj:" + segs[1], company)
                elif host in ("jobs.lever.co", "jobs.ashbyhq.com") and segs:
                    names.setdefault(host.split(".")[1] + ":" + segs[0], company)
                elif "greenhouse.io" in host and segs:
                    names.setdefault("gh:" + segs[0], company)
        return names

    # -- the shared triage every source uses
    def triage(self, result: SourceResult, postings, *, detail_cap: int = DETAIL_CAP_PER_SOURCE) -> None:
        useful = attempts = 0           # useful = pages that count against the cap; attempts = every fetch, with a hard ceiling
        for posting in postings:
            result.listed += 1
            key = loose_key(posting.url)
            if key in self.known or key in self.seen_this_run:
                result.known += 1
                continue
            fit = title_fit(posting.title, self.settings)
            if not fit:
                result.title_filtered += 1
                continue
            verdict, reason = classify_locations(posting.location, settings=self.settings, workplace=posting.workplace, remote=posting.remote)
            if verdict == "out":
                result.location_filtered += 1
                continue
            fingerprint = posting_fingerprint(posting)
            needs_page = not posting.description and callable(posting.detail)
            if needs_page:
                if self.rejections.blocked(key, fingerprint):
                    result.recently_rejected += 1       # costs nothing: no fetch, no cap
                    continue
                if useful >= detail_cap or attempts >= detail_cap * DETAIL_ATTEMPT_FACTOR:
                    result.capped += 1                  # not marked known: the next run picks it up
                    continue
                attempts += 1
                try:
                    extra = posting.detail() or {}
                except SourceError as exc:
                    self.rejections.record(key, fingerprint, exc.kind if exc.kind in BACKOFF_MINUTES else "failed", exc.message)
                    result.sub.append({"name": posting.title[:60], "status": FAILED, "detail": f"detail page: {exc.message}", "listed": 0})
                    continue
                posting.description = extra.get("description", "") or posting.description
                posting.compensation = extra.get("compensation", "") or posting.compensation
                posting.url = extra.get("url", "") or posting.url
                if extra.get("location") and verdict != "ok":
                    # judge the resolved places on their own: the listing's placeholder ("2 Locations") must not keep a posting "uncertain"
                    verdict, reason = classify_locations(extra["location"], settings=self.settings, workplace=posting.workplace, remote=posting.remote)
                    posting.location = extra["location"] or posting.location
                    if verdict == "out" and remote_evidence(posting.description):
                        verdict, reason = "uncertain", f"listed only in places outside {self.settings.area_label}, but the description says the role is remote; eligibility is not stated ({reason})"
                    if verdict == "out":
                        self.rejections.record(key, fingerprint, "confirmed", reason)
                        result.location_filtered += 1      # a confirmed exclusion does not use up the cap
                        continue
                useful += 1
            if len((posting.description or "").strip()) < MIN_DESCRIPTION_CHARS:
                if needs_page:
                    self.rejections.record(key, fingerprint, "soft", "description too short")
                result.short_description += 1
                continue
            self.rejections.clear(key)
            flags = list(posting.flags)
            if fit == "broad":
                flags.append(BROAD_FLAG.format(word=next(w for w in self.settings.broad_words if _word(w, posting.title.lower()))))
            if verdict == "uncertain":
                result.uncertain_location += 1
                flags.append(f"LOCATION UNCERTAIN: {reason}.")
            note = f"Found by the local search of {result.key.replace('_', ' ')}; not yet scored."
            self.seen_this_run.add(key)
            result.jobs.append({"title": posting.title.strip()[:200], "company": posting.company.strip()[:200] or "Unknown employer",
                                "location": (posting.location or "Not stated").strip()[:200], "compensation": posting.compensation or "Not listed",
                                "requisition": posting.requisition, "source_url": posting.url, "description": posting.description.strip(),
                                "match_reason": " ".join([note] + flags)})
            result.new += 1
        self.rejections.save()

    def finish_source(self, result: SourceResult) -> None:
        """Pick the honest status from what actually happened. Failed boards are never counted as zero results."""
        failed = [s for s in result.sub if s["status"] in (FAILED, BLOCKED) and not s.get("detail", "").startswith("detail page")]
        ok = [s for s in result.sub if s["status"] in COVERED]
        skipped = [s for s in result.sub if s["status"] == SKIPPED]
        if result.sub and not ok and failed:
            blocked = all(s["status"] == BLOCKED for s in failed)
            result.status = BLOCKED if blocked else FAILED
            result.detail = f"All {len(failed)} {'were refused' if blocked else 'failed'}: {failed[0]['detail']}"
        elif failed or skipped:
            result.status = PARTIAL
            result.detail = f"{len(ok)} searched, {len(failed)} failed, {len(skipped)} skipped (see list)."
        elif result.listed == 0:
            result.status, result.detail = ZERO, "Searched; the source returned no postings."
        else:
            result.status = SEARCHED
            result.detail = f"{result.listed} listed, {result.new} new for review."
        if result.capped:
            result.detail += f" {result.capped} more not read this run (detail-page cap); the next run continues."

    # -- adapters -------------------------------------------------------------------------------------------------------
    def run_source(self, source: SourceDef) -> None:
        result = SourceResult(key=source.key, status=RUNNING)
        self.results[source.key] = result
        self.save(f"Searching {source.label}")
        if self.over_budget():
            result.status, result.detail = SKIPPED, "Skipped: the run reached its time limit."
            return
        try:
            getattr(self, "_src_" + source.runner)(result)
        except SourceError as exc:
            result.status = {"blocked": BLOCKED}.get(exc.kind, FAILED)
            result.detail = exc.message
        except Exception as exc:            # one source must never stop the others
            result.status, result.detail = FAILED, f"Unexpected {type(exc).__name__}: {str(exc)[:120]}"
        if result.status == RUNNING:         # a source must always end with an honest status
            result.status, result.detail = FAILED, "The source ended without reporting a result."
        self.save()

    def _sub(self, result, name, status, detail="", listed=0):
        result.sub.append({"name": name, "status": status, "detail": detail, "listed": listed})
        result.units_done += 1

    def _board_company(self, kind: str, token: str, fallback: str) -> str:
        return self.names.get(f"{kind}:{token}") or fallback

    def _src_employer_boards(self, result: SourceResult) -> None:
        boards = discover_boards(self.root, self.settings)
        total = sum(len(v) for k, v in boards.items() if k != "governmentjobs")
        if not total:
            result.status, result.detail = ZERO, "No employer boards were found in the queue."
            return
        result.units_total = total
        for token in boards["greenhouse"]:
            self._board(result, "Greenhouse " + token, lambda t=token: self._greenhouse(t))
        for token in boards["lever"]:
            self._board(result, "Lever " + token, lambda t=token: self._lever(t))
        for token in boards["ashby"]:
            self._board(result, "Ashby " + token, lambda t=token: self._ashby(t))
        for tenant, wd, site in boards["workday"]:
            self._board(result, f"Workday {tenant}", lambda a=(tenant, wd, site): self._workday(*a), cap=DETAIL_CAP_PER_WORKDAY_BOARD)
        self.finish_source(result)
        result.detail = f"{len(boards['workday'])} Workday, {len(boards['greenhouse'])} Greenhouse, {len(boards['lever'])} Lever, " \
                        f"{len(boards['ashby'])} Ashby boards. " + result.detail

    def _board(self, result: SourceResult, name: str, fetch, cap: int = DETAIL_CAP_PER_SOURCE) -> None:
        if self.over_budget():
            self._sub(result, name, SKIPPED, "time limit reached")
            return
        self.save(f"Employer boards: {name}")
        before = result.listed
        try:
            postings = list(fetch())
            self.triage(result, postings, detail_cap=cap)
            listed = result.listed - before
            self._sub(result, name, SEARCHED if listed else ZERO, "", listed)
        except SourceError as exc:
            self._sub(result, name, BLOCKED if exc.kind == "blocked" else FAILED, exc.message)

    def _greenhouse(self, token):
        data = self.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true&pay_transparency=true")
        for job in data.get("jobs", []):
            yield Posting(job.get("title", ""), job.get("company_name") or self._board_company("gh", token, token), (job.get("location") or {}).get("name", ""),
                          job.get("absolute_url", ""), requisition=str(job.get("requisition_id") or ""), description=html_to_text(job.get("content", "")),
                          compensation=greenhouse_pay(job.get("pay_input_ranges")))

    def _lever(self, token):
        data = self.http.get_json(f"https://api.lever.co/v0/postings/{token}?mode=json")
        for job in data if isinstance(data, list) else []:
            cats = job.get("categories") or {}
            where = " / ".join(x for x in [cats.get("location", "")] + list(cats.get("allLocations") or []) if x)
            lists = "\n".join(f"{x.get('text', '')}\n{html_to_text(x.get('content', ''))}" for x in job.get("lists") or [])
            pay_text = job.get("salaryDescriptionPlain", "")        # Lever keeps pay outside the description fields
            body = "\n".join(x for x in [job.get("descriptionPlain", ""), lists, pay_text, job.get("additionalPlain", "")] if x)
            yield Posting(job.get("text", ""), self._board_company("lever", token, token), where, job.get("hostedUrl", ""),
                          workplace=job.get("workplaceType", ""), description=body, compensation=lever_pay(job.get("salaryRange")))

    def _ashby(self, token):
        data = self.http.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true")
        for job in data.get("jobs", []):
            if job.get("isListed") is False:
                continue
            where = " / ".join([job.get("location", "")] + [s.get("location", "") if isinstance(s, dict) else str(s) for s in job.get("secondaryLocations") or []])
            comp = (job.get("compensation") or {}).get("compensationTierSummary", "")
            yield Posting(job.get("title", ""), self._board_company("ashby", token, token), where, job.get("jobUrl", ""),
                          workplace=job.get("workplaceType", ""), remote=job.get("isRemote"), compensation=comp,
                          description=job.get("descriptionPlain", ""))

    def _workday(self, tenant, wd, site):
        base = f"https://{tenant}.{wd}.myworkdayjobs.com"
        seen: set[str] = set()
        for term in self.settings.workday_queries:
            for offset in (0, 20):
                data = self.http.post_json(f"{base}/wday/cxs/{tenant}/{site}/jobs",
                                           {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term},
                                           headers={"Accept": "application/json"})
                rows = data.get("jobPostings") or []
                for row in rows:
                    path = row.get("externalPath", "")
                    if not path or path in seen:
                        continue
                    seen.add(path)

                    def detail(path=path):
                        info = (self.http.get_json(f"{base}/wday/cxs/{tenant}/{site}{path}").get("jobPostingInfo")) or {}
                        where = " / ".join(x for x in [info.get("location", "")] + list(info.get("additionalLocations") or []) if x)
                        return {"description": html_to_text(info.get("jobDescription", "")), "location": where, "url": info.get("externalUrl", "")}
                    yield Posting(row.get("title", ""), self._board_company("wd", tenant, tenant), row.get("locationsText", ""), f"{base}/{site}{path}",
                                  requisition=(row.get("bulletFields") or [""])[0], detail=detail)
                if len(rows) < 20 or (data.get("total") or 0) <= offset + 20:
                    break

    # GovernmentJobs
    def _src_governmentjobs(self, result: SourceResult) -> None:
        agencies = discover_boards(self.root, self.settings)["governmentjobs"]
        if not agencies:
            result.status, result.detail = SKIPPED, "No public agencies are configured or present in your queue."
            return
        result.units_total = len(agencies)
        for agency in agencies:
            if self.over_budget():
                self._sub(result, agency, SKIPPED, "time limit reached")
                continue
            self.save(f"GovernmentJobs: {agency}")
            before = result.listed
            try:
                self.triage(result, list(self._govjobs_agency(agency)))
                listed = result.listed - before
                self._sub(result, f"GovernmentJobs {agency}", SEARCHED if listed else ZERO, "", listed)
            except SourceError as exc:
                self._sub(result, f"GovernmentJobs {agency}", BLOCKED if exc.kind == "blocked" else FAILED, exc.message)
        self.finish_source(result)

    def _govjobs_agency(self, agency):
        from bs4 import BeautifulSoup
        local = self.settings.public_agencies or {}
        by_zip = bool(self.settings.zip_code)
        company = local.get(agency) or self._board_company("gj", agency, agency.upper())
        in_area = agency in local
        area = ", ".join(x for x in (self.settings.area_label, self.settings.home_state_codes[0].upper() if self.settings.home_state_codes else "") if x)
        seen: set[str] = set()
        for page in range(1, GOVJOBS_PAGES + 1):
            raw = self.http.get(f"https://www.governmentjobs.com/careers/home/index?agency={agency}&sort=PostingDate&isDescendingSort=true&page={page}",
                                headers={"X-Requested-With": "XMLHttpRequest"})
            items = BeautifulSoup(raw, "lxml").select("li.list-item[data-job-id]")
            fresh = 0
            for item in items:
                link = item.select_one("a.item-details-link")
                job_id = item.get("data-job-id", "")
                if not link or not job_id or job_id in seen:
                    continue
                seen.add(job_id)
                fresh += 1
                meta = [li.get_text(" ", strip=True) for li in item.select("ul.list-meta > li")]
                url = "https://www.governmentjobs.com" + link.get("href", "")
                place = meta[0] if meta and re.search(r"[A-Za-z], [A-Z]{2}\b", meta[0]) and "$" not in meta[0] else ""
                where = f"{place}; {company}, {area}" if in_area and place else (f"{company}, {area}" if in_area else place)
                if by_zip:      # the agency's city only when its name says it; otherwise the listed place, or unknown
                    town = company[8:] if company.lower().startswith("city of ") else ""
                    where = place or (f"{town}, {self.settings.home_state_codes[0].upper()}" if town else company)

                def detail(url=url):
                    return {"description": self._govjobs_detail(url)}
                yield Posting(link.get_text(strip=True), company, where, url, requisition=job_id,
                              compensation=next((m for m in meta if "$" in m), ""), detail=detail)
            if len(items) < 10 or not fresh:
                break

    def _govjobs_detail(self, url: str) -> str:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(self.http.get(url), "lxml")
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("@type") == "JobPosting" and data.get("description"):
                text = html_to_text(data["description"])
                if len(text) >= MIN_DESCRIPTION_CHARS:
                    return text
        node = soup.select_one("#details-info")
        return node.get_text("\n", strip=True) if node else ""

    # Robert Half
    def _src_robert_half(self, result: SourceResult) -> None:
        from bs4 import BeautifulSoup
        seen: set[str] = set()
        cities, terms = self.settings.rh_cities, self.settings.rh_terms
        if not cities or not terms:
            result.status, result.detail = SKIPPED, "Needs a job title and a U.S. city and state in your preferences."
            return
        result.units_total = len(cities) * len(terms)
        for city in cities:
            for term in terms:
                if self.over_budget():
                    self._sub(result, f"{city}/{term}", SKIPPED, "time limit reached")
                    continue
                self.save(f"Robert Half: {term} near {city}")
                try:
                    raw = self.http.get(f"https://www.roberthalf.com/us/en/jobs/{city}/{term}")
                except SourceError as exc:
                    self._sub(result, f"{city}/{term}", BLOCKED if exc.kind == "blocked" else FAILED, exc.message)
                    continue
                postings = []
                for link in BeautifulSoup(raw, "lxml").select('a[href*="/us/en/job/"]'):
                    href = link.get("href", "")
                    if not href.endswith("-usen") or href in seen or not link.get_text(strip=True):
                        continue
                    seen.add(href)
                    url = href if href.startswith("http") else "https://www.roberthalf.com" + href
                    title = link.get_text(strip=True)
                    where, workplace = parse_rh_card(_card_text(link), title)
                    postings.append(Posting(title, "Robert Half (client employer not named)", where, url, workplace=workplace,
                                            detail=lambda u=url: self._rh_detail(u)))
                before = result.listed
                self.triage(result, postings)
                self._sub(result, f"{city}/{term}", SEARCHED if result.listed > before else ZERO, "", result.listed - before)
        self.finish_source(result)

    def _rh_detail(self, url: str) -> dict:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(self.http.get(url), "lxml")
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except ValueError:
                continue
            posting = data.get("mainEntity") if isinstance(data, dict) else None
            if isinstance(posting, dict) and posting.get("@type") == "JobPosting":
                pay = (posting.get("baseSalary") or {}).get("value") or {}
                comp = f"${pay.get('minValue')} - ${pay.get('maxValue')} {str(pay.get('unitText', '')).lower()}".strip() if pay.get("minValue") else ""
                addr = ((posting.get("jobLocation") or {}).get("address")) or {}
                where = ", ".join(x for x in [addr.get("addressLocality"), addr.get("addressRegion")] if x)
                return {"description": html_to_text(posting.get("description", "")), "compensation": comp, "location": where}
        return {}

    # Browser sources ------------------------------------------------------------------------------------------------
    def _browser(self):
        free = self.free_ram()
        if free < BROWSER_MIN_FREE_GB:
            raise SourceError("skipped", f"Skipped: {free:.1f} GB RAM free, the browser step needs {BROWSER_MIN_FREE_GB} GB.")
        if self.browser is None:
            factory = self.browser_factory or PlaywrightBrowser
            self.browser = factory()
        return self.browser

    def _browser_guard(self) -> None:
        if self.free_ram() < HARD_STOP_FREE_GB:
            raise SourceError("skipped", f"Stopped: free RAM fell below the {HARD_STOP_FREE_GB} GB hard stop.")

    def _src_calcareers(self, result: SourceResult) -> None:
        if not self.settings.calcareers_terms:
            result.status, result.detail = SKIPPED, "California state jobs; your preferences do not name a California location."
            return
        try:
            browser = self._browser()
        except SourceError as exc:
            result.status, result.detail = SKIPPED, exc.message
            return
        seen: set[str] = set()
        result.units_total = len(self.settings.calcareers_terms)
        for term in self.settings.calcareers_terms:
            self.save(f"CalCareers: {term}")
            try:
                self._browser_guard()
                rows = browser.calcareers_search(term)
            except SourceError as exc:
                self._sub(result, term, SKIPPED if exc.kind == "skipped" else FAILED, exc.message)
                if exc.kind == "skipped":
                    break
                continue
            postings = []
            for row in rows:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                url = f"https://calcareers.ca.gov/CalHrPublic/Jobs/JobPosting.aspx?JobControlId={row['id']}"
                telework = (row.get("telework") or "").lower()
                postings.append(Posting(row["title"], f"{row.get('department') or 'State of California'} (State of California)",
                                        row.get("location", ""), url, workplace="remote" if telework == "remote" else telework,
                                        requisition="JC-" + row["id"], compensation=row.get("salary", ""),
                                        detail=lambda u=url: {"description": self._cc_detail(u)}))
            before = result.listed
            self.triage(result, postings)
            self._sub(result, term, SEARCHED if result.listed > before else ZERO, "", result.listed - before)
        self.finish_source(result)

    def _cc_detail(self, url: str) -> str:
        from bs4 import BeautifulSoup
        node = BeautifulSoup(self.http.get(url), "lxml").select_one("#main-content")
        return node.get_text("\n", strip=True) if node else ""

    def _src_usajobs(self, result: SourceResult) -> None:
        if not self.settings.usajobs_terms:
            result.status, result.detail = SKIPPED, "Add a job title to your preferences first."
            return
        if self.env.get("USAJOBS_API_KEY") and self.env.get("USAJOBS_EMAIL"):
            from . import usajobs
            jobs = usajobs.search(days=14, limit=40, settings=self.settings)
            result.listed = len(jobs)
            for job in jobs:
                key = loose_key(job["source_url"])
                if key in self.known or key in self.seen_this_run:
                    result.known += 1
                    continue
                if len(job["description"]) < MIN_DESCRIPTION_CHARS:
                    result.short_description += 1
                    continue
                self.seen_this_run.add(key)
                result.jobs.append(job)
                result.new += 1
            self.finish_source(result)
            result.detail = f"Official API (location filter: {self.settings.usajobs_api_note or 'none'}). " + result.detail
            return
        try:
            browser = self._browser()
        except SourceError as exc:
            result.status, result.detail = SKIPPED, exc.message
            return
        seen: set[str] = set()
        where = self.settings.usajobs_location
        places = [where] if isinstance(where, str) else list(where)
        searches = [(term, place) for term in self.settings.usajobs_terms for place in places]
        result.units_total = len(searches)
        for term, place in searches:
            label = f"{term} in {place}" if len(places) > 1 else term
            self.save(f"USAJOBS public search: {label}")
            try:
                self._browser_guard()
                cards = browser.usajobs_search(term, place)
            except SourceError as exc:
                self._sub(result, label, SKIPPED if exc.kind == "skipped" else FAILED, exc.message)
                if exc.kind == "skipped":
                    break
                continue
            postings = []
            for card in cards:
                if card["id"] in seen:
                    continue
                seen.add(card["id"])
                url = f"https://www.usajobs.gov/job/{card['id']}"
                flags = []
                if re.search(r"internal to an agency|federal employees", card.get("context", ""), re.I):
                    flags.append("USAJOBS lists this as open only to current federal employees or an agency's own staff.")
                postings.append(Posting(card["title"], card.get("agency") or "Federal agency", card.get("location", ""), url, requisition=card["id"],
                                        flags=flags, detail=lambda u=url: self._usajobs_detail(browser, u)))
            before = result.listed
            self.triage(result, postings, detail_cap=15)
            self._sub(result, term, SEARCHED if result.listed > before else ZERO, "", result.listed - before)
        self.finish_source(result)
        result.detail = "Public search page in a headless browser (no API key set). " + result.detail

    def _usajobs_detail(self, browser, url: str) -> dict:
        self._browser_guard()
        return {"description": browser.page_text(url)}

    # -- whole run --------------------------------------------------------------------------------------------------
    def execute(self) -> dict:
        order = ["employer_boards", "governmentjobs", "robert_half", "calcareers", "usajobs"]
        by_key = {s.key: s for s in SOURCES}
        try:
            for key in order:
                self.run_source(by_key[key])
        finally:
            if self.browser is not None:
                try:
                    self.browser.close()
                except Exception:
                    pass
        jobs = [job for result in self.results.values() for job in result.jobs]
        self.state["candidates"] = len(jobs)
        self.save("Importing the candidates")
        self.state["import"] = self._import(jobs)
        self.state["state"] = "finished"
        self.state["finished_at"] = now_iso()
        self.save("Finished")
        return self.state

    def _import(self, jobs: list) -> dict:
        if not jobs:
            return {"jobs_sent": 0, "message": "No new postings passed your job-title and location preferences."}
        incoming = self.root / "09_job_inbox" / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone()
        name = f"{stamp:%Y-%m-%d_%H%M%S}_local_search_shortlist.json"
        searched = [LABELS_BY_KEY[k] for k, r in self.results.items() if r.status in COVERED | {PARTIAL}]
        failures = [f"{LABELS_BY_KEY[k]}: {r.detail}" for k, r in self.results.items() if r.status not in COVERED | {PARTIAL}]
        write_json_atomic(incoming / name, {
            "schema_version": 1, "run_date": stamp.date().isoformat(), "generated_at": stamp.isoformat(timespec="seconds"), "producer": PRODUCER,
            "search_report": {"sources_searched": searched, "access_failures": failures, "new_count": len(jobs),
                              "notes": "Local button search; unscored."},
            "jobs": jobs})
        importer = self.importer
        if importer is None:
            from .inbox import process_inbox as importer
        for attempt in range(4):
            result = importer(self.root)
            if result.get("status") != "busy":
                return {"jobs_sent": len(jobs), "file": name, "added": result.get("added", 0), "updated": result.get("updated", 0),
                        "rejected": result.get("files_rejected", 0), "status": result.get("status", "")}
            self.sleep(5)
        return {"jobs_sent": len(jobs), "file": name, "status": "busy",
                "message": "The importer was busy; the file waits in the inbox and the next Sync & Refresh will import it."}


LABELS_BY_KEY = {s.key: s.label for s in SOURCES}


def discover_boards(root: Path, settings: SearchSettings) -> dict:
    """The employer boards and GovernmentJobs agencies already present in the queue (the same ones the 68-board plan was built from)."""
    boards = {"workday": set(), "greenhouse": set(), "lever": set(), "ashby": set(), "governmentjobs": set()}
    urls = []
    for state in QUEUE_STATES:
        for path in (root / "03_job_queue" / state).glob("*.json"):
            try:
                urls.append(read_json(path).get("source_url", ""))
            except Exception:
                continue
    for path in (root / "09_job_inbox" / "processed").glob("*.json"):
        try:
            urls.extend(j.get("source_url", "") for j in read_json(path).get("jobs", []))
        except Exception:
            continue
    for url in set(urls):
        parts = urlsplit(url or "")
        host, segs = parts.netloc.lower(), [s for s in parts.path.split("/") if s]
        m = re.match(r"([a-z0-9\-]+)\.(wd\d+)\.myworkdayjobs\.com", host)
        if m:
            site = [s for s in segs if not re.match(r"^[a-z]{2}-[A-Z]{2}$", s) and s != "job"]
            if site:
                boards["workday"].add((m.group(1), m.group(2), site[0]))
        elif host.endswith("greenhouse.io") and segs and segs[0] not in ("embed",):
            boards["greenhouse"].add(segs[0])
        elif host == "jobs.lever.co" and segs:
            boards["lever"].add(segs[0])
        elif host == "jobs.ashbyhq.com" and segs:
            boards["ashby"].add(segs[0])
        elif host.endswith("governmentjobs.com") and len(segs) >= 2 and segs[0] == "careers":
            boards["governmentjobs"].add(segs[1])
    boards["governmentjobs"] |= set(settings.public_agencies or {})
    return {k: sorted(v) for k, v in boards.items()}


def _default_free_ram() -> float:
    from .resource_policy import free_ram_gb
    return free_ram_gb()


class PlaywrightBrowser:
    """Headless Microsoft Edge through the already-installed Playwright. One page at a time; always closed. No login, no challenge solving."""

    def __init__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(channel="msedge", headless=True)
        except Exception:
            self._browser = self._pw.chromium.launch(headless=True)
        self._context = self._browser.new_context()

    def close(self) -> None:
        for step in (self._context.close, self._browser.close, self._pw.stop):
            try:
                step()
            except Exception:
                pass

    def _settle(self, page) -> None:
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        time.sleep(1.5)

    def calcareers_search(self, term: str) -> list:
        page = self._context.new_page()
        try:
            page.goto("https://calcareers.ca.gov/CalHrPublic/Search/JobSearchResults.aspx", wait_until="domcontentloaded", timeout=30000)
            page.fill("#cphMainContent_txtKeyword", term)
            page.click("#cphMainContent_btnSearch")
            self._settle(page)
            rows = page.evaluate("""()=>{const out=[],seen=new Set();document.querySelectorAll('a[href*="JobPosting.aspx?JobControlId="]').forEach(a=>{
                const t=a.innerText.trim(); const id=a.href.split('=').pop(); if(!t||t==='View Job Posting'||seen.has(id))return; seen.add(id);
                let el=a; for(let i=0;i<6&&el;i++){el=el.parentElement; if(el&&el.innerText.length>150)break;}
                out.push({title:t,id:id,ctx:(el?el.innerText:'').replace(/\\s+/g,' ')})});return out}""")
        except Exception as exc:
            raise SourceError("failed", f"browser: {type(exc).__name__}") from None
        finally:
            page.close()
        return [parse_calcareers_row(row) for row in rows]

    def usajobs_search(self, term: str, location: str) -> list:
        page = self._context.new_page()
        try:
            page.goto(f"https://www.usajobs.gov/search/results/?k={quote_plus(term)}&l={quote_plus(location)}", wait_until="domcontentloaded", timeout=30000)
            self._settle(page)
            cards = page.evaluate("""()=>{const out=[],seen=new Set();document.querySelectorAll('a[href*="/job/"]').forEach(a=>{const m=a.href.match(/\\/job\\/(\\d+)/);
                if(!m||seen.has(m[1]))return; seen.add(m[1]); let el=a; for(let i=0;i<6&&el;i++){el=el.parentElement; if(el&&el.innerText.length>120)break;}
                out.push({id:m[1],title:a.innerText.trim(),context:(el?el.innerText:'').replace(/\\s+/g,' ')})});return out}""")
        except Exception as exc:
            raise SourceError("failed", f"browser: {type(exc).__name__}") from None
        finally:
            page.close()
        return [parse_usajobs_card(card) for card in cards]

    def page_text(self, url: str) -> str:
        page = self._context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            self._settle(page)
            return page.inner_text("body")
        except Exception as exc:
            raise SourceError("failed", f"browser: {type(exc).__name__}") from None
        finally:
            page.close()


# ------------------------------------------------------------------------------------------------------------------------ entry points
def after_search(run: "Run") -> dict:
    """The rest of Sync & Refresh: fill missing pay (captured text, then the posting's source), then exchange scores."""
    from . import enrich, listing, package_queue, scoring_queue
    done = run.state.get("state")
    run.state["state"] = "running"
    out: dict = {}
    for name, label, step in (("pay", "Checking missing pay", lambda: enrich.from_sources(run.root, run.http)),
                              ("postings", "Reading full postings", lambda: enrich.full_postings(run.root, run.http)),
                              ("same_opening", "Combining repeats", lambda: listing.reconcile(run.root)),
                              ("scoring", "Exchanging scores", lambda: scoring_queue.sync(run.root)),
                              ("packages", "Building returned packages", lambda: package_queue.sync(run.root))):
        run.save(label)
        try:
            out[name] = step()
        except Exception as exc:
            out[name] = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
    run.state["state"], run.state["after"] = done, out
    run.save("Finished")
    return out


def run_locked(root: Path, lock: RunLock, **kwargs) -> dict:
    """Run one search while holding `lock`. Always releases it and always leaves a final status behind."""
    run = Run(root, **kwargs)
    try:
        state = run.execute()
        after_search(run)
        return state
    except Exception as exc:
        run.state["state"], run.state["error"] = "error", f"{type(exc).__name__}: {str(exc)[:160]}"
        run.state["finished_at"] = now_iso()
        run.save("Stopped by an error")
        return run.state
    finally:
        lock.release()


def start_in_background(root: Path, **kwargs) -> dict:
    """Start a search unless one is already running. Returns {'started': bool, 'message': str}."""
    root = Path(root)
    lock = RunLock(root)
    if not lock.acquire():
        status = read_status(root)
        return {"started": False, "message": f"A search is already running (started {status.get('started_at', 'earlier')[:19].replace('T', ' ')}); "
                                             f"it was not started twice."}
    thread = threading.Thread(target=run_locked, args=(root, lock), kwargs=kwargs, name="local-search", daemon=True)
    write_json_atomic(root / STATUS_PATH, {"state": "running", "started_at": now_iso(), "current": "starting", "sources": {}, "import": {}, "new_total": 0})
    thread.start()
    return {"started": True, "message": "Local search started. Progress and per-source results are on the dashboard."}


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="i_found_a_career.local_search")
    parser.add_argument("--root", required=True)
    parser.add_argument("--ledger", action="store_true", help="print the source ledger (no network)")
    parser.add_argument("--run", action="store_true", help="run the search now (network; imports new postings)")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if args.run:
        lock = RunLock(root)
        if not lock.acquire():
            print("A search is already running.")
            return 1
        state = run_locked(root, lock)
        print(json.dumps({k: state.get(k) for k in ("state", "new_total", "import", "error")}, indent=2))
        return 0 if state.get("state") == "finished" else 2
    data = ledger(root)
    for row in data["rows"]:
        print(f"{row['label']:60} {row['status_label']}")
    print("Coverage:", "complete" if data["complete"] else "INCOMPLETE - " + "; ".join(data["missing"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
