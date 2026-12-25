"""Sync & Refresh button: visible progress, real results, and one canonical set of counts shared with the Universe."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career.cli import initialize
from i_found_a_career.storage import write_json_atomic
from i_found_a_career.webapp import create_app

BODY = "SQL reporting and Excel automation duties for operations leaders. " * 12


class SyncButtonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        for i, state in enumerate(["new", "new", "new", "saved", "passed", "closed"]):
            write_json_atomic(self.root / "03_job_queue" / state / f"job{i}.json", {
                "job_id": f"job{i}", "title": f"Analyst {i}", "company": f"Co{i}", "status": state, "source_url": f"https://example.test/{i}",
                "description": BODY, "first_seen": "2026-12-20", "created_at": "2026-12-20T00:00:00+00:00"})
        self.app = create_app(self.root)
        self.app.testing = True
        self.app.config["BYPASS_ONBOARDING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_summary_counts_are_the_dashboards_counts(self):
        data = self.client.get("/api/summary").get_json()
        self.assertEqual(Path(data["root"]), self.root.resolve())
        self.assertEqual((data["counts"]["New"], data["counts"]["Saved"], data["counts"]["Applied"], data["counts"]["Active"]), (3, 1, 0, 3))
        page = self.client.get("/overview").get_data(as_text=True)
        self.assertIn("3 active opportunities", page)
        self.assertRegex(re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", page)), r"3 New")

    def test_the_button_shows_progress_and_says_it_does_not_start_a_search(self):
        page = self.client.get("/").get_data(as_text=True)
        for fragment in ('id="sync-form"', 'id="sync-button"', "Syncing", "aria-live", "does not start a new search", "pageshow"):
            self.assertIn(fragment, page)

    def test_refresh_reports_what_the_deadline_check_actually_did(self):
        with patch("i_found_a_career.deadline.recheck_jobs", return_value={"checked": 4, "updated": 1, "errors": 2}), \
             patch("i_found_a_career.deadline.scan_stored_jobs", return_value={"scanned": 3, "written": 0}):
            response = self.client.post("/refresh-jobs", follow_redirects=True)
        text = re.sub(r"\s+", " ", response.get_data(as_text=True))
        self.assertIn("3 stored postings read, 4 employer pages fetched (1 updated, 2 could not be read)", text)

    def test_a_failed_deadline_check_is_reported_not_hidden(self):
        with patch("i_found_a_career.deadline.scan_stored_jobs", side_effect=RuntimeError("boom")):
            response = self.client.post("/refresh-jobs", follow_redirects=True)
        self.assertIn("Deadline check did not finish", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()


class LandingPageTests(SyncButtonTests):
    """The landing page ("/") is Today's Job Shortlist with the same shared search panel as the Overview and /section/shortlist."""

    def test_landing_page_is_the_shortlist_with_the_shared_panel_and_the_same_counts(self):
        landing = self.client.get("/").get_data(as_text=True)
        shortlist = self.client.get("/section/shortlist").get_data(as_text=True)
        overview = self.client.get("/overview").get_data(as_text=True)
        for page in (landing, shortlist, overview):
            for fragment in ('id="sync-form"', 'id="sync-button"', 'id="search-status"', 'id="search-details"'):
                self.assertEqual(page.count(fragment), 1, fragment)
        self.assertEqual(landing, shortlist)                              # one page, two addresses
        self.assertIn("Today&#39;s Job Shortlist", landing)
        self.assertIn('href="/overview"', landing)
        text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", landing))
        self.assertRegex(text, r"3 New")
        self.assertRegex(re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", overview)), r"3 New")
