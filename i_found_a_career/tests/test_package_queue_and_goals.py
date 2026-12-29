"""A requested package goes out once, only a valid answer to that request builds it, and saved career goals widen the search."""
import json

import pytest
from docx import Document

from i_found_a_career import local_search as ls, package_queue
from i_found_a_career.cli import initialize
from i_found_a_career.job_snapshot import capture_job_snapshot
from i_found_a_career.search_settings import settings_for
from i_found_a_career.storage import read_json, write_json_atomic
from i_found_a_career.webapp import create_app

JOB = {"job_id": "job-1", "created_at": "2026-09-05T10:00:00Z", "status": "apply", "title": "Data Analyst", "company": "Acme",
       "source_url": "https://example.test/job",
       "description": "Responsibilities\n- Build reliable reports and analyze product data.\nRequirements\n- Strong analytical communication.\n" * 8}
RESULT = {"match": {"score": 90, "recommendation": "APPLY_FIRST", "strengths": ["Excel reporting"], "gaps": [], "risks": [], "rationale": "Direct."},
          "resume": {"headline": "DATA ANALYST", "summary": "Analyst with reporting experience.", "competencies": ["Excel"],
                     "roles": [{"experience_id": "role_01", "bullets": [{"text": "Built weekly Excel reports.", "source_fact_ids": ["fact_01"]}]}]},
          "cover_letter": "", "interview_opening": "Hello.", "interview_points": ["Reports"], "interview_questions": ["Team?"],
          "follow_up_script": "Following up."}


@pytest.fixture
def root(tmp_path, monkeypatch):
    root, inbox = tmp_path / "app", tmp_path / "inbox"
    root.mkdir(); inbox.mkdir()
    initialize(root)
    monkeypatch.setenv("IFAC_GOOGLE_DRIVE_INBOX", str(inbox))
    write_json_atomic(root / "00_profile/verified_experience.json", {
        "identity": {"name": "Example User", "location": "Portland, OR", "phone": "555-0100", "email": "user@example.test"},
        "education": [], "service": [], "skills": ["Excel"],
        "experience": [{"id": "role_01", "employer": "Example Co", "location": "Remote", "title": "Analyst", "dates": "2022-Present",
                        "facts": [{"id": "fact_01", "text": "Built weekly Excel reports."}]}]})
    write_json_atomic(root / "00_profile/work_preferences.json", {"target_roles": ["Data Analyst"]})
    document = Document(); document.add_paragraph("Example"); document.save(root / "01_baseline_resume/master.docx")
    write_json_atomic(root / "config/agent_config.json", {"baseline_resume": "01_baseline_resume/master.docx"})
    write_json_atomic(root / "03_job_queue/apply/job-1.json", JOB)
    capture_job_snapshot(root, JOB, JOB["description"], "pasted_description")
    return root


def answer(root, request_id, result, name="2026-01-02_package_result.json"):
    inbox = package_queue.drive_inbox_path(root)
    (inbox / name).write_text(json.dumps({"schema": package_queue.RESULT_SCHEMA, "results": [
        {"request_id": request_id, "job_id": "job-1", "result": result}]}), encoding="utf-8")


def requested(root):
    return read_json(package_queue.drive_inbox_path(root) / package_queue.REQUEST_NAME)["requests"]


def test_the_button_sends_and_the_answer_builds_the_package(root):
    app = create_app(root); app.config.update(TESTING=True, SKIP_CONTACT_RESEARCH=True)
    client = app.test_client()
    assert b"Have ChatGPT write it" in client.get("/jobs/job-1/prepare").data
    assert not (package_queue.drive_inbox_path(root) / package_queue.REQUEST_NAME).exists()      # looking sends nothing
    client.post("/jobs/job-1/send-package")
    [request] = requested(root)
    assert request["job_id"] == "job-1" and "fact_01" in request["instructions"]

    answer(root, "someone-elses", RESULT)
    assert package_queue.sync(root)["built"] == 0 and package_queue.status_of(root, "job-1")["status"] == "waiting"

    answer(root, request["request_id"], RESULT, "2026-01-03_package_result.json")
    opened = client.get("/jobs/job-1/prepare")
    assert opened.status_code == 302 and opened.headers["Location"].endswith("/ready")
    assert package_queue.status_of(root, "job-1")["status"] == "built" and requested(root) == []
    assert package_queue.sync(root)["built"] == 0
    assert read_json(root / "03_job_queue/apply/job-1.json")["status"] == "apply"


def test_an_invented_fact_is_refused_and_can_be_sent_again(root):
    package_queue.send(root, JOB)
    bad = json.loads(json.dumps(RESULT))
    bad["resume"]["roles"][0]["bullets"][0]["source_fact_ids"] = ["fact_99"]
    answer(root, requested(root)[0]["request_id"], bad)
    assert package_queue.sync(root)["rejected"] == 1
    assert "fact_99" in package_queue.status_of(root, "job-1")["reason"]
    assert not list((root / "APPLIED").glob("*/preparation_result.json"))
    package_queue.send(root, JOB)
    assert package_queue.status_of(root, "job-1")["status"] == "waiting"


def test_saved_goals_count_even_when_an_override_lists_other_titles(root):
    write_json_atomic(root / "00_profile/work_preferences.json", {"target_roles": ["Report Writer", "Data Analyst II"],
                                                                   "preferred_locations": ["Portland, OR"]})
    write_json_atomic(root / "config/search_settings.json", {"role_terms": ["data analyst"], "workday_queries": ["analyst"]})
    settings = settings_for(root)
    assert ls.title_fit("Senior Report Writer", settings) == "named"
    assert settings.workday_queries == ("analyst", "report writer")      # nothing extra for a goal already covered
    assert settings.role_terms == ("data analyst",)
