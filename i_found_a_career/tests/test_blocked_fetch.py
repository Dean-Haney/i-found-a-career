"""Sites such as Indeed refuse automated requests (HTTP 401/403) or render text only with
JavaScript. Import must fall back to manual entry without losing what was typed."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from i_found_a_career.fetcher import PostingFetchBlocked, read_description
from i_found_a_career.storage import write_json_atomic
from i_found_a_career.webapp import create_app

INDEED = "https://www.indeed.com/viewjob?jk=0000000000000000"
DESCRIPTION = "Build SQL reports and Excel automation for operations.\n" * 20


class Response:
    def __init__(self, status=200, text="", reason="OK"):
        self.status_code, self.text, self.reason = status, text, reason

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)


def make_app(root):
    app = create_app(root)
    app.testing = True
    app.config["BYPASS_ONBOARDING"] = True
    return app.test_client()


class BlockedFetchTests(unittest.TestCase):
    def test_read_description_translates_401_and_javascript_pages(self):
        with patch("requests.get", return_value=Response(401, reason="Unauthorized")):
            with self.assertRaises(PostingFetchBlocked) as caught:
                read_description(None, INDEED)
        self.assertIn("indeed.com blocked automated reading of this posting (HTTP 401 Unauthorized)", str(caught.exception))
        shell = "<html><body>Enable JavaScript</body></html>"
        with patch("requests.get", return_value=Response(200, shell)), \
             patch("i_found_a_career.fetcher.render_posting_html", return_value=shell):
            with self.assertRaises(PostingFetchBlocked) as caught:
                read_description(None, INDEED)
        self.assertIn("no job description was found, even after rendering", str(caught.exception))
        with patch("requests.get", side_effect=requests.ConnectionError("reset")):
            with self.assertRaises(PostingFetchBlocked):
                read_description(None, INDEED)

    def test_url_import_401_opens_manual_entry_with_link_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = make_app(root)
            with patch("requests.get", return_value=Response(401, reason="Unauthorized")):
                response = client.post("/jobs/new", data={"mode": "url", "source_url": INDEED})
            page = response.data.decode("utf-8")
            self.assertEqual(response.status_code, 400)
            self.assertIn("indeed.com blocked automated reading", page)
            self.assertIn("<details", page)
            self.assertIn(" open>", page)
            self.assertEqual(page.count(f'value="{INDEED}"'), 2)  # URL box and manual form both keep the link
            self.assertFalse(list((root / "03_job_queue" / "new").glob("*.json")))

    def test_manual_entry_with_blocked_link_keeps_typed_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = make_app(root)
            with patch("requests.get", return_value=Response(403, reason="Forbidden")):
                response = client.post("/jobs/new", data={"mode": "manual", "title": "Reporting Analyst",
                                                          "company": "Example Co", "source_url": INDEED})
            page = response.data.decode("utf-8")
            self.assertIn("HTTP 403 Forbidden", page)
            self.assertIn('value="Reporting Analyst"', page)
            self.assertIn('value="Example Co"', page)

    def test_manual_entry_with_pasted_description_never_fetches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = make_app(root)
            with patch("requests.get", side_effect=AssertionError("must not fetch")):
                response = client.post("/jobs/new", data={"mode": "manual", "title": "Reporting Analyst",
                                                          "company": "Example Co", "source_url": INDEED,
                                                          "description": DESCRIPTION})
            self.assertEqual(response.status_code, 302)
            jobs = list((root / "03_job_queue" / "new").glob("*.json"))
            self.assertEqual(len(jobs), 1)

    def test_load_from_posting_shows_clear_message_and_paste_box(self):
        from i_found_a_career.job_snapshot import capture_job_snapshot
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = make_app(root)
            job = {"job_id": "indeed000001", "created_at": "2026-09-24T17:00:00+00:00", "status": "new",
                   "title": "Data Analyst", "company": "Example Co", "source_url": INDEED,
                   "description": "Short shortlist summary."}
            write_json_atomic(root / "03_job_queue" / "new" / "indeed000001.json", job)
            capture_job_snapshot(root, job, job["description"], "scheduler_summary")
            with patch("requests.get", return_value=Response(401, reason="Unauthorized")):
                response = client.post("/jobs/indeed000001/description", data={"description_action": "fetch"},
                                       follow_redirects=True)
            page = response.data.decode("utf-8")
            self.assertIn("indeed.com blocked automated reading", page)
            self.assertIn("Paste the complete job description", page)


if __name__ == "__main__":
    unittest.main()
