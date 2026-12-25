"""Prompt rule blocks that differ between installations.

The shipped defaults are generic. An installation's own wording lives in
config/personal_prompt_rules.json (git-ignored). A block present in the local
file replaces the default of the same name; a block set to null is omitted from
the prompt. Everything else in the prompt stays in preparation_queue.py.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

BLOCK_NAMES = ("workflow_invariant", "ai_system_rules", "job_language",
               "cover_wording", "cover_evidence", "cover_final_review")
DEFAULTS_RELATIVE = Path("config") / "defaults" / "prompt_rules.default.json"
LOCAL_RELATIVE = Path("config") / "personal_prompt_rules.json"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]


class PromptRulesError(ValueError):
    """Raised when a rules file is unreadable or malformed. Never ignored silently."""


@dataclass(frozen=True)
class PromptRules:
    blocks: dict
    source: str  # "default" or "local"


def _read_blocks(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PromptRulesError(f"Cannot read prompt rules {path}: {exc}") from exc
    blocks = data.get("blocks") if isinstance(data, dict) else None
    if not isinstance(blocks, dict):
        raise PromptRulesError(f"{path} must contain an object named 'blocks'.")
    unknown = sorted(set(blocks) - set(BLOCK_NAMES))
    if unknown:
        raise PromptRulesError(f"{path} has unknown block names: {', '.join(unknown)}.")
    for name, value in blocks.items():
        if value is not None and not (isinstance(value, str) and value.strip() and "\n" not in value):
            raise PromptRulesError(f"{path}: block '{name}' must be one non-empty line of text or null.")
    return blocks


def default_rules() -> PromptRules:
    blocks = _read_blocks(PACKAGE_ROOT / DEFAULTS_RELATIVE)
    missing = [n for n in BLOCK_NAMES if n not in blocks]
    if missing:
        raise PromptRulesError(f"Shipped defaults are missing blocks: {', '.join(missing)}.")
    return PromptRules(blocks=dict(blocks), source="default")


def load_prompt_rules(root: Path) -> PromptRules:
    rules = default_rules()
    local = Path(root) / LOCAL_RELATIVE
    if not local.exists():
        return rules
    merged = dict(rules.blocks)
    merged.update(_read_blocks(local))
    return PromptRules(blocks=merged, source="local")
