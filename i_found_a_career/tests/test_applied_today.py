"""The "X today" line under the Applied total: Pacific calendar day of the recorded Mark Applied time."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career import webapp
from i_found_a_career.cli import initialize
from i_found_a_career.storage import application_folder_name, pacific_date, write_json_atomic

# Frozen "now": 2026-12-24 07:30 UTC is still 2026-12-23 23:30 Pacific.
TODAY = "2026-12-23"


def frozen(value=None):
    return pacific_date("2026-12-24T07:30:00+00:00" if value is None else value)


class AppliedTodayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        self.app = webapp.create_app(self.root)
        self.app.testing = True
        self.app.config["BYPASS_ONBOARDING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, job_id, submitted_at=None, submitted=True, built=False, company=None):
        job = {"job_id": job_id, "title": "Analyst", "company": company or f"Co {job_id}", "status": "apply", "created_at": "2026-12-01T12:00:00+00:00",
               "decision_at": "2026-12-01T12:00:00+00:00", "source_url": f"https://example.test/{job_id}", "description": "SQL"}
        write_json_atomic(self.root / "03_job_queue" / "apply" / f"{job_id}.json", job)
        folder = self.root / "APPLIED" / application_folder_name(job)
        folder.mkdir(parents=True, exist_ok=True)
        status = {"job_id": job_id, "submitted": submitted, "prepared_at": "2026-12-23T18:00:00+00:00"}
        if submitted_at:
            status["submitted_at"] = submitted_at
        write_json_atomic(folder / "application_status.json", status)
        if built:
            write_json_atomic(folder / "preparation_result.json", {})

    def counts(self):
        with patch.object(webapp, "pacific_date", frozen):
            counts = self.client.get("/api/summary").get_json()["counts"]
        return counts["Applied"], counts["AppliedToday"]

    def test_pacific_day_boundaries(self):
        self.add("a", "2026-12-23T08:00:00+00:00")     # 00:00 Pacific today
        self.add("b", "2026-12-24T07:59:00+00:00")     # 23:59 Pacific today, already tomorrow in UTC
        self.add("c", "2026-12-23T07:59:00+00:00")     # 23:59 Pacific yesterday, already today in UTC
        self.add("d", "2026-12-24T08:00:00+00:00")     # tomorrow Pacific
        self.assertEqual(self.counts(), (4, 2))

    def test_missing_time_and_unsubmitted_packages_are_not_today(self):
        self.add("a")                                                  # applied, no time: total only
        self.add("b", submitted=False, built=True)                     # built today, never marked applied
        self.assertEqual(self.counts(), (1, 0))

    def test_two_records_for_one_application_count_once(self):
        # the same posting saved under two links: one requisition, so one APPLIED folder and one Mark Applied record
        for job_id in ("a1", "a2"):
            job = {"job_id": job_id, "requisition": "R-1", "title": "Analyst", "company": "Same Co", "status": "apply",
                   "created_at": "2026-12-01T12:00:00+00:00", "decision_at": "2026-12-01T12:00:00+00:00",
                   "source_url": f"https://example.test/{job_id}", "description": "SQL"}
            write_json_atomic(self.root / "03_job_queue" / "apply" / f"{job_id}.json", job)
        folder = self.root / "APPLIED" / application_folder_name(job)
        folder.mkdir(parents=True)
        write_json_atomic(folder / "application_status.json", {"submitted": True, "submitted_at": "2026-12-23T20:00:00+00:00"})
        self.assertEqual(self.counts(), (2, 1))          # the existing total is unchanged by this feature

    def test_mark_applied_shows_on_both_cards_and_zero_is_shown(self):
        card = lambda url: re.search(r"<strong>(\d+)</strong><span>Applied</span><small>(\d+) today</small>",
                                     self.client.get(url).get_data(as_text=True)).groups()
        self.assertEqual(card("/"), ("0", "0"))
        job = {"job_id": "n1", "title": "Analyst", "company": "New Co", "created_at": "2026-12-01T12:00:00+00:00",
               "source_url": "https://example.test/n1", "description": "SQL"}
        write_json_atomic(self.root / "03_job_queue" / "new" / "n1.json", job)
        self.client.post("/jobs/n1/mark-applied")
        self.assertEqual(card("/"), ("1", "1"))
        self.assertEqual(card("/overview"), ("1", "1"))


if __name__ == "__main__":
    unittest.main()
