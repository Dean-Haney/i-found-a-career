"""ZIP and city coordinates, and straight-line miles, from the U.S. Census Gazetteer files (2025, public domain) kept in geo_data/.
Nothing is sent anywhere. A location is resolved only when it names both a city and its state; anything else is unknown."""
from __future__ import annotations

import gzip
import math
import re
from functools import lru_cache
from pathlib import Path

from .storage import now_iso, read_json, write_json_atomic

DATA = Path(__file__).parent / "geo_data"
PREFERENCES = Path("00_profile") / "work_preferences.json"      # the one record; private to this installation
LEGACY = Path("config") / "location_search.json"                # written by the former ZIP bar (V1.13)


def _lines(name: str) -> list[list[str]]:
    with gzip.open(DATA / f"{name}.tsv.gz", "rt", encoding="utf-8") as handle:
        return [line.rstrip("\n").split("\t") for line in handle]


@lru_cache(maxsize=1)
def zips() -> dict:
    return {z: (float(a), float(b), state) for z, a, b, state in _lines("zips")}


@lru_cache(maxsize=1)
def places() -> dict:
    """(city, state code) -> (lat, lon, land square miles)."""
    found: dict = {}
    for name, state, lat, lon, land in _lines("places"):
        key, value = (name, state), (float(lat), float(lon), float(land or 0))
        if key not in found or value[2] > found[key][2]:
            found[key] = value
    return found


def miles(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def resolve_zip(code: str):
    """(lat, lon, state code, nearest city in that state) for a ZIP, or None."""
    point = zips().get((code or "").strip())
    if not point or point[2] in ("", "dc", "pr"):      # states only
        return None
    state = point[2]
    (city, _), _ = min((item for item in places().items() if item[0][1] == state), key=lambda item: miles(point, item[1]))
    return point[0], point[1], state, city


def cities_within(point, radius: float) -> list[tuple[str, str]]:
    """Cities inside the radius, largest first."""
    inside = [(value[2], key) for key, value in places().items() if miles(point, value) <= radius]
    return [key for _, key in sorted(inside, reverse=True)]


def locate(text: str, state_names: dict) -> list[tuple[float, float]]:
    """Coordinates of every 'City, ST' / 'City, State' / 'ST - City' / '..., California, Brea' named in the text."""
    codes = set(state_names.values())

    def state_of(piece: str) -> str:
        piece = re.sub(r"\s+\d{5}(-\d{4})?$", "", piece)
        return state_names.get(piece) or (piece if piece in codes else "")

    pieces = [p.strip(" .()") for p in re.split(r"[,()]|\s[-–]\s", (text or "").lower()) if p.strip(" .()")]
    found = []
    for first, second in zip(pieces, pieces[1:]):
        for city, state in ((first, state_of(second)), (second, state_of(first))):
            hit = places().get((city, state)) if state else None
            if hit:
                found.append((hit[0], hit[1]))
    return found


@lru_cache(maxsize=1)
def counties() -> dict:
    """(county name, state code) -> the Census places in it."""
    found: dict = {}
    for city, state, county in _lines("counties"):
        found.setdefault((county, state), set()).add(city)
    return found


@lru_cache(maxsize=None)
def in_other_states(city: str) -> bool:
    return len({state for name, state in places() if name == city}) > 1


def resolve_area(text: str, state_codes: dict, home_code: str = ""):
    """'Orange County, CA' -> ('county', 'orange county', 'ca'); 'Irvine' -> ('city', 'irvine', home state). None when not found."""
    parts = [p.strip().lower().rstrip(".") for p in (text or "").split(",") if p.strip()]
    if not parts or len(parts) > 2:          # more than one place on a line is refused, never partly read
        return None
    last = parts[-1]
    code = state_codes.get(last) or (last if last in state_codes.values() else "")
    name = parts[0] if code else ", ".join(parts)
    code = code or home_code
    if (name, code) in counties():
        return "county", name, code
    if (name, code) in places():
        return "city", name, code
    return None


def saved(root: Path) -> dict:
    """The confirmed search area, or {} when the user has not confirmed one. A résumé address is never used as one."""
    path = Path(root) / PREFERENCES
    data = read_json(path) if path.is_file() else {}
    area = data.get("search_area") if isinstance(data, dict) else None
    if isinstance(area, dict) and area.get("zip") and area.get("confirmed_at"):
        return area
    old = Path(root) / LEGACY                   # a ZIP the user saved in the former bar is their confirmed choice
    if old.is_file():
        data = read_json(old)
        if isinstance(data, dict) and data.get("zip"):
            return data
    return {}


def check_area(form: dict) -> tuple[dict, str]:
    """(search area, '') from form values, or ({}, what is wrong)."""
    from .search_settings import US_STATES
    code = str(form.get("zip") or "").strip()
    found = resolve_zip(code) if re.fullmatch(r"\d{5}", code) else None
    if not found:
        return {}, "Enter a 5-digit ZIP code that the Census file knows (PO-box-only ZIPs are not in it)."
    try:
        miles_ = int(str(form.get("miles") or "").strip())
    except ValueError:
        miles_ = 0
    if not 1 <= miles_ <= 500:
        return {}, "Enter a distance from 1 to 500 miles."
    also = [line.strip() for line in re.split(r"[\r\n;]+", str(form.get("include_areas") or "")) if line.strip()]
    unknown = [entry for entry in also if not resolve_area(entry, US_STATES, found[2])]
    if unknown:
        return {}, f"Not found as a city or county: {', '.join(unknown)}. Write it like 'Irvine, CA' or 'Orange County, CA', one per line."
    return {"zip": code, "miles": miles_, "include_remote": bool(form.get("include_remote")), "include_areas": also,
            "relocate": bool(form.get("relocate")),
            "other_countries": [c.strip() for c in re.split(r"[\r\n,;]+", str(form.get("other_countries") or "")) if c.strip()],
            "confirmed_at": now_iso()}, ""


def save(root: Path, area: dict, workplace: list | None = None) -> None:
    """Store a checked area in the preference record, keeping the previous record under 00_profile/versions."""
    path = Path(root) / PREFERENCES
    data = read_json(path) if path.is_file() else {}
    if path.is_file():
        write_json_atomic(path.parent / "versions" / f"work_preferences.before_{re.sub(r'[^0-9]', '', now_iso())[:14]}.json", data)
    data["search_area"] = area
    for key in ("preferred_locations", "locations"):         # one geography only; the earlier value is in versions/
        data.pop(key, None)
    if workplace is not None:
        data["preferred_workplace"] = list(workplace)
        data.pop("workplace", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, data)
