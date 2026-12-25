"""End-to-end synthetic build through the real builder. Uses ONLY fictional data (tools/synthetic_fixture.py) in a temporary root.

  python tools/synthetic_e2e.py --root <empty dir> --mode direct|hq [--job-chars 9000]

Runs start_build() synchronously with the real model client for that mode, then prints the run record, the package file list and the
audit report. Refuses nothing itself: quiet hours, RAM and model-busy refusals come from the client exactly as in the app.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
import synthetic_fixture as fx  # noqa: E402
from i_found_a_career.cli import initialize  # noqa: E402
from i_found_a_career.storage import now_iso, write_json_atomic  # noqa: E402

HQ_PYTHON = os.environ.get("TCP_HQ_PYTHON", "python")      # the Python that has tzdata for the HQ gateway; set TCP_HQ_PYTHON to override


def make_synthetic_root(root: Path, access: dict, job_chars: int = 9000, match: dict | None = None, job_id: str = "syn000000001") -> str:
    initialize(root)
    write_json_atomic(root / "00_profile" / "verified_experience.json", fx.PROFILE)
    write_json_atomic(root / "00_profile" / "work_preferences.json", fx.PREFERENCES)
    from docx import Document
    baseline = root / "01_baseline_resume" / "baseline.docx"
    doc = Document(); doc.add_paragraph("SYNTHETIC BASELINE"); doc.save(baseline)
    write_json_atomic(root / "config" / "agent_config.json", {"baseline_resume": "01_baseline_resume/baseline.docx", "model_access": access})
    description = fx.make_job_description(job_chars)
    job = {"job_id": job_id, "created_at": now_iso(), "status": "apply", "decision_at": now_iso(), "title": "Reporting and Data Analyst",
           "company": "Example Regional Services", "requisition": "SYN-1001", "location": "Sampleville, Exampleland",
           "compensation": "$38.00 - $46.00 per hour", "source_url": "https://jobs.example.invalid/syn-1001", "description": description}
    if match:
        job["pre_application_match"] = match
    write_json_atomic(root / "03_job_queue" / "apply" / f"{job_id}.json", job)
    from i_found_a_career.job_snapshot import capture_job_snapshot
    capture_job_snapshot(root, job, description, "description_file")
    return job_id


def access_for(mode: str, quiet: dict | None = None) -> dict:
    quiet = quiet or {"timezone": "America/Los_Angeles", "start": "06:20", "end": "13:15", "weekdays_only": True}
    if mode == "direct":
        return {"mode": "direct", "quiet_hours": quiet, "min_free_ram_gb": 2.0}
    hq = ROOT.parents[1]
    return {"mode": "hq", "hq": {"python": HQ_PYTHON, "bridge": str(hq / "THE_MACHINE" / "SHARED_TECHNICAL_INFRASTRUCTURE" / "AGENT_RUNTIME" / "career_bridge.py")}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("direct", "hq"), required=True)
    ap.add_argument("--job-chars", type=int, default=9000)
    args = ap.parse_args()
    root = Path(args.root)
    if root.exists() and any(root.iterdir()):
        raise SystemExit("--root must be empty or new (synthetic data only)")
    root.mkdir(parents=True, exist_ok=True)
    access = access_for(args.mode)
    job_id = make_synthetic_root(root, access, args.job_chars)
    from i_found_a_career.auto_builder import start_build
    from i_found_a_career.model_client import make_client
    client = make_client(root)
    run = start_build(root, job_id, client, threaded=False)
    out = {"run": {k: run.get(k) for k in ("status", "stage", "writes", "audits", "error", "folder", "mode")}}
    folder = Path(run["folder"]) if run.get("folder") else None
    if folder and folder.is_dir():
        out["files"] = sorted(p.name for p in folder.iterdir())
        report = folder / "audit_report.json"
        out["audit_report"] = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else None
    print(json.dumps(out, indent=2, default=str))
    return 0 if run.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
