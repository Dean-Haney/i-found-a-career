"""Re-run the deterministic checks on an existing package and, when something fails, produce a corrected sibling package with an audit trail.

The original folder is never modified except for ONE added pointer file. The corrected package is built by the same writer as every other package, in
`<package>/corrected_<timestamp>/`, from the original preparation_result.json after the same removals-and-restorations the builder applies.
A local model is NOT used: this is deterministic, so no model approval is implied. Llama's advisory opinion is not treated as proof of accuracy.

  python -m i_found_a_career.revalidate --root <app root> --folder <APPLIED folder> [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .models import PreparationResult
from .package_checks import enforce_order, load_check_config, prune, run_checks
from .package_writer import create_application_package
from .storage import now_iso, read_json, write_json_atomic


def revalidate(root: Path, folder: Path, *, dry_run: bool = False) -> dict:
    root, folder = Path(root), Path(folder)
    result = PreparationResult.model_validate(read_json(folder / "preparation_result.json"))
    job = read_json(folder / "job_metadata.json")
    profile = read_json(root / "00_profile" / "verified_experience.json")
    prefs_path = root / "00_profile" / "work_preferences.json"
    preferences = read_json(prefs_path) if prefs_path.is_file() else {}
    packet_path = folder / "job_packet.json"
    packet = read_json(packet_path) if packet_path.is_file() else {}
    posting = (folder / "job_description.txt").read_text(encoding="utf-8", errors="replace")
    config = load_check_config(root)
    include_cover = bool(result.cover_letter.strip())

    def check(r):
        return run_checks(r, profile=profile, packet=packet, config=config, include_cover_letter=include_cover, posting=posting, preferences=preferences)

    before = check(result)
    report = {"checked_at": now_iso(), "package": folder.name, "findings_before": [f.as_dict() for f in before], "model_used": False,
              "note": "Deterministic re-check. Advisory audit-model approval is not proof of factual accuracy."}
    if not before:
        report.update(status="clean", corrected_folder="")
        return report
    fixed, notes = result, []
    fixed, order_notes = enforce_order(fixed, config, profile)
    notes += order_notes
    fixed, prune_notes, _ = prune(fixed, check(fixed), profile)
    notes += prune_notes
    after = check(fixed)
    report.update(automatic_edits=notes, findings_after=[f.as_dict() for f in after])
    if after:
        report.update(status="unfixable", corrected_folder="")
        return report
    if dry_run:
        report.update(status="would_correct", corrected_folder="")
        return report
    stamp = now_iso().replace(":", "").replace("-", "")[:15]
    dest = folder / f"corrected_{stamp}"
    created = create_application_package(root, job, fixed, include_cover, dest=dest)
    write_json_atomic(created / "revalidation_report.json", report | {"status": "corrected", "corrected_folder": str(created)})
    write_json_atomic(created / "preparation_result.before_correction.json", result.model_dump())
    (folder / "CORRECTION_AVAILABLE.txt").write_text(
        f"A deterministic re-check found problems in this package (see {created.name}/revalidation_report.json). Use the corrected copy in "
        f"{created.name}/ . Nothing in this original package was changed.\n", encoding="utf-8")
    report.update(status="corrected", corrected_folder=str(created))
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--folder", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    out = revalidate(Path(a.root), Path(a.folder), dry_run=a.dry_run)
    print(json.dumps({k: v for k, v in out.items() if k != "findings_before"} | {"n_findings_before": len(out["findings_before"])}, indent=1, ensure_ascii=False))
    return 0 if out["status"] in ("clean", "corrected", "would_correct") else 1


if __name__ == "__main__":
    sys.exit(main())
