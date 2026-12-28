"""ZIP and city coordinates, and straight-line miles, from the U.S. Census Gazetteer files (2025, public domain) kept in geo_data/.
Nothing is sent anywhere. A location is resolved only when it names both a city and its state; anything else is unknown."""
from __future__ import annotations

import gzip
import math
import re
from functools import lru_cache
from pathlib import Path

from .storage import read_json, write_json_atomic

DATA = Path(__file__).parent / "geo_data"
SAVED = Path("config") / "location_search.json"        # private to this installation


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


def saved(root: Path) -> dict:
    """{'zip': '00000', 'miles': 25, 'include_remote': True}, or {} when the user has not saved a search area."""
    path = Path(root) / SAVED
    if not path.is_file():
        return {}
    data = read_json(path)
    return data if isinstance(data, dict) and data.get("zip") else {}


def save(root: Path, code: str, radius: str, include_remote: bool) -> str:
    """Store the search area. Returns '' or what is wrong with the input."""
    code = (code or "").strip()
    if not re.fullmatch(r"\d{5}", code) or not resolve_zip(code):
        return "Enter a 5-digit ZIP code that the Census file knows (PO-box-only ZIPs are not in it)."
    try:
        number = int(str(radius).strip())
    except ValueError:
        number = 0
    if not 1 <= number <= 500:
        return "Enter a distance from 1 to 500 miles."
    path = Path(root) / SAVED
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {"zip": code, "miles": number, "include_remote": bool(include_remote)})
    return ""
