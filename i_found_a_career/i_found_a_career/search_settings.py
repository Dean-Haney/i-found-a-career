"""What to search for and where, for THIS installation.

Everything comes from the user's own preferences (00_profile/work_preferences.json). An installation may also keep
config/search_settings.json (private, never distributed): any key present there replaces the derived value. Nothing
about any particular person, place or job title is built into the program.

With no preferences there is nothing to search for: no role terms, no places, no sources.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import geo
from .storage import read_json

PREFERENCES = Path("00_profile") / "work_preferences.json"
OVERRIDES = Path("config") / "search_settings.json"

US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co", "connecticut": "ct",
    "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia",
    "kansas": "ks", "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi",
    "minnesota": "mn", "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv", "new hampshire": "nh",
    "new jersey": "nj", "new mexico": "nm", "new york": "ny", "north carolina": "nc", "north dakota": "nd", "ohio": "oh",
    "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy"}
CODE_TO_STATE = {code: name for name, code in US_STATES.items()}
GOAL_QUERIES = 4          # extra searches per source for goals nothing else would ask for


@dataclass(frozen=True)
class SearchSettings:
    role_terms: tuple = ()
    goal_terms: tuple = ()                # the saved career goals; they count even when an override lists other titles
    exclude_terms: tuple = ()
    short_role_words: tuple = ()          # whole words that alone make a title a named match, e.g. an abbreviation
    broad_words: tuple = ()               # a title holding one of these is kept and flagged "check the fit"
    workday_queries: tuple = ()
    area_label: str = "your area"
    area_terms: tuple = ()                # a county, area or whole state ("x county, ohio"): matches by itself, within its state
    places: tuple = ()                    # "town, state", or a bare town that is matched next to the home state
    ambiguous_places: tuple = ()          # town names that must not match on their own
    home_state: str = ""                  # the state of residence; empty when the profile does not say
    home_state_codes: tuple = ()
    allow_remote: bool = True
    allow_local: bool = True              # onsite or hybrid
    public_agencies: dict = None          # GovernmentJobs agency slug -> name, all inside the user's area
    rh_cities: tuple = ()
    rh_terms: tuple = ()
    calcareers_terms: tuple = ()
    usajobs_terms: tuple = ()
    usajobs_location: object = ""         # one place, or a tuple of them
    usajobs_api_keywords: tuple = ()
    usajobs_api_places: tuple = ()
    usajobs_api_note: str = ""
    pay_points_hourly: tuple = ()         # hourly pay needed for 10, 7 and 4 compensation points
    pilot_place: str = ""
    zip_code: str = ""                    # set when the user saved a ZIP and distance; it then replaces the named places
    origin: tuple = ()                    # (latitude, longitude) of that ZIP
    radius_miles: int = 0
    coverage_notes: tuple = ()            # what the sources can and cannot search around the ZIP
    relocate: bool = False                # U.S. jobs outside the area go to review instead of being left out
    other_countries: tuple = ()           # countries the user permits; they are reviewed, never auto-accepted


def _strings(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[\n;]+", value)
    return [str(x).strip() for x in value or [] if str(x).strip()]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def parse_place(text: str) -> tuple[str, str]:
    """'Springfield, IL' -> ('springfield', 'illinois'). Either part may be empty."""
    parts = [p.strip().lower().rstrip(".") for p in re.split(r"[,]", text) if p.strip()]
    if parts and parts[-1] in ("us", "usa", "united states", "u.s"):
        parts.pop()
    if not parts:
        return "", ""
    last = re.sub(r"\s+\d{5}(-\d{4})?$", "", parts[-1])
    state = CODE_TO_STATE.get(last) or (last if last in US_STATES else "")
    if state:
        return (parts[-2] if len(parts) > 1 else ""), state
    return parts[0], ""


def names_state(text: str, state: str) -> bool:
    """True when lower-case `text` names this U.S. state, in full or as its abbreviation after a comma, dash or bracket."""
    full = rf"(?<![a-z]){'(?<!west )' if state == 'virginia' else ''}{state}(?![a-z]){'(?!,? d[.]?c)' if state == 'washington' else ''}"
    return bool(re.search(rf"{full}|(?:^|[,(\-]\s*){US_STATES[state]}(?![a-z])", text))


def _rejoin(entries: list[str]) -> list[str]:
    """Earlier first-launch forms saved 'City, ST' as two entries. Put a state back with the city it followed."""
    joined: list[str] = []
    for entry in entries:
        city, state = parse_place(entry)
        lone_state = state and not city and "," not in entry
        if lone_state and joined and "," not in joined[-1] and (len(entry.strip(" .")) == 2 or not parse_place(joined[-1])[1]):
            joined[-1] = f"{joined[-1]}, {entry}"
        else:
            joined.append(entry)
    return joined


def residence_state(location: str) -> str:
    """The state the person lives in, from their own profile location. Also reads 'Springfield IL 62701', written without a comma."""
    state = parse_place(location)[1] if location else ""
    if not state:
        found = re.search(r"\s([a-z]{2})\.?(?:\s+\d{5}(?:-\d{4})?)?$", (location or "").strip().lower())
        state = CODE_TO_STATE.get(found.group(1), "") if found else ""
    return state


def target_hourly(preferences: dict) -> float | None:
    """The pay target as an hourly figure. Accepts a number, '$25/hour' or '$60,000 a year'."""
    value = preferences.get("target_hourly_when_listed") or preferences.get("minimum_pay")
    found = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(k)?", str(value or "").lower())
    if not found:
        return None
    number = float(found.group(1).replace(",", "")) * (1000 if found.group(2) else 1)
    if not number:
        return None
    return number / 2080 if number >= 1000 else number


def derive(preferences: dict, home_location: str = "") -> dict:
    """Search values from one person's stated preferences. Accepts the first-launch form's keys and the older profile keys."""
    roles = _strings(preferences.get("target_roles"))
    terms = tuple(dict.fromkeys(r.lower() for r in roles))
    last_words = tuple(dict.fromkeys(w for w in (re.sub(r"[^a-z]", "", t.split()[-1]) for t in terms) if len(w) > 3))
    workplace = [w.lower() for w in _strings(preferences.get("preferred_workplace") or preferences.get("workplace"))]
    stated = _strings(preferences.get("preferred_locations") or preferences.get("locations"))
    if "preferred_locations" not in preferences and "exclude_titles" not in preferences:      # saved by the older form
        stated = _rejoin(stated)
    stated = [s for s in stated if "remote" not in s.lower()]
    allow_remote = not workplace or "remote" in workplace
    allow_local = not workplace or "onsite" in workplace or "hybrid" in workplace
    areas, places, states, cities, names = [], [], [], [], []
    for entry in stated:
        city, state = parse_place(entry)
        if state:
            states.append(state)
        kept = f"{city}, {state}" if city and state else city or state        # each place keeps its own state
        if not city or city.endswith(" county") or city.endswith(" area"):
            areas.append(kept)
        else:
            places.append(kept)
            cities.append((city, state))
        name = (city or state).title()
        names.append(f"{name}, {US_STATES[state].upper()}" if city and state and len(stated) > 1 else name)
    home = residence_state(home_location)      # where the person lives, never where they are looking
    codes = (US_STATES[home], home) if home in US_STATES else ()
    hourly = target_hourly(preferences)
    return {
        "role_terms": terms, "exclude_terms": tuple(t.lower() for t in _strings(preferences.get("exclude_titles"))),
        "short_role_words": (), "broad_words": last_words, "workday_queries": terms[:3],
        "area_label": " or ".join(dict.fromkeys(n for n in names if n)) or "your area", "area_terms": tuple(areas), "places": tuple(places), "ambiguous_places": (),
        "home_state": home, "home_state_codes": codes, "allow_remote": allow_remote, "allow_local": allow_local,
        "public_agencies": {},
        "rh_cities": tuple(dict.fromkeys(f"{_slug(c)}-{US_STATES[s or home]}" for c, s in cities if (s or home) in US_STATES)),
        "rh_terms": tuple(_slug(t) for t in terms[:5]),
        "calcareers_terms": terms[:5] if "california" in (states or [home]) else (),
        "usajobs_terms": terms[:3], "usajobs_location": tuple(stated) if len(stated) > 1 else "".join(stated),
        "usajobs_api_keywords": terms[:5],
        "usajobs_api_places": tuple(([{"LocationName": s, "Radius": "25"} for s in stated] if allow_local else [])
                                    + ([{"RemoteIndicator": "True"}] if allow_remote else [])),
        "usajobs_api_note": " or ".join(x for x in [*(stated if allow_local else []), "remote" if allow_remote else ""] if x),
        "pay_points_hourly": (hourly, round(hourly * 0.8, 2), round(hourly * 0.6, 2)) if hourly else (),
        "pilot_place": "",
    }


def _read(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = read_json(path)
    return data if isinstance(data, dict) else {}


def around_zip(area: dict, base: dict) -> dict:
    """The confirmed search area, applied to every query and to filtering: within the distance of the home ZIP, OR in one of the
    cities or counties also named. It replaces any other geography."""
    found = geo.resolve_zip(area["zip"])
    if not found:
        return {}
    lat, lon, code, city = found
    state, radius, remote = CODE_TO_STATE.get(code, ""), int(area["miles"]), bool(area.get("include_remote"))
    origin = (lat, lon)
    area_terms, included, names, extra_cities = [], {}, [], []
    for entry in area.get("include_areas") or ():
        hit = geo.resolve_area(entry, US_STATES, code)
        if not hit:
            continue
        kind, name, st = hit
        names.append(name.title())
        if kind == "county":
            area_terms.append(f"{name}, {CODE_TO_STATE[st]}")
            towns = geo.counties()[(name, st)]
            sized = sorted((t for t in towns if (t, st) in geo.places()), key=lambda t: -geo.places()[(t, st)][2])
            extra_cities += [(t, st) for t in sized[:1]]
        else:
            towns = {name}
            extra_cities.append((name, st))
        included.update({(t, st): None for t in sorted(towns)})
    agencies, others = {}, {}
    for slug, name in (base.get("public_agencies") or {}).items():
        town = name[8:].lower() if name.lower().startswith("city of ") else ""
        hit = geo.places().get((town, code)) if town else None
        if (town, code) in included or (hit and geo.miles(origin, hit) <= radius):
            agencies[slug] = name
        elif not town:
            others[slug] = name
    if agencies:                              # county and district agencies sit beside the cities kept
        agencies.update(others)
    near = [c for c, s in geo.cities_within(origin, radius) if s == code and c != city]
    where = f"{city.title()}, {state.title()}"
    also_where = [f"{t.title()}, {CODE_TO_STATE[s].title()}" for t, s in extra_cities if (t, s) != (city, code)]
    label = " or ".join([f"{radius} miles of {area['zip']}", *names])
    roles = base.get("role_terms") or ()
    notes = ["Employer boards (Workday, Greenhouse, Lever, Ashby) cannot search by area: they list every opening and your area is applied afterward. Which employers are listed comes from your job history.",
             f"GovernmentJobs: {len(agencies)} known agencies in this area." if agencies else "GovernmentJobs: NOT COVERED in this area (no known agencies there).",
             "CalCareers searches all of California; your area is applied afterward." if code == "ca" else "CalCareers: NOT COVERED (California state jobs only).",
             "Indeed, LinkedIn, CalJOBS and other blocked or unwired sources are not searched.",
             "Your AI search is told this area through the feedback file only once its saved instructions say to read it; its results are filtered here either way."]
    return {
        "area_label": label, "area_terms": tuple(area_terms),
        "places": tuple(f"{t}, {CODE_TO_STATE[s]}" for t, s in included),
        "ambiguous_places": tuple(t for t, _ in included if geo.in_other_states(t)),
        "home_state": state, "home_state_codes": (code, state), "allow_remote": remote,
        "zip_code": area["zip"], "origin": origin, "radius_miles": radius, "coverage_notes": tuple(notes),
        "relocate": bool(area.get("relocate")),
        "other_countries": tuple(str(c).lower() for c in area.get("other_countries") or ()),
        "public_agencies": agencies,
        "rh_cities": tuple(dict.fromkeys(f"{_slug(t)}-{s}" for t, s in [(city, code), *extra_cities, *((c, code) for c in near)]))[:5],
        "calcareers_terms": tuple(roles[:5]) if code == "ca" else (),
        "usajobs_location": where,
        "usajobs_api_places": tuple(([{"LocationName": w, "Radius": str(radius)} for w in [where, *also_where]] if base.get("allow_local", True) else [])
                                    + ([{"RemoteIndicator": "True"}] if remote else [])),
        "usajobs_api_note": label + (" or remote" if remote else ""),
    }


def add_career_goals(values: dict, preferences: dict) -> None:
    """Make every saved career goal count: it names a matching title, and a goal no existing query would find is queried too."""
    goals = tuple(dict.fromkeys(g.lower() for g in _strings(preferences.get("target_roles"))))
    values["goal_terms"] = goals
    for key, shape in (("workday_queries", str), ("rh_terms", _slug), ("calcareers_terms", str),
                       ("usajobs_terms", str), ("usajobs_api_keywords", str)):
        have = tuple(values.get(key) or ())
        if not have:          # that source is off for this search area; goals do not turn it on
            continue
        extra = [shape(g) for g in goals if not any(q.lower() in shape(g).lower() for q in have)]
        values[key] = have + tuple(dict.fromkeys(extra))[:GOAL_QUERIES]


def settings_for(root: Path) -> SearchSettings:
    root = Path(root)
    profile = _read(root / "00_profile" / "verified_experience.json")
    values = derive(_read(root / PREFERENCES), str((profile.get("identity") or {}).get("location") or ""))
    values.update({k: v for k, v in _read(root / OVERRIDES).items() if k in values})
    area = geo.saved(root)
    if area:
        values.update(around_zip(area, values))
    add_career_goals(values, _read(root / PREFERENCES))
    return SearchSettings(**{k: (v if isinstance(v, (dict, str, bool, int)) else tuple(v)) for k, v in values.items()})
