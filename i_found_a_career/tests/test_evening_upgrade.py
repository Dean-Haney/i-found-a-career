"""Tests for the 2026-09-24 evening upgrade: Application Ready actions, I Applied redirect,
compensation display, Explorer foreground, closed-posting gate, combined documents."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career.storage import application_folder_name, read_json, write_json_atomic
from i_found_a_career.webapp import create_app

MATCH = {"score": 82, "recommendation": "APPLY", "strengths": ["Reporting."], "gaps": [],
         "risks": [], "rationale": "Fit."}


def make_app(root: Path):
    app = create_app(root)
    app.testing = True
    app.config["BYPASS_ONBOARDING"] = True
    app.config["SKIP_CONTACT_RESEARCH"] = True
    return app, app.test_client()


def ready_job(root: Path, job_id="abc123def456", compensation="$45-$55/hour", submitted=False):
    job = {"job_id": job_id, "created_at": "2026-09-24T17:00:00+00:00", "status": "apply",
           "decision_at": "2026-09-24T18:00:00+00:00", "title": "SQL Data QA Analyst",
           "company": "Example Staffing", "location": "Remote", "compensation": compensation,
           "requisition": "REQ-1", "source_url": "https://example.test/jobs/1",
           "description": "x" * 600, "pre_application_match": MATCH}
    write_json_atomic(root / "03_job_queue" / "apply" / f"{job_id}.json", job)
    folder = root / "APPLIED" / application_folder_name(job)
    folder.mkdir(parents=True)
    (folder / "preparation_result.json").write_text(json.dumps({
        "match": MATCH, "interview_opening": "Opening", "interview_points": ["Point"],
        "interview_questions": ["Question?"], "follow_up_script": "Hello"}), encoding="utf-8")
    status = {"job_id": job_id, "status": "prepared_draft", "submitted": submitted}
    write_json_atomic(folder / "application_status.json", status)
    return job, folder


class ApplicationReadyTests(unittest.TestCase):
    def test_top_row_has_three_primary_actions_and_compensation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            job, _ = ready_job(root)
            page = client.get(f"/jobs/{job['job_id']}/ready").data.decode("utf-8")
            hero = page.split('<section class="panel">')[0]
            self.assertIn("VISIT JOB LISTING", hero)
            self.assertIn("Open application folder", hero)
            self.assertIn("Mark Applied", hero)
            self.assertIn("$45-$55/hour", hero)
            self.assertIn("Remote", hero)
            self.assertNotIn("I submitted the application", page)

    def test_missing_compensation_is_stated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            job, _ = ready_job(root, compensation="")
            page = client.get(f"/jobs/{job['job_id']}/ready").data.decode("utf-8")
            self.assertIn("Compensation not listed", page)

    def test_i_applied_persists_then_redirects_to_dashboard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            job, folder = ready_job(root)
            response = client.post(f"/jobs/{job['job_id']}/mark-applied")
            self.assertEqual(response.status_code, 302)
            self.assertNotIn("/jobs/", response.headers["Location"])   # this was the only active job: end of list -> dashboard (no wrap)
            status = read_json(folder / "application_status.json")
            self.assertTrue(status["submitted"])
            self.assertEqual(status["status"], "applied")
            self.assertTrue(status["submitted_at"])
            dashboard = client.get("/").data.decode("utf-8")
            self.assertNotIn("job-row", dashboard)  # Jobs in motion is active jobs only; Applied lives in the tracker
            self.assertEqual(client.get("/section/applications").status_code, 200)   # tracker content: see test_webapp (this fixture has no job_metadata.json)
            page = client.get(f"/jobs/{job['job_id']}/ready").data.decode("utf-8")
            self.assertIn("APPLIED</span>", page)
            self.assertNotIn(">Mark Applied</button>", page)
            self.assertIn("$45-$55/hour", page)

    def test_i_applied_failure_stays_on_ready_page_with_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            job, folder = ready_job(root)
            with patch("i_found_a_career.webapp.write_json_atomic", side_effect=OSError("disk locked")):
                response = client.post(f"/jobs/{job['job_id']}/mark-applied")
            self.assertEqual(response.status_code, 302)
            self.assertIn(f"/jobs/{job['job_id']}/ready", response.headers["Location"])
            self.assertFalse(read_json(folder / "application_status.json")["submitted"])
            page = client.get(response.headers["Location"]).data.decode("utf-8")
            self.assertIn("Could not mark APPLIED: disk locked", page)


if __name__ == "__main__":
    unittest.main()


class OpenFolderForegroundTests(unittest.TestCase):
    def test_open_folder_on_windows_opens_then_brings_to_front(self):
        import i_found_a_career.webapp as webapp
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            job, folder = ready_job(root)
            with patch.object(webapp.os, "name", "nt"), \
                 patch.object(webapp.os, "startfile", create=True) as startfile, \
                 patch.object(webapp, "_bring_explorer_to_front", return_value=True) as front:
                response = client.post(f"/jobs/{job['job_id']}/open-folder")
            self.assertEqual(response.status_code, 302)
            startfile.assert_called_once_with(folder)
            front.assert_called_once_with(folder)

    def test_foreground_helper_is_noop_off_windows(self):
        import i_found_a_career.webapp as webapp
        if webapp.os.name == "nt":
            self.skipTest("Windows host")
        self.assertFalse(webapp._bring_explorer_to_front(Path("/tmp")))


CLOSED_TEXT = ("Senior Business Intelligence Analyst\nSample County's Credit Union\n"
               "No longer accepting applications\n") + ("Build SQL reporting and dashboards.\n" * 30)
OPEN_TEXT = "Senior Business Intelligence Analyst\n" + ("Build SQL reporting and dashboards.\n" * 30)


def new_job(root: Path, job_id: str, text: str):
    from i_found_a_career.job_snapshot import capture_job_snapshot
    job = {"job_id": job_id, "created_at": "2026-09-24T17:00:00+00:00", "status": "new",
           "title": "Senior BI Analyst", "company": "Example CU", "location": "Tustin, CA",
           "compensation": "", "requisition": "", "source_url": f"https://example.test/{job_id}",
           "description": text}
    write_json_atomic(root / "03_job_queue" / "new" / f"{job_id}.json", job)
    capture_job_snapshot(root, job, text, "pasted_description")
    return job


class ClosedPostingGateTests(unittest.TestCase):
    def test_indicator_detection_is_explicit_only(self):
        from i_found_a_career.fetcher import closed_posting_indicator, deadline_passed
        self.assertEqual(closed_posting_indicator(CLOSED_TEXT), "No longer accepting applications")
        for phrase in ("Post is closed", "This job is closed", "Position has been filled",
                       "This job is no longer available", "Posting unavailable"):
            self.assertTrue(closed_posting_indicator(f"Header\n{phrase}\nBody"), phrase)
        self.assertEqual(closed_posting_indicator(OPEN_TEXT), "")
        self.assertEqual(closed_posting_indicator(""), "")
        self.assertIn("2026-09-01", deadline_passed("2026-09-01T23:59:00", "2026-09-24"))
        self.assertEqual(deadline_passed("2026-09-24", "2026-09-24"), "")
        self.assertEqual(deadline_passed("2026-10-01", "2026-09-24"), "")
        self.assertEqual(deadline_passed("soon", "2026-09-24"), "")

    def test_closed_posting_blocks_score_prepare_and_handoff_but_allows_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            new_job(root, "closed000001", CLOSED_TEXT)
            page = client.get("/jobs/closed000001").data.decode("utf-8")
            self.assertIn("POST CLOSED.", page)
            self.assertNotIn(">Get Score</a>", page)
            self.assertIn('disabled title="POST CLOSED"', page)
            self.assertIn('value="passed"', page)
            self.assertIn('value="closed"', page)

            response = client.get("/jobs/closed000001/score", follow_redirects=True)
            self.assertIn(b"POST CLOSED - scoring is blocked", response.data)
            self.assertFalse(list((root / "10_agent_tasks").rglob("closed000001*")))

            response = client.post("/jobs/closed000001/decision", data={"decision": "apply"}, follow_redirects=True)
            self.assertIn(b"POST CLOSED - application preparation is blocked", response.data)
            self.assertTrue((root / "03_job_queue" / "new" / "closed000001.json").exists())

            from i_found_a_career.preparation_queue import request_preparation
            with self.assertRaises(ValueError):
                request_preparation(root, read_json(root / "03_job_queue" / "new" / "closed000001.json"), True)

            response = client.post("/jobs/closed000001/decision", data={"decision": "passed"})
            self.assertEqual(response.status_code, 302)
            self.assertTrue((root / "03_job_queue" / "passed" / "closed000001.json").exists())

    def test_open_posting_is_unaffected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            new_job(root, "open00000001", OPEN_TEXT)
            (root / "config").mkdir(exist_ok=True)
            (root / "config" / "pre_application_scoring_rubric.txt").write_text("RUBRIC", encoding="utf-8")
            page = client.get("/jobs/open00000001").data.decode("utf-8")
            self.assertNotIn("POST CLOSED", page)
            self.assertIn(">Get Score</a>", page)
            self.assertEqual(client.get("/jobs/open00000001/score").status_code, 200)

    def test_pasted_closed_description_is_flagged_not_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            new_job(root, "summary00001", "Short shortlist summary.")
            response = client.post("/jobs/summary00001/description",
                                   data={"description_action": "paste", "full_description": CLOSED_TEXT},
                                   follow_redirects=True)
            self.assertIn(b"POST CLOSED detected", response.data)
            self.assertFalse((root / "03_job_queue" / "records" / "summary00001" / "job_description_full.txt").exists())
            self.assertEqual(read_json(root / "03_job_queue" / "new" / "summary00001.json")["closed_indicator"],
                             "No longer accepting applications")

    def test_url_import_flags_expired_valid_through(self):
        class FakeResponse:
            text = ('<html><head><script type="application/ld+json">' + json.dumps({
                "@type": "JobPosting", "title": "Data Analyst", "hiringOrganization": {"name": "Example Co"},
                "description": OPEN_TEXT, "validThrough": "2020-01-31T23:59:00"}) + '</script></head></html>')

            def raise_for_status(self):
                return None

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, client = make_app(root)
            with patch("requests.get", return_value=FakeResponse()):
                response = client.post("/jobs/new", data={"mode": "url", "source_url": "https://example.test/jobs/77"},
                                       follow_redirects=True)
            self.assertIn(b"POST CLOSED detected: Application deadline passed (validThrough 2020-01-31)", response.data)
            job = read_json(next((root / "03_job_queue" / "new").glob("*.json")))
            self.assertIn("2020-01-31", job["closed_indicator"])


class CombinedDocumentTests(unittest.TestCase):
    def build_package(self, root: Path, pdf_error: str = ""):
        from docx import Document
        from i_found_a_career.cli import initialize
        from i_found_a_career.job_snapshot import capture_job_snapshot
        from i_found_a_career.preparation_queue import request_preparation, submit_preparation_result
        initialize(root)
        profile = {
            "identity": {"name": "Example User", "location": "Lakeview, CA", "phone": "555-0100", "email": "u@example.test"},
            "education": [{"degree": "BS", "school": "Example University"}], "service": ["Veteran"],
            "experience": [{"id": "role_01", "employer": "Example Co", "location": "Riverton, CA", "title": "Analyst",
                            "dates": "2022-Present", "facts": [{"id": "fact_01", "text": "Built weekly Excel reports."}]}],
        }
        write_json_atomic(root / "00_profile/verified_experience.json", profile)
        baseline = root / "01_baseline_resume/master.docx"
        document = Document(); document.add_paragraph("Example resume"); document.save(baseline)
        write_json_atomic(root / "config/agent_config.json", {"baseline_resume": "01_baseline_resume/master.docx"})
        job = {"job_id": "job-1", "created_at": "2026-09-24T10:00:00Z", "status": "apply", "title": "Data Analyst",
               "company": "Acme Corp", "source_url": "https://example.test/job", "description": OPEN_TEXT}
        write_json_atomic(root / "03_job_queue/apply/job-1.json", job)
        capture_job_snapshot(root, job, OPEN_TEXT, "pasted_description")
        request_preparation(root, job, True)
        result = {
            "match": MATCH,
            "resume": {"headline": "DATA ANALYST", "summary": "Analyst.", "competencies": ["Excel"],
                       "roles": [{"experience_id": "role_01", "bullets": [{"text": "Built weekly Excel reports.", "source_fact_ids": ["fact_01"]}]}]},
            "interview_opening": "Hi", "interview_points": ["Reports"], "interview_questions": ["Cadence?"],
            "follow_up_script": "Hello", "cover_letter": "Dear Hiring Manager,\n\nI am interested.\n\nSincerely,\nExample User",
        }

        def fake_convert(docx, pdf):
            if pdf_error:
                return pdf_error
            pdf.write_bytes(b"%PDF-1.4 test")
            return ""

        with patch("i_found_a_career.package_writer._convert_docx_to_pdf_with_word", side_effect=fake_convert):
            folder = submit_preparation_result(root, "job-1", json.dumps(result))
        return folder, result

    def test_three_documents_with_cover_letter_first_and_page_break(self):
        from docx import Document
        from docx.enum.section import WD_SECTION
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, _ = self.build_package(root)
            self.assertTrue(any(folder.glob("Example_User_Resume_*_DRAFT.docx")))
            self.assertTrue(any(folder.glob("Example_User_Cover_Letter_Acme_Corp_DRAFT.docx")))
            combined = folder / "Example_User_Cover_Letter_and_Resume_Acme_Corp.docx"
            self.assertTrue(combined.exists())
            self.assertTrue((folder / "Example_User_Cover_Letter_and_Resume_Acme_Corp.pdf").exists())
            doc = Document(combined)
            self.assertEqual(len(doc.sections), 2)
            self.assertEqual(doc.sections[1].start_type, WD_SECTION.NEW_PAGE)
            texts = [p.text for p in doc.paragraphs]
            self.assertEqual(texts[0], "Example User")          # cover letter header first
            self.assertLess(texts.index("I am interested."), texts.index("EXAMPLE USER"))  # resume after letter
            status = read_json(folder / "application_status.json")
            self.assertEqual(status["combined_pdf"], "Example_User_Cover_Letter_and_Resume_Acme_Corp.pdf")
            self.assertEqual(status["combined_pdf_error"], "")
            app, client = make_app(root)
            page = client.get("/jobs/job-1/ready").data.decode("utf-8")
            self.assertIn("Example_User_Cover_Letter_and_Resume_Acme_Corp.pdf", page)

    def test_pdf_failure_does_not_break_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, _ = self.build_package(root, pdf_error="Word is not installed.")
            self.assertTrue((folder / "Example_User_Cover_Letter_and_Resume_Acme_Corp.docx").exists())
            status = read_json(folder / "application_status.json")
            self.assertEqual(status["combined_pdf"], "")
            self.assertEqual(status["combined_pdf_error"], "Word is not installed.")
            app, client = make_app(root)
            page = client.get("/jobs/job-1/ready").data.decode("utf-8")
            self.assertIn("Combined PDF was not created: Word is not installed.", page)

    def test_finalize_is_idempotent_for_existing_applied_package(self):
        from i_found_a_career.preparation_queue import finalize_result
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, result = self.build_package(root)
            write_json_atomic(root / "10_agent_tasks/preparation_results/job-1.json", result)
            self.assertEqual(finalize_result(root, "job-1"), folder)  # previously raised FileExistsError


class CliAppliedPathTests(unittest.TestCase):
    def test_open_job_finds_package_under_applied(self):
        import i_found_a_career.cli as cli
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli.initialize(root)
            job, folder = ready_job(root)
            with patch.object(cli.os, "startfile", create=True) as startfile:
                cli.open_job(root, job["job_id"])
            startfile.assert_called_once_with(folder)
