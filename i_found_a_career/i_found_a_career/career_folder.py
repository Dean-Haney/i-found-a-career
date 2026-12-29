"""my_career/ shows the person's job search in plain files: what they want, what they are good at, where and for how much.

It is a VIEW. The one authoritative source is 00_profile (work_preferences.json and verified_experience.json), changed through
onboarding and Settings. The app rewrites these files and reads nothing back from them. The folder is private."""
from __future__ import annotations

from pathlib import Path

from . import geo
from .storage import read_json

FOLDER = "my_career"
NOTE = "# A copy for reading. The app rewrites it; change these in onboarding or Settings."


def _json(path: Path) -> dict:
    try:
        return read_json(path) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def write(root: Path) -> Path | None:
    root = Path(root)
    preferences = _json(root / "00_profile" / "work_preferences.json")
    if not preferences.get("target_roles"):
        return None
    area = geo.saved(root) or {}
    target = preferences.get("target_hourly_when_listed")
    pages = {
        "1_what_i_want.txt": preferences["target_roles"],
        "2_what_im_good_at.txt": _json(root / "00_profile" / "verified_experience.json").get("skills") or [],
        "3_where_and_pay.txt": [
            f"Within {area['miles']} miles of {area['zip']}" if area else "Area not confirmed yet",
            *[f"Also: {name}" for name in area.get("include_areas") or []],
            f"Remote: {'yes' if area.get('include_remote') else 'no'}" if area else "",
            f"Target pay: ${target}/hour" if target else "",
            "Arrangements: " + ", ".join(preferences.get("preferred_arrangements") or [])],
    }
    folder = root / FOLDER
    folder.mkdir(exist_ok=True)
    pages["README.md"] = ["These files are copies of your saved profile and preferences."]
    for name, lines in pages.items():
        text = "\n".join([NOTE, *[str(line) for line in lines if line]]) + "\n"
        path = folder / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
    return folder
