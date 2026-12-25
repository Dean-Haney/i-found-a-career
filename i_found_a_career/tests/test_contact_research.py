import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career.cli import initialize
from i_found_a_career.contact_research import research_job_contacts
from i_found_a_career.job_snapshot import capture_job_snapshot


class ContactResearchTests(unittest.TestCase):
    def job(self):
        return {"job_id": "job1", "company": "AppleOne", "title": "Analyst", "requisition": "R-1",
                "source_url": "https://example.test/job", "description": "SQL analyst"}

    def setup_root(self, directory):
        root = Path(directory)
        initialize(root)
        job = self.job()
        capture_job_snapshot(root, job, job["description"], "scheduler_payload")
        return root, job

    @patch("i_found_a_career.contact_research._search", return_value=[])
    @patch("i_found_a_career.contact_research._page_text")
    def test_appleone_name_and_phone_are_one_contact(self, page, search):
        page.return_value = "AppleOne Representative Contact Info\nAccount Executive:\nPat Example\nBranch Phone:\n(949) 555-0186\nLocation: Riverton, CA"
        with tempfile.TemporaryDirectory() as directory:
            root, job = self.setup_root(directory)
            packet = research_job_contacts(root, job)
            self.assertEqual(packet["contact_status"], "found")
            self.assertEqual(len(packet["contacts"]), 1)
            self.assertEqual(packet["contacts"][0]["name"], "Pat Example")
            self.assertEqual(packet["contacts"][0]["phone"], "(949) 555-0186")

    @patch("i_found_a_career.contact_research._search", side_effect=RuntimeError("blocked"))
    @patch("i_found_a_career.contact_research._page_text", side_effect=RuntimeError("blocked"))
    def test_network_failure_is_recorded_and_does_not_raise(self, page, search):
        with tempfile.TemporaryDirectory() as directory:
            root, job = self.setup_root(directory)
            packet = research_job_contacts(root, job)
            self.assertEqual(packet["contact_status"], "research_incomplete")
            self.assertTrue(packet["contact_research"]["errors"])

    @patch("i_found_a_career.contact_research._search", return_value=[])
    @patch("i_found_a_career.contact_research._page_text", return_value="No public recruiting contact here.")
    def test_no_contact_is_cached_as_not_found(self, page, search):
        with tempfile.TemporaryDirectory() as directory:
            root, job = self.setup_root(directory)
            first = research_job_contacts(root, job)
            second = research_job_contacts(root, job)
            self.assertEqual(first["contact_status"], "not_found")
            self.assertEqual(second["contact_status"], "not_found")
            self.assertEqual(page.call_count, 1)

    @patch("i_found_a_career.contact_research._search", return_value=["https://kahanabeach.com/contact"])
    @patch("i_found_a_career.contact_research._page_text")
    def test_similar_name_wrong_domain_phone_is_rejected(self, page, search):
        page.side_effect = [
            "No recruiting contact on original posting.",
            "Kahana recruiting careers hiring contact (808) 555-0123",
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initialize(root)
            job = {"job_id": "job1", "company": "Kahana & Feld", "title": "Analyst", "requisition": "R-1",
                   "source_url": "https://jobs.example.test/job", "description": "SQL analyst"}
            capture_job_snapshot(root, job, job["description"], "scheduler_payload")
            packet = research_job_contacts(root, job)
            self.assertEqual(packet["contact_status"], "not_found")
            self.assertEqual(packet["contacts"], [])

    @patch("i_found_a_career.contact_research._search", return_value=[])
    @patch("i_found_a_career.contact_research._page_text")
    def test_cross_company_email_is_rejected(self, page, search):
        page.return_value = "Sprocket recruiting contact\nTalent Acquisition\njordan@example.com"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initialize(root)
            job = {"job_id": "job1", "company": "Sprocket", "title": "Analyst", "requisition": "R-1",
                   "source_url": "https://example.test/job", "description": "SQL analyst"}
            capture_job_snapshot(root, job, job["description"], "scheduler_payload")
            packet = research_job_contacts(root, job)
            self.assertEqual(packet["contact_status"], "not_found")
            self.assertEqual(packet["contacts"], [])


if __name__ == "__main__":
    unittest.main()
