"""The ONE reader of pay stated in a posting's text. It reports what is written and nothing else.

found      one pay figure or range that the text presents as pay for this job
ambiguous  several different figures (for example one band per city), or another currency; nothing is written
absent     no usable figure in THIS text. That is not proof the employer published none.

Bonus and overtime wording is kept separately and is never counted as base pay."""
from __future__ import annotations

import html
import re

_CUR = r"(?P<{n}>CAD|AUD|NZD|SGD|HKD|C\$|CA\$|A\$|NZ\$|HK\$)?\s?"
_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?\s?([kK](?![a-z]))?"
_UNIT = r"(?:\s*(?:/|per\b|an\b|a\b)?\s*(hourly|hour|hr|annually|annual|annum|year|yr|monthly|month|weekly|week|daily|day)\b)?"
_MONEY = re.compile(_CUR.format(n="cur") + r"(?:\$|USD\s?)\s?" + _NUM + r"(?:\s?USD)?" + _UNIT
                    + r"(?:\s*(?:-|–|—|to\b|and\b)\s*" + _CUR.format(n="cur2") + r"(?:\$|USD\s?)?\s?" + _NUM + r"(?:\s?USD)?" + _UNIT + r")?", re.I)
UNITS = {"hourly": "hour", "hour": "hour", "hr": "hour", "annually": "year", "annual": "year", "annum": "year", "year": "year", "yr": "year",
         "monthly": "month", "month": "month", "weekly": "week", "week": "week", "daily": "day", "day": "day"}
LIMITS = {"hour": (5, 500), "day": (80, 5000), "week": (300, 20000), "month": (1500, 100000), "year": (15000, 1500000)}
PAY_WORD = re.compile(r"\b(?:salary|salaries|pay|compensation|base|rate|wage|range|starting|earn(?:ings)?|ote)\b", re.I)
NOT_PAY = re.compile(r"tuition|reimburs|sign[- ]?on|signing|referral|retention|bonus|stipend|401\s?\(?k|minimum wage|\bassets\b|revenue|\baum\b|budget|"
                     r"valuation|funding|raised|portfolio|award|discount|allowance|\bcredit\b|insurance|deductible|third[- ]party|unverified|"
                     r"not treated|does not publish|relocation|commission", re.I)
ONE_PLACE = re.compile(r"for (?:candidates|applicants|employees) (?:based|located|residing|living) in|published [A-Z][a-z]+(?: [A-Z][a-z]+)? (?:annual )?range", re.I)
FOREIGN_AFTER = re.compile(r"^\s*(?:CAD|AUD|NZD|SGD|HKD|GBP|EUR)\b")


def _value(whole: str, cents: str | None, k: str | None) -> float:
    return float(whole.replace(",", "") + (cents or "")) * (1000 if k else 1)


def _money(value: float) -> str:
    return f"${value:,.0f}" if value == int(value) else f"${value:,.2f}"


def _sentence(text: str, pattern: str, skip: str = "") -> str:
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if re.search(pattern, sentence, re.I) and not (skip and re.search(skip, sentence, re.I)):
            return re.sub(r"\s+", " ", sentence).strip()[:200]
    return ""


