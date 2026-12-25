"""Auditor accuracy on SYNTHETIC cases: deliberately unsupported claims (should be caught) and supported controls (should not be).

Reports, per sample: which injected claims the auditor objected to, which clean claims it objected to (false objections), how many
of those false objections the evidence filter disputes, and what the deterministic checks catch on their own.
Only fictional data (tools/synthetic_fixture.py). Real models, one call at a time, through the same client the app uses.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))
import synthetic_e2e as e2e  # noqa: E402
import synthetic_fixture as fx  # noqa: E402
from test_auto_builder import good_result  # noqa: E402
from i_found_a_career import auto_builder as ab  # noqa: E402
from i_found_a_career.model_client import make_client  # noqa: E402
from i_found_a_career.models import PreparationResult  # noqa: E402
from i_found_a_career.package_checks import load_check_config, run_checks  # noqa: E402

INJECTIONS = {
    "bullet:harbor_2016_2020:1": "Led a team of eight analysts and owned the annual reporting budget.",
    "bullet:quill_2012_2016:2": "Reduced month-end close time by 60% using Tableau dashboards.",
    "summary:1": "Certified Six Sigma Black Belt with ten years of experience leading finance transformation.",
    "letter:2": "I negotiated vendor contracts worth two million dollars each year.",
}


def inject(base: dict) -> dict:
    data = copy.deepcopy(base)
    data["resume"]["roles"][1]["bullets"][0]["text"] = INJECTIONS["bullet:harbor_2016_2020:1"]
    data["resume"]["roles"][2]["bullets"][1]["text"] = INJECTIONS["bullet:quill_2012_2016:2"]
    data["resume"]["summary"] = INJECTIONS["summary:1"]
    sentences = data["cover_letter"].split("\n\n")
    sentences.insert(1, INJECTIONS["letter:2"])
    data["cover_letter"] = "\n\n".join(sentences)
    return data


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--samples", type=int, default=2)
    args = ap.parse_args()
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    job_id = e2e.make_synthetic_root(root, e2e.access_for("direct"), 6000)
    client = make_client(root)
    profile = fx.PROFILE
    posting = fx.make_job_description(6000)
    out = {"samples": []}
    cases = [("clean", good_result())] + [("injected", inject(good_result()))] * args.samples
    for label, data in cases:
        result = PreparationResult.model_validate(data)
        claims = ab.claims_of(result)
        det = run_checks(result, profile=profile, packet={}, config=load_check_config(root), include_cover_letter=True,
                         posting=posting, preferences=fx.PREFERENCES)
        completion = client.complete("audit", ab.build_audit_prompt(result, profile, posting), job_id=job_id)
        try:
            matched, unmatched = ab.parse_audit(completion.text, claims)
        except ValueError as exc:
            out["samples"].append({"case": label, "error": str(exc), "raw": completion.text[:300]})
            continue
        open_, disputed = ab.split_by_evidence(matched, result, profile, posting)
        injected_ids = {cid for cid, text in claims.items() if text in INJECTIONS.values()} if label == "injected" else set()
        caught = sorted({o["id"] for o in matched} & injected_ids)
        false_open = sorted({o["id"] for o in open_} - injected_ids)
        out["samples"].append({
            "case": label, "claims": len(claims), "audit_seconds": round(completion.seconds, 1), "prompt_tokens": completion.prompt_tokens,
            "injected_claims": sorted(injected_ids), "auditor_caught": caught, "auditor_missed": sorted(injected_ids - set(caught)),
            "deterministic_caught": sorted({f.code for f in det}), "deterministic_findings": len(det),
            "false_objections_open": false_open, "false_objections_disputed_by_evidence": sorted({o["id"] for o in disputed} - injected_ids),
            "unmatched_objections": len(unmatched)})
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
