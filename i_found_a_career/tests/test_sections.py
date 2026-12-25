import tempfile
import unittest
from pathlib import Path

from i_found_a_career import sections
from i_found_a_career.storage import write_json_atomic
from i_found_a_career.webapp import create_app


def job(job_id, company, url, found="2026-01-02T18:00:00+00:00"):
    return {"job_id": job_id, "title": "Analyst " + job_id, "company": company, "source_url": url, "first_seen": found, "location": "Riverton, CA"}


class SectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        app = create_app(self.root)
        app.config["BYPASS_ONBOARDING"] = True
        app.testing = True
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, state, record):
        write_json_atomic(self.root / "03_job_queue" / state / (record["job_id"] + ".json"), record)

    def package(self, folder, submitted):
        path = self.root / "APPLIED" / folder
        path.mkdir(parents=True)
        write_json_atomic(path / "job_metadata.json", {"title": "Role " + folder, "company": "Acme"})
        write_json_atomic(path / "application_status.json", {"submitted": submitted, "submitted_at": "2026-01-03T18:00:00+00:00" if submitted else ""})
        (path / "interview_brief.md").write_text("brief", encoding="utf-8")

    def page(self, name):
        response = self.client.get("/section/" + name)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_government_postings_are_recognised_and_listed_first(self):
        self.assertTrue(sections.is_government(job("a", "X", "https://www.governmentjobs.com/careers/oc/1")))
        self.assertTrue(sections.is_government(job("b", "County of Sample", "https://example.com/1")))
        self.assertFalse(sections.is_government(job("c", "Acme", "https://www.indeed.com/1")))
        self.assertFalse(sections.is_government(job("d", "Acme", "https://notusajobs.gov.example.com/1")))
        self.add("new", job("private", "Acme", "https://www.indeed.com/1", "2026-01-02T19:00:00+00:00"))
        self.add("new", job("public", "City of Riverton", "https://example.org/2"))
        html = self.page("shortlist")
        self.assertLess(html.index("Analyst public"), html.index("Analyst private"))

    def test_date_comes_before_government_priority(self):
        self.add("new", job("oldgov", "City of Riverton", "https://example.org/1", "2026-01-01T18:00:00+00:00"))
        self.add("new", job("newpriv", "Acme", "", "2026-01-02T18:00:00+00:00"))
        self.add("reconsider", job("newgov", "County of Sample", "", "2026-01-02T17:00:00+00:00"))
        self.add("saved", job("savedoldgov", "City of Riverton", "", "2026-01-01T18:00:00+00:00"))
        self.add("saved", job("savednewpriv", "Acme", "", "2026-01-02T18:00:00+00:00"))
        html = self.page("shortlist")
        order = [html.index(text) for text in ("January 2, 2026", "Analyst newgov", "Analyst newpriv", "January 1, 2026", "Analyst oldgov")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("Still waiting", html)
        saved = self.page("saved")
        self.assertLess(saved.index("Analyst savednewpriv"), saved.index("Analyst savedoldgov"))

    def test_date_headings_say_today_and_yesterday(self):
        jobs = [{"found_event_date": d, "company": "Acme"} for d in ("2026-01-02", "", "2026-01-03", "2025-12-30")]
        self.assertEqual([h for h, _ in sections.by_date(jobs, today="2026-01-03")],
                         ["January 3, 2026 — Today", "January 2, 2026 — Yesterday", "December 30, 2025", "Date not recorded"])

    def test_mixed_job_portals_are_judged_by_the_employer(self):
        for url in ("https://www.caljobs.ca.gov/jobs/1", "https://www.careeronestop.org/jobs/2"):
            self.assertFalse(sections.is_government(job("p", "Acme Staffing", url)), url)
            self.assertTrue(sections.is_government(job("g", "Riverton Ranch Water District", url)), url)

    def test_each_section_shows_only_its_own_records(self):
        self.add("new", job("fresh", "Acme", ""))
        self.add("saved", job("kept", "Acme", ""))
        self.package("2026-01-03_sent", True)
        self.package("2026-01-04_draft", False)
        self.assertIn("Analyst fresh", self.page("shortlist"))
        self.assertNotIn("Analyst kept", self.page("shortlist"))
        self.assertIn("Analyst kept", self.page("saved"))
        self.assertIn("2026-01-04_draft", self.page("applications"))
        self.assertIn("Role 2026-01-03_sent", self.page("follow-ups"))
        self.assertNotIn("Role 2026-01-04_draft", self.page("follow-ups"))
        self.assertIn("Interview brief", self.page("interviews"))
        self.page("documents")

    def test_empty_and_unknown_sections(self):
        for key, _ in sections.SECTIONS:
            self.page(key)
        self.assertEqual(self.client.get("/section/nope").status_code, 404)

    def test_package_download_is_limited_to_package_folders(self):
        self.package("2026-01-03_sent", True)
        self.assertEqual(self.client.get("/documents/package/2026-01-03_sent/interview_brief.md").data, b"brief")
        self.assertEqual(self.client.get("/documents/package/../interview_brief.md").status_code, 404)


if __name__ == "__main__":
    unittest.main()