def read_pay(text: str) -> dict:
    text = html.unescape(text or "").replace("\xa0", " ")
    text = re.sub("[\u2010\u2011\u2012\u2212]", "-", text)
    text = re.sub(r"-\s?to\s?-\s?", " to ", text)
    out = {"status": "absent", "compensation": "", "reason": "",
           "bonus": _sentence(text, r"\bbonus(?:es)?\b", skip=r"referral|sign[- ]?on|signing"),
           "overtime": _sentence(text, r"overtime[- ]eligible|eligible for overtime|\bnon[- ]exempt\b")}
    found: dict = {}
    foreign, one_place, listed_until, unlabelled = False, False, -1000, False
    bare: list = []                 # ranges shown without a pay word: listed as written, never counted as confirmed pay
    for m in _MONEY.finditer(text):
        before, after = text[max(0, m.start() - 90):m.start()], text[m.end():m.end() + 45]
        if re.match(r"\s*(?:million|billion|bn\b|[MB]\b)", after):
            continue
        low = _value(m.group(2), m.group(3), m.group(4))
        high = _value(m.group(7), m.group(8), m.group(9)) if m.group(7) else None
        if high is not None and high < low:
            high = None
        unit = UNITS.get((m.group(10) or m.group(5) or "").lower(), "")
        word = max((w.end() for w in PAY_WORD.finditer(before)), default=-1)
        other = max((w.end() for w in NOT_PAY.finditer(before)), default=-1)
        if other > word or re.match(r"\s*(?:sign[- ]?on|signing|referral|retention|annual)?\s*(?:bonus|stipend|reimbursement|allowance|credit|in (?:tuition|assets|revenue))", after, re.I):
            continue
        if unit == "hour" and low < 30 and "minimum wage" in text[:m.start()].lower():        # state minimum-wage lists
            continue
        in_a_list = high is not None and low >= 15000 and m.start() - listed_until < 200      # the next band in a list of places
        if word < 0 and not unit and not in_a_list:
            if other < 0 and high is not None and low >= 15000:
                unlabelled = True
                bare.append(f"{_money(low)}-{_money(high)}")
            continue
        if m.group("cur") or FOREIGN_AFTER.match(after):
            foreign = True
            continue
        if not unit and low >= 15000 and re.search(r"annual|salary|per year", before + after[:25], re.I):
            unit = "year"
        if unit:
            if not all(LIMITS[unit][0] <= v <= LIMITS[unit][1] for v in (low, high) if v is not None):
                continue
        elif low < 15000 and not (high is not None and 10 <= low <= 500 and high <= 500):
            continue
        key = (low, high)
        found[key] = found.get(key) or unit
        listed_until = m.end()
        one_place = one_place or bool(ONE_PLACE.search(before[-60:]) or ONE_PLACE.match(after.lstrip()))
    if len(found) == 2:                       # the same pay given hourly and yearly is one figure, not a conflict
        (a, ua), (b, ub) = sorted(found.items(), key=lambda item: item[0][0])
        if ua == "hour" and ub == "year" and abs(a[0] * 2080 - b[0]) <= b[0] * 0.05:
            del found[a]
    if len(found) == 1 and one_place:
        out.update(status="ambiguous", reason="the figure is stated for one location only")
    elif len(found) == 1:
        (low, high), unit = next(iter(found.items()))
        amount = f"{_money(low)}-{_money(high)}" if high is not None and high != low else _money(low)
        start = re.search(re.escape(amount.split("-")[0]), text)
        if high is None and start and re.search(r"up to\s*$", text[max(0, start.start() - 8):start.start()], re.I):
            amount = "Up to " + amount
        out.update(status="found", compensation=f"{amount}/{unit}" if unit else amount)
    elif found:
        out.update(status="ambiguous", reason=f"{len(found)} different pay figures (for example one per location)")
    elif unlabelled:
        out.update(status="ambiguous", reason="a figure range is shown without saying that it is pay")
    elif foreign:
        out.update(status="ambiguous", reason="pay is stated in another currency")
    if out["status"] == "ambiguous":
        shown = [f"{_money(low)}-{_money(high)}" if high is not None and high != low else _money(low) for low, high in found]
        shown = list(dict.fromkeys(shown or bare))
        out["listed"] = ("Listed in posting (check which applies): " + "; ".join(shown[:4])
                         + (f"; {len(shown) - 4} more" if len(shown) > 4 else "")) if shown else ""
    return out


_PERIODS = ((r"hour|/\s?hr\b", 2080), (r"week|/\s?wk\b", 52), (r"month|/\s?mo\b", 12), (r"year|annual|/\s?yr\b", 1))


def _yearly_top(segment: str) -> float | None:
    """The most one stated pay offers, per year. None when that cannot be told."""
    text = segment.lower()
    if re.search(r"[€£]|\b(cad|eur|gbp|aud|inr)\b|\+|\b(from|starting|minimum|at least|more)\b|doe", text):
        return None
    found = re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(k\b)?(?:\s*(?:-|–|—|to)\s*\$?\s?(\d[\d,]*(?:\.\d+)?)\s*(k\b)?)?", text)
    amounts = [float(n.replace(",", "")) * (1000 if k else 1) for low, lk, high, hk in found for n, k in ((low, lk), (high, hk)) if n]
    if not amounts:
        return None
    top = max(amounts)
    factor = next((f for pattern, f in _PERIODS if re.search(pattern, text)), 1 if top >= 10000 else None)
    return top * factor if factor else None


def below_minimum(compensation: str, yearly_minimum: float) -> bool:
    """True only when every stated pay tops out under the minimum. A range that reaches it, or unclear pay, is not below."""
    if missing(compensation):
        return False
    tops = [_yearly_top(part) for part in str(compensation).split(";")]
    return all(top is not None and top < yearly_minimum for top in tops)


def missing(compensation) -> bool:
    return str(compensation or "").strip().lower() in ("", "not listed", "not stated")


def fill(job: dict, description: str) -> dict:
    """Used wherever a job enters: fill an EMPTY pay field (and bonus/overtime wording) from its own text."""
    result = read_pay(description)
    if missing(job.get("compensation")) and result["status"] == "found":
        job["compensation"] = result["compensation"]
    for key, field in (("bonus", "pay_bonus"), ("overtime", "pay_overtime")):
        if result[key] and not job.get(field):
            job[field] = result[key]
    return result
