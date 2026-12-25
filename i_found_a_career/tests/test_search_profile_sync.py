"""Scheduled-search synchronization: versioned canonical profile, evening handoff files."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career.cli import initialize
from i_found_a_career.inbox import expected_search_profile_version, process_inbox, search_profile_warning
from i_found_a_career.storage import read_json, write_json_atomic
from i_found_a_career.webapp import _reconcile_today_drive_handoff, create_app

ROOT = Path(__file__).resolve().parents[1]


def shortlist(path, version=None, url="https://example.test/jobs/1", producer="chatgpt_evening_job_shortlist_google_drive"):
    data = {"schema_version": 1, "run_date": "2026-09-24", "generated_at": "2026-09-24T19:00:00-07:00",
            "producer": producer, "jobs": [{"title": "Data Analyst", "company": "Example", "source_url": url,
                                            "description": "SQL reporting " * 50}]}
    if version is not None:
        data["search_profile_version"] = version
    write_json_atomic(path, data)


class VersionCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        (self.root / "02_search_profiles").mkdir(exist_ok=True)
        (self.root / "02_search_profiles" / "CAREER_SEARCH_PROFILE.md").write_text(
            "search_profile_version: CAREER_SEARCH_PROFILE_V2\n# body\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_matching_version_imports_without_warning(self):
        shortlist(self.root / "09_job_inbox/incoming/2026-09-24_evening_shortlist.json", "CAREER_SEARCH_PROFILE_V2")
        result = process_inbox(self.root)
        self.assertEqual(result["added"], 1)
        self.assertEqual(expected_search_profile_version(self.root), "CAREER_SEARCH_PROFILE_V2")
        self.assertEqual(search_profile_warning(self.root), "")
        job = read_json(next((self.root / "03_job_queue/new").glob("*.json")))
        self.assertEqual(job["search_profile_version"], "CAREER_SEARCH_PROFILE_V2")
        self.assertEqual(job["discovered_by"], "chatgpt_evening_job_shortlist_google_drive")

    def test_missing_or_old_version_warns_but_still_imports(self):
        shortlist(self.root / "09_job_inbox/incoming/2026-09-24_morning_shortlist.json", None,
                  producer="chatgpt_morning_job_shortlist_google_drive")
        result = process_inbox(self.root)
        self.assertEqual(result["added"], 1)
        warning = search_profile_warning(self.root)
        self.assertIn("SEARCH PROFILE OUT OF DATE", warning)
        self.assertIn("no search_profile_version", warning)
        app = create_app(self.root)
        app.testing = True
        app.config["BYPASS_ONBOARDING"] = True
        self.assertIn(b"SEARCH PROFILE OUT OF DATE", app.test_client().get("/").data)

        shortlist(self.root / "09_job_inbox/incoming/2026-09-24_evening_shortlist.json", "CAREER_SEARCH_PROFILE_V1",
                  url="https://example.test/jobs/2")
        process_inbox(self.root)
        self.assertIn("produced with CAREER_SEARCH_PROFILE_V1; expected CAREER_SEARCH_PROFILE_V2", search_profile_warning(self.root))

        shortlist(self.root / "09_job_inbox/incoming/2026-09-25_morning_shortlist.json", "CAREER_SEARCH_PROFILE_V2",
                  url="https://example.test/jobs/3")
        process_inbox(self.root)
        self.assertEqual(search_profile_warning(self.root), "")  # clears once a current file arrives

    def test_no_canonical_profile_means_no_warning(self):
        (self.root / "02_search_profiles" / "CAREER_SEARCH_PROFILE.md").unlink()
        shortlist(self.root / "09_job_inbox/incoming/2026-09-24_morning_shortlist.json", None)
        process_inbox(self.root)
        self.assertEqual(search_profile_warning(self.root), "")


class EveningReconcileTests(unittest.TestCase):
    def test_todays_evening_handoff_is_reconciled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initialize(root)
            drive = root / "drive_inbox"
            drive.mkdir()
            from i_found_a_career.storage import pacific_date
            today = pacific_date()
            shortlist(drive / f"{today}_evening_shortlist.json", "CAREER_SEARCH_PROFILE_V2")
            with patch.dict(os.environ, {"IFAC_GOOGLE_DRIVE_INBOX": str(drive)}):
                status = _reconcile_today_drive_handoff(root)
            self.assertTrue(status["handoff_found"])
            self.assertEqual((status["handoff_jobs"], status["missing"]), (1, 1))
            self.assertTrue((root / "09_job_inbox/incoming" / f"{today}_evening_shortlist.json").exists())


class RepeatReportTests(unittest.TestCase):
    """A handoff of jobs the app already holds must be reported as repeats, not as fresh discovery."""

    def test_repeats_are_counted_by_how_the_app_holds_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initialize(root)
            from i_found_a_career.storage import pacific_date
            today = pacific_date()
            incoming = root / "09_job_inbox" / "incoming"
            shortlist(incoming / "2026-09-01_morning_shortlist.json", "V", url="https://example.test/jobs/closed")
            shortlist(incoming / "2026-09-02_morning_shortlist.json", "V", url="https://example.test/jobs/open")
            process_inbox(root)
            closed = next(p for p in (root / "03_job_queue/new").glob("*.json") if read_json(p)["source_url"].endswith("/closed"))
            closed.rename(root / "03_job_queue/closed" / closed.name)
            drive = root / "drive_inbox"
            drive.mkdir()
            data = {"schema_version": 1, "run_date": today, "generated_at": f"{today}T08:00:00-08:00",
                    "producer": "chatgpt_morning_job_shortlist_google_drive",
                    "jobs": [{"title": "Data Analyst", "company": "Example", "source_url": f"https://example.test/jobs/{name}",
                              "description": "SQL reporting " * 50} for name in ("closed", "open")]}
            write_json_atomic(drive / f"{today}_morning_shortlist.json", data)
            with patch.dict(os.environ, {"IFAC_GOOGLE_DRIVE_INBOX": str(drive)}):
                status = _reconcile_today_drive_handoff(root)
            self.assertEqual(status["missing"], 0)
            self.assertEqual(status["already_known"], {"closed": 1, "active": 1})


if __name__ == "__main__":
    unittest.main()
