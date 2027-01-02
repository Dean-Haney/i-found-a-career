import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from i_found_a_career.cli import initialize
from i_found_a_career.machine_interface import handle
from i_found_a_career.storage import read_json, write_json_atomic

REPO = Path(__file__).resolve().parents[1]
DESCRIPTION = ("Responsibilities\nBuild reliable reports and analyze product data for stakeholders.\n"
               "Requirements\nStrong analytical communication and Excel skills.\n") * 8
SCORE = {"score": 90, "recommendation": "APPLY_FIRST", "strengths": ["Excel reporting"], "gaps": [], "risks": [],
         "rationale": "Direct factual match."}
PREPARATION = {
    "match": SCORE,
    "resume": {"headline": "DATA ANALYST", "summary": "Analyst with reporting experience.", "competencies": ["Excel"],
               "roles": [{"experience_id": "role_01",
                          "bullets": [{"text": "Built weekly Excel reports.", "source_fact_ids": ["fact_01"]}]}]},
    "interview_opening": "I build reliable reports.", "interview_points": ["Weekly reporting"],
    "interview_questions": ["What reporting cadence do you use?"], "follow_up_script": "Hello, I applied.",
    "cover_letter": "",
}


def request(action, job_id=None, dry_run=False, **payload):
    return {"protocol": 1, "action": action, "job_id": job_id, "dry_run": dry_run, "payload": payload}


class MachineInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        write_json_atomic(self.root / "00_profile/verified_experience.json", {
            "identity": {"name": "Example User", "location": "Portland, OR", "phone": "555-0100", "email": "user@example.test"},
            "education": [], "service": [], "skills": ["Excel"],
            "experience": [{"id": "role_01", "employer": "Example Co", "location": "Remote", "title": "Analyst",
                            "dates": "2022-Present", "facts": [{"id": "fact_01", "text": "Built weekly Excel reports."}]}]})
        write_json_atomic(self.root / "00_profile/work_preferences.json", {"target_roles": ["Data Analyst"]})
        (self.root / "01_baseline_resume/master.docx").write_bytes(b"baseline resume placeholder")
        write_json_atomic(self.root / "config/agent_config.json", {"baseline_resume": "01_baseline_resume/master.docx"})
        (self.root / "config/pre_application_scoring_rubric.txt").write_text("TEST RUBRIC", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def shortlist(self, **job_extra):
        job = {"title": "Data Analyst", "company": "Acme", "source_url": "https://example.test/jobs/1",
               "description": DESCRIPTION, **job_extra}
        write_json_atomic(self.root / "09_job_inbox/incoming/2026-10-03_morning_shortlist.json",
                          {"schema_version": 1, "run_date": "2026-10-03", "generated_at": "2026-10-03T08:00:00-07:00", "jobs": [job]})

    def ingest_one(self) -> str:
        self.shortlist()
        reply = handle(request("ingest"), self.root)
        self.assertEqual(reply["status"], "done", reply)
        self.assertEqual(len(reply["result"]["job_ids"]), 1)
        job_id = reply["result"]["job_ids"][0]
        # The inbox carries discovery summaries; scoring/preparation require employer evidence.
        from i_found_a_career.job_snapshot import enrich_job_snapshot
        job = read_json(self.root / "03_job_queue/new" / f"{job_id}.json")
        enrich_job_snapshot(self.root, job, DESCRIPTION, "posting_source")
        return job_id

    def test_health_is_read_only_and_reports_missing_pieces(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        reply = handle(request("health"), self.root)
        self.assertEqual(reply["status"], "done")
        self.assertTrue(reply["result"]["healthy"])
        self.assertTrue(reply["result"]["profile_ready"])
        self.assertEqual(before, sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")))
        (self.root / "config/pre_application_scoring_rubric.txt").unlink()
        reply = handle(request("health"), self.root)
        self.assertFalse(reply["result"]["healthy"])
        self.assertIn("config/pre_application_scoring_rubric.txt", reply["result"]["missing"])

    def test_ingest_reports_new_job_ids_and_is_repeatable(self):
        job_id = self.ingest_one()
        self.assertTrue((self.root / "03_job_queue/new" / f"{job_id}.json").exists())
        again = handle(request("ingest"), self.root)
        self.assertEqual(again["result"]["job_ids"], [])

    def test_score_asks_for_ai_then_validates_and_saves_the_answer(self):
        job_id = self.ingest_one()
        ask = handle(request("score", job_id), self.root)
        self.assertEqual(ask["status"], "needs_ai")
        self.assertEqual(ask["ai_request"]["purpose"], "score")
        self.assertIn("TEST RUBRIC", ask["ai_request"]["prompt"])
        self.assertEqual(ask["cost_usd"], 0.0)
        done = handle(request("score", job_id, ai_response=json.dumps(SCORE)), self.root)
        self.assertEqual((done["status"], done["result"]["score"], done["result"]["recommendation"]), ("done", 90, "APPLY_FIRST"))
        self.assertEqual(read_json(self.root / "03_job_queue/new" / f"{job_id}.json")["pre_application_match"]["score"], 90)
        again = handle(request("score", job_id), self.root)  # already scored: preserved, never rescored
        self.assertEqual((again["status"], again["result"]["preserved"]), ("done", True))

    def test_score_rejects_an_answer_that_breaks_the_rubric(self):
        job_id = self.ingest_one()
        bad = handle(request("score", job_id, ai_response=json.dumps(dict(SCORE, score=50))), self.root)
        self.assertEqual(bad["status"], "failed")
        self.assertIn("requires PASS", bad["error"])
        garbage = handle(request("score", job_id, ai_response="not json"), self.root)
        self.assertEqual(garbage["status"], "failed")

    def test_prescored_summary_requires_employer_evidence_without_erasing_score(self):
        self.shortlist(pre_application_match=SCORE)
        job_id = handle(request("ingest"), self.root)["result"]["job_ids"][0]
        reply = handle(request("score", job_id), self.root)
        self.assertEqual(reply["status"], "failed")
        self.assertIn("full job description", reply["error"])
        self.assertEqual(read_json(self.root / "03_job_queue/new" / f"{job_id}.json")["pre_application_match"], SCORE)

    def test_prepare_asks_for_ai_then_builds_the_package_and_is_idempotent(self):
        job_id = self.ingest_one()
        ask = handle(request("prepare", job_id), self.root)
        self.assertEqual(ask["status"], "needs_ai")
        self.assertIn("fact_01", ask["ai_request"]["prompt"])
        done = handle(request("prepare", job_id, ai_response=json.dumps(PREPARATION)), self.root)
        self.assertEqual(done["status"], "done", done)
        folder = Path(done["result"]["application_folder"])
        self.assertTrue((folder / "preparation_result.json").exists())
        self.assertTrue((folder / "DRAFT_REQUIRES_HUMAN_REVIEW.txt").exists())
        self.assertFalse(read_json(folder / "application_status.json")["submitted"])
        repeat = handle(request("prepare", job_id), self.root)
        self.assertTrue(repeat["result"]["already_prepared"])

    def test_prepare_rejects_invented_fact_ids(self):
        job_id = self.ingest_one()
        handle(request("prepare", job_id), self.root)
        invented = json.loads(json.dumps(PREPARATION))
        invented["resume"]["roles"][0]["bullets"][0]["source_fact_ids"] = ["fact_999"]
        bad = handle(request("prepare", job_id, ai_response=json.dumps(invented)), self.root)
        self.assertEqual(bad["status"], "failed")
        self.assertIn("unknown or cross-role", bad["error"])

    def test_release_and_outcome_record_a_dry_run_without_submitting(self):
        job_id = self.ingest_one()
        handle(request("prepare", job_id), self.root)
        handle(request("prepare", job_id, ai_response=json.dumps(PREPARATION)), self.root)
        released = handle(request("release_application", job_id, dry_run=True), self.root)
        self.assertEqual((released["status"], released["result"]["submitted"], released["result"]["status"]),
                         ("done", False, "DRY_RUN_NOT_SUBMITTED"))
        outcome = handle(request("record_outcome", job_id, dry_run=True), self.root)
        saved = read_json(Path(outcome["result"]["outcome_file"]))
        self.assertEqual((saved["status"], saved["dry_run"], saved["submitted"], saved["contacted"]),
                         ("DRY_RUN_NOT_SUBMITTED", True, False, False))
        live = handle(request("record_outcome", job_id, dry_run=False), self.root)
        self.assertEqual(live["result"]["status"], "APPROVED_FOR_MANUAL_SUBMISSION")

    def test_release_fails_when_nothing_was_prepared(self):
        job_id = self.ingest_one()
        self.assertEqual(handle(request("release_application", job_id), self.root)["status"], "failed")

    def test_bad_requests_fail_cleanly(self):
        self.assertEqual(handle(request("nonsense"), self.root)["status"], "failed")
        self.assertEqual(handle({"protocol": 2, "action": "health"}, self.root)["status"], "failed")
        for action in ("score", "prepare", "release_application", "record_outcome"):
            self.assertEqual(handle(request(action, "nope"), self.root)["status"], "failed")

    def test_command_line_speaks_pure_json(self):
        job_id = self.ingest_one()
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        done = subprocess.run([sys.executable, "-m", "i_found_a_career.machine_interface", "--root", str(self.root)],
                              input=json.dumps(request("score", job_id)), capture_output=True, text=True, cwd=str(REPO), env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["status"], "needs_ai")

    def test_module_never_calls_an_ai_provider_or_the_network(self):
        source = (REPO / "i_found_a_career" / "machine_interface.py").read_text(encoding="utf-8")
        for banned in ("openai", "anthropic", "requests", "urllib", "playwright", "socket"):
            self.assertNotIn(f"import {banned}", source)


if __name__ == "__main__":
    unittest.main()
