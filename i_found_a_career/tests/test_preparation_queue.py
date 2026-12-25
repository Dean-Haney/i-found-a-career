import json
import tempfile
import unittest
from pathlib import Path

from docx import Document

from i_found_a_career.cli import initialize
from i_found_a_career.job_snapshot import capture_job_snapshot
from i_found_a_career.preparation_queue import preparation_prompt, request_preparation, submit_preparation_result
from i_found_a_career.storage import write_json_atomic


class PreparationQueueTests(unittest.TestCase):
    @staticmethod
    def complete_job(**overrides):
        job = {
            "job_id": "job-1", "created_at": "2026-09-05T10:00:00Z", "status": "apply",
            "title": "Data Analyst", "company": "Acme", "source_url": "https://example.test/job",
            "description": "Responsibilities\n- Build reliable reports and analyze product data.\nRequirements\n- Strong analytical communication.\n" * 8,
        }
        job.update(overrides)
        return job

    def test_request_creates_local_preparation_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            job = self.complete_job()
            capture_job_snapshot(root, job, job["description"], "pasted_description")
            path = request_preparation(root, job, True)
            self.assertTrue(path.exists())
            self.assertIn('"include_cover_letter": true', path.read_text(encoding="utf-8"))

    def test_local_handoff_validates_sources_and_builds_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            profile = {
                "identity": {"name": "Example User", "location": "Portland, OR", "phone": "555-0100", "email": "user@example.test"},
                "education": [{"degree": "Certificate", "school": "Example College"}],
                "service": ["Community volunteer"], "skills": ["Excel"],
                "experience": [{"id": "role_01", "employer": "Example Co", "location": "Remote",
                                "title": "Analyst", "dates": "2022-Present",
                                "facts": [{"id": "fact_01", "text": "Built weekly Excel reports."}]}],
            }
            write_json_atomic(root / "00_profile/verified_experience.json", profile)
            write_json_atomic(root / "00_profile/work_preferences.json", {"target_roles": ["Data Analyst"]})
            baseline = root / "01_baseline_resume/master.docx"
            document = Document(); document.add_paragraph("Example resume"); document.save(baseline)
            write_json_atomic(root / "config/agent_config.json", {"baseline_resume": "01_baseline_resume/master.docx"})
            job = self.complete_job()
            write_json_atomic(root / "03_job_queue/apply/job-1.json", job)
            capture_job_snapshot(root, job, job["description"], "pasted_description")
            request_preparation(root, job, True)
            self.assertIn("fact_01", preparation_prompt(root, "job-1"))
            result = {
                "match": {"score": 90, "recommendation": "APPLY_FIRST", "strengths": ["Excel reporting"],
                          "gaps": [], "risks": [], "rationale": "Direct factual match."},
                "resume": {"headline": "DATA ANALYST", "summary": "Analyst with reporting experience.",
                           "competencies": ["Excel", "Reporting"], "roles": [{"experience_id": "role_01",
                           "bullets": [{"text": "Built weekly Excel reports.", "source_fact_ids": ["fact_01"]}]}]},
                "interview_opening": "I build reliable reports.", "interview_points": ["Weekly reporting"],
                "interview_questions": ["What reporting cadence do you use?"],
                "follow_up_script": "Hello, I applied for the Data Analyst role.",
                "cover_letter": "I am interested in the Data Analyst role."
            }
            folder = submit_preparation_result(root, "job-1", json.dumps(result))
            self.assertTrue(folder.exists())
            self.assertTrue(any(folder.glob("Example_User_Resume_*_DRAFT.docx")))
            self.assertTrue(any(folder.glob("Example_User_Cover_Letter_*_DRAFT.docx")))
            self.assertTrue((folder / "resume_changes.md").exists())
            self.assertTrue((root / "10_agent_tasks/completed/job-1.prompt.txt").exists())

    def test_local_handoff_rejects_unknown_fact_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            write_json_atomic(root / "00_profile/verified_experience.json", {
                "identity": {"name": "Example User"},
                "experience": [{"id": "role_01", "facts": [{"id": "fact_01", "text": "Known fact"}]}],
            })
            job = self.complete_job(title="Analyst")
            write_json_atomic(root / "03_job_queue/apply/job-1.json", job)
            capture_job_snapshot(root, job, job["description"], "pasted_description")
            request_preparation(root, job, False)
            result = {
                "match": {"score": 50, "recommendation": "SAVE", "strengths": [], "gaps": [], "risks": [], "rationale": "Review."},
                "resume": {"headline": "ANALYST", "summary": "Summary", "competencies": [],
                           "roles": [{"experience_id": "role_01", "bullets": [{"text": "Invented", "source_fact_ids": ["unknown"]}]}]},
                "interview_opening": "Opening", "interview_points": [], "interview_questions": [],
                "follow_up_script": "Script", "cover_letter": ""
            }
            with self.assertRaisesRegex(ValueError, "unknown or cross-role"):
                submit_preparation_result(root, "job-1", json.dumps(result))
            self.assertFalse((root / "10_agent_tasks/preparation_results/job-1.json").exists())

    def test_prompt_requires_complete_canonical_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            profile = {
                "identity": {"name": "Example User"}, "education": [], "service": [], "skills": [],
                "experience": [{"id": "role_01", "employer": "AAA", "location": "", "title": "Analyst",
                                "dates": "2020", "facts": [{"id": "fact_01", "text": "Built reports."}]}],
            }
            write_json_atomic(root / "00_profile/verified_experience.json", profile)
            job = self.complete_job()
            capture_job_snapshot(root, job, job["description"], "pasted_description")
            request_preparation(root, job, False)
            prompt = preparation_prompt(root, "job-1")
            self.assertIn("include EVERY experience role", prompt)
            self.assertIn("Targeting changes emphasis and wording, not career history", prompt)

    def test_local_handoff_rejects_omitted_canonical_role(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            profile = {
                "identity": {"name": "Example User"}, "education": [], "service": [], "skills": [],
                "experience": [
                    {"id": "role_01", "employer": "First Co", "location": "", "title": "Analyst", "dates": "2022",
                     "facts": [{"id": "fact_01", "text": "Built reports."}]},
                    {"id": "aaa_2017", "employer": "AAA", "location": "", "title": "BI Analyst", "dates": "2017",
                     "facts": [{"id": "aaa_01", "text": "Developed Tableau dashboards."}]},
                ],
            }
            write_json_atomic(root / "00_profile/verified_experience.json", profile)
            job = self.complete_job()
            write_json_atomic(root / "03_job_queue/apply/job-1.json", job)
            capture_job_snapshot(root, job, job["description"], "pasted_description")
            request_preparation(root, job, False)
            result = {
                "match": {"score": 80, "recommendation": "APPLY", "strengths": [], "gaps": [], "risks": [], "rationale": "Fit."},
                "resume": {"headline": "DATA ANALYST", "summary": "Summary", "competencies": [],
                           "roles": [{"experience_id": "role_01", "bullets": [{"text": "Built reports.", "source_fact_ids": ["fact_01"]}]}]},
                "interview_opening": "Opening", "interview_points": [], "interview_questions": [],
                "follow_up_script": "Script", "cover_letter": ""
            }
            with self.assertRaisesRegex(ValueError, "omitted canonical experience.*aaa_2017"):
                submit_preparation_result(root, "job-1", json.dumps(result))
            self.assertFalse((root / "10_agent_tasks/preparation_results/job-1.json").exists())


    def test_summary_only_job_cannot_request_preparation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            job = self.complete_job(description="Short scheduler summary.")
            capture_job_snapshot(root, job, job["description"], "scheduler_summary")
            with self.assertRaisesRegex(ValueError, "full job description"):
                request_preparation(root, job, False)


if __name__ == "__main__": unittest.main()
