"""Create a usable local installation from the shipped defaults and examples.

Never overwrites an existing file. Personal profile data is NOT created here:
the profile comes from onboarding (or from the user copying an example and
editing it). Returns a plain list of what it did so the caller can show it.
"""
from __future__ import annotations

import shutil
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]

# (source under the shipped package, destination under the installation root, required for the app to run)
COPIES = (
    ("config/defaults/pre_application_scoring_rubric.default.txt", "config/pre_application_scoring_rubric.txt"),
    ("config/defaults/prohibited_claims.default.json", "00_profile/prohibited_claims.json"),
    ("config/examples/agent_config.example.json", "config/agent_config.json"),
)
# Examples the user must edit and rename themselves; never installed as live data.
EXAMPLE_ONLY = ("config/examples/verified_experience.example.json", "config/examples/work_preferences.example.json")


def install_defaults(root: Path, package_root: Path = PACKAGE_ROOT) -> list[str]:
    root = Path(root)
    actions: list[str] = []
    for source, destination in COPIES:
        target = root / destination
        if target.exists():
            actions.append(f"kept existing {destination}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(package_root / source, target)
        actions.append(f"created {destination} from {source}")
    return actions


def missing_for_first_run(root: Path) -> list[str]:
    """Files the user still has to provide before the first application can be built."""
    root = Path(root)
    needed = ("00_profile/verified_experience.json", "00_profile/work_preferences.json")
    return [relative for relative in needed if not (root / relative).exists()]
