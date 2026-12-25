import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career.cli import initialize
from i_found_a_career.fetcher import extract_compensation
from i_found_a_career.inbox import process_inbox
from i_found_a_career.storage import read_json, write_json_atomic
from i_found_a_career.webapp import create_app

DESCRIPTION = ("Responsibilities\nBuild Tableau dashboards and SQL data sources for stakeholders.\n"
               "Requirements\nExpert Tableau and SQL.\n") * 12
MATCH = {"score": 91, "recommendation": "APPLY_FIRST", "strengths": ["Tableau and SQL overlap."],
         "gaps": ["SAP HANA not documented."], "risks": ["Four onsite days."],
         "rationale": "Strong dashboard and SQL overlap with a local hybrid arrangement."}


class FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def posting_html(description, base_salary=None):
    payload = {"@type": "JobPosting", "title": "Senior Tableau Developer",
               "hiringOrganization": {"name": "Example Staffing"}, "description": description}
    if base_salary:
        payload["baseSalary"] = base_salary
    return f'<html><head><script type="application/ld+json">{json.dumps(payload)}</script></head><body></body></html>'


class PreApplicationScoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "pre_application_scoring_rubric.txt").write_text("TEST RUBRIC MARKER", encoding="utf-8")
        write_json_atomic(self.root / "00_profile" / "work_preferences.json", {"target_hourly_when_listed": 35})
        app = create_app(self.root)
        app.testing = True
        app.config["BYPASS_ONBOARDING"] = True
        app.config["SKIP_CONTACT_RESEARCH"] = True
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def import_url(self, html, url="https://example.test/jobs/1"):
        with patch("requests.get", return_value=FakeResponse(html)):
            response = self.client.post("/jobs/new", data={"mode": "url", "source_url": url}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return read_json(next((self.root / "03_job_queue" / "new").glob("*.json"))), response

    def test_scored_morning_job_is_preserved_and_not_rescored(self):
        path = self.root / "09_job_inbox" / "incoming" / "2026-09-24_morning_shortlist.json"
        write_json_atomic(path, {"schema_version": 1, "run_date": "2026-09-24", "generated_at": "2026-09-24T08:00:00-07:00",
                                 "jobs": [{"title": "Data Analyst", "company": "Example", "source_url": "https://example.test/m/1",
                                           "description": DESCRIPTION, "pre_application_match": MATCH}]})
        process_inbox(self.root)
        job = read_json(next((self.root / "03_job_queue" / "new").glob("*.json")))
        page = self.client.get(f"/jobs/{job['job_id']}").data.decode()
        self.assertIn("<strong>91</strong>", page)
        self.assertNotIn("SCORING REQUIRED", page)
        self.assertNotIn("scoring required", self.client.get("/overview").data.decode())
        response = self.client.post(f"/jobs/{job['job_id']}/score", data={"score_json": json.dumps(dict(MATCH, score=10))})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(read_json(next((self.root / "03_job_queue" / "new").glob("*.json")))["pre_application_match"]["score"], 91)

    def test_unscored_manual_url_is_scoring_required(self):
        job, response = self.import_url(posting_html(DESCRIPTION))
        page = response.data.decode()
        self.assertIn("SCORING REQUIRED", page)
        self.assertIn(f"/jobs/{job['job_id']}/score", page)
        self.assertIn("scoring required", self.client.get("/overview").data.decode())

    def test_scoring_handoff_and_save_display_score_without_preparing(self):
        job, _ = self.import_url(posting_html(DESCRIPTION))
        prompt_page = self.client.get(f"/jobs/{job['job_id']}/score").data.decode()
        self.assertIn("TEST RUBRIC MARKER", prompt_page)
        self.assertIn("APPROVED FACTUAL PROFILE", prompt_page)
        self.assertIn("Do NOT prepare a resume", prompt_page)
        bad = self.client.post(f"/jobs/{job['job_id']}/score", data={"score_json": '{"score": 500}'})
        self.assertEqual(bad.status_code, 400)
        self.assertNotIn("pre_application_match", read_json(next((self.root / "03_job_queue" / "new").glob("*.json"))))
        saved = self.client.post(f"/jobs/{job['job_id']}/score", data={"score_json": "```json\n" + json.dumps(MATCH) + "\n```"},
                                 follow_redirects=True).data.decode()
        for text in ("<strong>91</strong>", "APPLY FIRST", "Tableau and SQL overlap.", "SAP HANA not documented.",
                     "Four onsite days.", "Strong dashboard and SQL overlap"):
            self.assertIn(text, saved)
        self.assertNotIn("SCORING REQUIRED", saved)
        stored = read_json(next((self.root / "03_job_queue" / "new").glob("*.json")))
        self.assertEqual(stored["pre_application_match"], MATCH)
        self.assertEqual(stored["pre_application_match_source"], "manual_gpt_scoring")
        self.assertEqual(stored["scoring_rubric_version"], "V1")
        self.assertNotIn("scoring_rubric_version", stored["pre_application_match"])
        packet = read_json(self.root / "03_job_queue" / "records" / job["job_id"] / "job_packet.json")
        self.assertEqual(packet["pre_application_match"], MATCH)
        self.assertFalse(list((self.root / "10_agent_tasks" / "preparation_requests").glob("*")))
        self.assertFalse(list((self.root / "APPLIED").glob("*")))

    def test_recommendation_must_match_score_thresholds(self):
        job, _ = self.import_url(posting_html(DESCRIPTION))
        response = self.client.post(f"/jobs/{job['job_id']}/score",
                                    data={"score_json": json.dumps(dict(MATCH, score=80))})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Score 80 requires APPLY, not APPLY_FIRST", response.data.decode())
        self.assertNotIn("pre_application_match", read_json(next((self.root / "03_job_queue" / "new").glob("*.json"))))
        from i_found_a_career.pre_application_scoring import expected_recommendation
        for score, label in ((100, "APPLY_FIRST"), (88, "APPLY_FIRST"), (87, "APPLY"), (75, "APPLY"),
                             (74, "SAVE"), (60, "SAVE"), (59, "PASS"), (0, "PASS")):
            self.assertEqual(expected_recommendation(score), label)

    def test_scoring_requires_full_description(self):
        # A thin page is rendered once; still thin, it is never imported as a scoreable description.
        thin = posting_html("Short teaser.")
        with patch("requests.get", return_value=FakeResponse(thin)), \
             patch("i_found_a_career.fetcher.render_posting_html", return_value=thin) as render:
            response = self.client.post("/jobs/new", data={"mode": "url", "source_url": "https://example.test/jobs/thin"})
        render.assert_called_once()
        self.assertEqual(response.status_code, 400)
        self.assertIn("the job description could not be captured", response.data.decode())
        self.assertFalse(list((self.root / "03_job_queue" / "new").glob("*.json")))
        from i_found_a_career.job_snapshot import capture_job_snapshot
        job = {"job_id": "summary00001", "created_at": "2026-09-24T17:00:00+00:00", "status": "new",
               "title": "Analyst", "company": "Example", "source_url": "https://example.test/jobs/s",
               "description": "Short shortlist summary."}
        write_json_atomic(self.root / "03_job_queue" / "new" / "summary00001.json", job)
        capture_job_snapshot(self.root, job, job["description"], "scheduler_summary")
        self.assertEqual(self.client.get("/jobs/summary00001/score").status_code, 302)

    def test_compensation_from_structured_data_and_text(self):
        salary = {"@type": "MonetaryAmount", "currency": "USD",
                  "value": {"@type": "QuantitativeValue", "minValue": 65, "maxValue": 75, "unitText": "HOUR"}}
        job, response = self.import_url(posting_html(DESCRIPTION, salary))
        self.assertEqual(job["compensation"], "$65-$75/hour")
        self.assertIn("$65-$75/hour", response.data.decode())
        self.assertEqual(extract_compensation("Compensation:\nThis job is expected to pay about $65-75/hr"), "$65-$75/hour")
        self.assertEqual(extract_compensation("$78,419 - $117,628 a year"), "$78,419-$117,628/year")
        self.assertEqual(extract_compensation("Up to $38/hour"), "Up to $38/hour")
        self.assertEqual(extract_compensation("Founded 1999, raised $20 to $30 million, $1,000 bonus"), "")


if __name__ == "__main__":
    unittest.main()
