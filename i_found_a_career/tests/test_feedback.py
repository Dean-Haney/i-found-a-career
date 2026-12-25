"""Discovery feedback: the already-seen list for the morning search, the producer's report, and rechecks."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career import feedback
from i_found_a_career.cli import initialize
from i_found_a_career.inbox import process_inbox
from i_found_a_career.storage import read_json, write_json_atomic

ROOT = Path(__file__).resolve().parents[1]
BODY = "SQL reporting and Excel automation duties for operations leaders. " * 12


def envelope(name, jobs, **extra):
    data = {"schema_version": 1, "run_date": "2026-12-23", "generated_at": "2026-12-23T08:00:00-08:00",
            "producer": "chatgpt_morning_job_shortlist_google_drive", "search_profile_version": "V",
            "jobs": [{"title": t, "company": c, "source_url": u, "description": BODY, "requisition": "R1"} for t, c, u in jobs], **extra}
    return name, data


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "app"
        self.root.mkdir()
        initialize(self.root)
        self.drive = self.base / "drive" / "INBOX"
        self.drive.mkdir(parents=True)
        self.env = patch.dict(os.environ, {"IFAC_GOOGLE_DRIVE_INBOX": str(self.drive)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def put(self, name, data):
        write_json_atomic(self.root / "09_job_inbox" / "incoming" / name, data)

    def job_path(self, fragment):
        for path in (self.root / "03_job_queue").glob("*/*.json"):
            if fragment in read_json(path)["source_url"]:
                return path
        raise AssertionError(fragment)

    def move(self, fragment, state):
        path = self.job_path(fragment)
        target = self.root / "03_job_queue" / state / path.name
        job = read_json(path)
        job["status"] = state
        write_json_atomic(target, job)
        path.unlink()
        return target


class FeedbackFileTests(Base):
    def seed(self):
        self.put(*envelope("2026-12-23_morning_shortlist.json", [
            ("Data Analyst", "Alpha", "https://example.test/alpha"), ("Reporting Analyst", "Beta", "https://example.test/beta"),
            ("BI Analyst", "Gamma", "https://example.test/gamma")]))
        process_inbox(self.root)

    def test_import_writes_the_minimal_list_to_the_drive_inbox(self):
        self.seed()
        document = read_json(self.drive / feedback.FEEDBACK_NAME)
        self.assertEqual(document["job_count"], 3)
        self.assertTrue(document["generated_at"])
        entry = document["jobs"][0]
        self.assertEqual(set(entry), {"job_id", "company", "title", "requisition", "url", "first_seen", "last_seen", "times_seen",
                                      "workflow_status", "queue_folder", "user_decision", "user_decision_at", "availability"})
        self.assertNotIn("description", json.dumps(document))      # no posting text, résumé facts or contact details
        self.assertNotIn(".tmp", [p.suffix for p in self.drive.iterdir()])

    def test_user_decisions_are_workflow_status_and_never_availability(self):
        self.seed()
        self.move("beta", "passed")
        self.move("gamma", "closed")
        feedback.write(self.root)
        entries = {e["company"]: e for e in read_json(self.drive / feedback.FEEDBACK_NAME)["jobs"]}
        self.assertEqual((entries["Beta"]["workflow_status"], entries["Beta"]["user_decision"]), ("passed", True))
        self.assertEqual((entries["Gamma"]["workflow_status"], entries["Gamma"]["user_decision"]), ("closed", True))
        self.assertFalse(entries["Alpha"]["user_decision"])
        # a user's Pass / Job Closed click is not dated posting evidence
        for name in ("Beta", "Gamma"):
            self.assertNotEqual(entries[name]["availability"]["state"], "closed")
            self.assertEqual(entries[name]["availability"]["evidence_checked_at"], "")

    def test_applied_is_reported_as_applied_from_real_progress(self):
        self.seed()
        self.move("alpha", "apply")
        with patch("i_found_a_career.progress.job_progress", return_value={"badge": "Applied"}):
            feedback.write(self.root, force=True)
        entry = next(e for e in read_json(self.drive / feedback.FEEDBACK_NAME)["jobs"] if e["company"] == "Alpha")
        self.assertEqual((entry["workflow_status"], entry["queue_folder"], entry["user_decision"]), ("applied", "apply", True))

    def test_unchanged_queue_does_not_rewrite_and_a_change_does(self):
        self.seed()
        first = read_json(self.drive / feedback.FEEDBACK_NAME)["generated_at"]
        status = feedback.write(self.root)
        self.assertEqual((status["written"], status["reason"]), (False, "unchanged"))
        self.assertEqual(read_json(self.drive / feedback.FEEDBACK_NAME)["generated_at"], first)
        self.move("beta", "passed")
        status = feedback.write(self.root)
        self.assertTrue(status["written"])
        self.assertIn(read_json(self.drive / feedback.FEEDBACK_NAME)["generated_at"], feedback.logged_generations(self.root))

    def test_a_missing_drive_is_reported_not_raised(self):
        with patch.dict(os.environ, {"IFAC_GOOGLE_DRIVE_INBOX": str(self.base / "nowhere")}):
            status = feedback.write(self.root)
        self.assertFalse(status["written"])
        self.assertIn("unavailable", status["reason"])
        self.assertTrue(read_json(self.root / feedback.STATUS_PATH)["error"])

    def test_no_configured_drive_writes_nothing(self):
        with patch.dict(os.environ, {"IFAC_GOOGLE_DRIVE_INBOX": ""}):
            status = feedback.write(self.root)
        self.assertEqual((status["written"], status["reason"]), (False, "no Google Drive inbox configured"))

    def test_an_explicit_decision_in_the_app_refreshes_the_list(self):
        from i_found_a_career.webapp import create_app
        self.seed()
        app = create_app(self.root)
        app.testing = True
        app.config["BYPASS_ONBOARDING"] = True
        job_id = read_json(self.job_path("beta"))["job_id"]
        response = app.test_client().post(f"/jobs/{job_id}/decision", data={"decision": "passed"})
        self.assertLess(response.status_code, 400)
        entry = next(e for e in read_json(self.drive / feedback.FEEDBACK_NAME)["jobs"] if e["company"] == "Beta")
        self.assertEqual(entry["workflow_status"], "passed")


class ProducerReportTests(Base):
    def test_the_producer_report_is_measured_and_its_echo_checked_against_what_we_wrote(self):
        self.put(*envelope("2026-12-22_morning_shortlist.json", [("Data Analyst", "Alpha", "https://example.test/alpha")]))
        process_inbox(self.root)
        stamp = read_json(self.drive / feedback.FEEDBACK_NAME)["generated_at"]
        report = {"feedback_file_read": True, "feedback_generated_at": stamp, "sources_searched": ["Indeed", "CalCareers"],
                  "access_failures": ["USAJOBS: search page needs JavaScript"], "new_count": 1, "repeated_count": 1}
        self.put(*envelope("2026-12-23_morning_shortlist.json", [("Data Analyst", "Alpha", "https://example.test/alpha"),
                                                                 ("Fresh Role", "Delta", "https://example.test/delta")], search_report=report))
        process_inbox(self.root)
        saved = read_json(self.root / "07_agent_logs" / "latest_search_report.json")
        self.assertEqual(saved["measured"]["new_discoveries"], 1)
        self.assertEqual(saved["measured"]["known_jobs_returned_in_jobs"], 1)
        self.assertEqual(saved["feedback"]["state"], "verified")
        self.assertEqual(saved["report"]["access_failures"], ["USAJOBS: search page needs JavaScript"])

    def test_missing_unrecognized_and_unreported_feedback_are_not_passed_off_as_verified(self):
        self.put(*envelope("2026-12-22_morning_shortlist.json", [("Data Analyst", "Alpha", "https://example.test/alpha")]))
        process_inbox(self.root)
        self.assertEqual(feedback.consumption_status(self.root, None)["state"], "not_reported")
        self.assertEqual(feedback.consumption_status(self.root, {"feedback_file_read": False})["state"], "missing")
        self.assertEqual(feedback.consumption_status(self.root, {"feedback_file_read": True})["state"], "unrecognized")
        self.assertEqual(feedback.consumption_status(self.root, {"feedback_file_read": True, "feedback_generated_at": "2026-01-01T00:00:00+00:00"})["state"], "unrecognized")
        # an old-instructions file has no report at all: recorded as not reported, import still succeeds
        self.put(*envelope("2026-12-23_morning_shortlist.json", [("New", "Delta", "https://example.test/delta")]))
        result = process_inbox(self.root)
        self.assertEqual(result["added"], 1)
        saved = read_json(self.root / "07_agent_logs" / "latest_search_report.json")
        self.assertEqual((saved["report_present"], saved["feedback"]["state"]), (False, "not_reported"))

    def test_a_usajobs_api_file_does_not_overwrite_the_morning_search_report(self):
        self.put(*envelope("2026-12-23_morning_shortlist.json", [("A", "Alpha", "https://example.test/alpha")]))
        process_inbox(self.root)
        before = read_json(self.root / "07_agent_logs" / "latest_search_report.json")["source_file"]
        name, data = envelope("2026-12-23_usajobs_shortlist.json", [("B", "Beta", "https://example.test/beta")])
        data["producer"] = "usajobs_api"
        self.put(name, data)
        process_inbox(self.root)
        self.assertEqual(read_json(self.root / "07_agent_logs" / "latest_search_report.json")["source_file"], before)


class RecheckTests(Base):
    def setUp(self):
        super().setUp()
        self.put(*envelope("2026-12-22_morning_shortlist.json", [("Data Analyst", "Alpha", "https://example.test/alpha"),
                                                                 ("Reporting Analyst", "Beta", "https://example.test/beta")]))
        process_inbox(self.root)
        self.move("beta", "apply")
        self.before = {fragment: read_json(self.job_path(fragment)) for fragment in ("alpha", "beta")}

    def run_rechecks(self, items):
        self.put(*envelope("2026-12-23_morning_shortlist.json", [], rechecks=items))
        return process_inbox(self.root)

    def test_dated_closure_evidence_is_recorded_without_touching_workflow(self):
        result = self.run_rechecks([{"source_url": "https://example.test/alpha", "observed_status": "closed",
                                     "evidence": "This job is no longer accepting applications.", "checked_at": "2026-12-23"}])
        self.assertEqual((result["closure_evidence_recorded"], result["added"]), (1, 0))
        path = self.job_path("alpha")
        job = read_json(path)
        self.assertEqual(job["availability"]["kind"], "closed")
        self.assertEqual(job["availability"]["checked_at"], "2026-12-23")
        for key in ("status", "decision_at", "first_seen", "created_at"):
            self.assertEqual(job.get(key), self.before["alpha"].get(key))
        self.assertEqual(path.parent.name, "new")                    # still in the same queue folder

    def test_a_closure_without_a_quote_and_a_date_is_ignored(self):
        result = self.run_rechecks([{"source_url": "https://example.test/alpha", "observed_status": "closed"},
                                    {"source_url": "https://example.test/alpha", "observed_status": "closed", "evidence": "closed"}])
        self.assertEqual((result["closure_evidence_recorded"], result["rechecks_ignored"]), (0, 2))
        self.assertNotEqual((read_json(self.job_path("alpha")).get("availability") or {}).get("kind"), "closed")

    def test_reopening_clears_a_stored_closure_but_never_resets_the_users_status(self):
        self.run_rechecks([{"source_url": "https://example.test/beta", "observed_status": "closed",
                            "evidence": "Position closed.", "checked_at": "2026-12-22"}])
        self.run_rechecks([{"source_url": "https://example.test/beta", "observed_status": "reopened",
                            "evidence": "Apply now button is live again.", "checked_at": "2026-12-23"}])
        path = self.job_path("beta")
        job = read_json(path)
        self.assertEqual(job["availability"]["kind"], "reopened")
        self.assertEqual(job["availability"]["previous_closure"], "Position closed.")
        self.assertEqual((path.parent.name, job["status"]), ("apply", self.before["beta"]["status"]))

    def test_reopening_a_job_that_was_never_closed_is_ignored_and_unknown_urls_are_counted(self):
        result = self.run_rechecks([{"source_url": "https://example.test/alpha", "observed_status": "reopened",
                                     "evidence": "Apply now.", "checked_at": "2026-12-23"},
                                    {"source_url": "https://example.test/not-ours", "observed_status": "open"}])
        self.assertEqual((result["reopened_recorded"], result["rechecks_ignored"], result["rechecks_unmatched"]), (0, 1, 1))


@unittest.skipUnless(os.name == "nt", "the Drive sync script is PowerShell for Windows")
class DriveSyncRemovesNothingTests(unittest.TestCase):
    def test_the_sync_script_leaves_every_file_in_drive_alone(self):
        script = ROOT / "Sync-Google-Drive-Shortlist.ps1"
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            drive_root = base / "My Drive" / "I_FOUND_A_CAREER"
            inbox = drive_root / "INBOX"
            inbox.mkdir(parents=True)
            (inbox / feedback.FEEDBACK_NAME).write_text("{}", encoding="utf-8")
            (inbox / "stray_notes.txt").write_text("junk", encoding="utf-8")
            (drive_root / "other.txt").write_text("junk", encoding="utf-8")
            project = base / "app"
            project.mkdir()
            powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            completed = subprocess.run([str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                                        "-ProjectRoot", str(project), "-DriveInboxPath", str(inbox)],
                                       capture_output=True, text=True, timeout=60)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue((inbox / feedback.FEEDBACK_NAME).exists())
            self.assertTrue((inbox / "stray_notes.txt").exists())
            self.assertTrue((drive_root / "other.txt").exists())


if __name__ == "__main__":
    unittest.main()
