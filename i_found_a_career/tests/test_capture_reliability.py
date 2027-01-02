"""Evidence changes must not silently reuse summary-based scores or old application answers."""
import json

import pytest

from i_found_a_career import package_queue
from i_found_a_career.cli import initialize
from i_found_a_career.inbox import import_shortlist_file
from i_found_a_career.job_packet import load_job_packet
from i_found_a_career.job_snapshot import (
    capture_job_snapshot, description_is_complete, enrich_job_snapshot, score_is_stale,
)
from i_found_a_career.pre_application_scoring import save_pre_application_match
from i_found_a_career.preparation_queue import preparation_prompt, request_preparation, submit_preparation_result
from i_found_a_career.storage import application_folder_name, read_json, write_json_atomic
from i_found_a_career.webapp import create_app


SUMMARY = "Summary without the employer's detailed requirements. " * 30
POSTING = "Financial Analyst: budgeting, forecasting and financial modeling. " * 12
MATCH = {"score": 90, "recommendation": "APPLY_FIRST", "strengths": ["Reporting"], "gaps": [],
         "risks": [], "rationale": "Earlier assessment."}


@pytest.fixture
def opportunity(tmp_path):
    initialize(tmp_path)
    job = {"job_id": "capturetest", "created_at": "2027-01-01T12:00:00+00:00", "status": "new",
           "company": "Example", "title": "Financial Analyst", "requisition": "R1", "source_url": "https://example.test/R1",
           "description": SUMMARY, "compensation": "Not listed", "discovered_by": "chatgpt_morning_job_shortlist_google_drive",
           "pre_application_match": MATCH}
    record = tmp_path / "03_job_queue/new/capturetest.json"
    write_json_atomic(record, job)
    capture_job_snapshot(tmp_path, job, SUMMARY, "scheduler_payload")
    return tmp_path, job, record


def test_a_long_scheduler_summary_is_not_a_complete_posting(opportunity):
    root, job, _ = opportunity
    assert not description_is_complete(root, job)
    assert score_is_stale(root, job)
    with pytest.raises(ValueError, match="full job description"):
        request_preparation(root, job, True)


def test_legacy_summary_metadata_cannot_bypass_the_gate(opportunity):
    root, job, _ = opportunity
    path = root / "03_job_queue/records/capturetest/source_snapshot_metadata.json"
    metadata = read_json(path)
    metadata["completeness"] = "full_page_text"
    write_json_atomic(path, metadata)
    assert not description_is_complete(root, job)


def test_enrichment_preserves_old_score_but_new_prompt_reassesses(opportunity):
    root, job, record = opportunity
    enrich_job_snapshot(root, job, POSTING, "posting_source")
    assert description_is_complete(root, job)
    assert score_is_stale(root, job)
    assert read_json(record)["pre_application_match"] == MATCH
    assert load_job_packet(root, job)["pre_application_match"] is None
    request_preparation(root, job, True)
    prompt = preparation_prompt(root, job["job_id"])
    assert POSTING.strip() in prompt
    assert '"pre_application_match": null' in prompt


def test_a_new_explicit_score_keeps_the_previous_assessment(opportunity):
    root, job, record = opportunity
    enrich_job_snapshot(root, job, POSTING, "posting_source")
    revised = dict(MATCH, score=78, recommendation="APPLY", rationale="Assessed against employer requirements.")
    save_pre_application_match(root, job["job_id"], json.dumps(revised))
    saved = read_json(record)
    assert saved["pre_application_match_history"][0]["match"] == MATCH
    assert not score_is_stale(root, saved)
    assert load_job_packet(root, saved)["pre_application_match"] == revised
    with pytest.raises(ValueError, match="preserved"):
        save_pre_application_match(root, job["job_id"], json.dumps(MATCH))


def test_changed_posting_rejects_old_prompt_and_answer_before_writing(opportunity):
    root, job, _ = opportunity
    enrich_job_snapshot(root, job, POSTING, "posting_source")
    request_preparation(root, job, True)
    enrich_job_snapshot(root, job, POSTING + "Additional required qualifications.", "posting_source")
    with pytest.raises(ValueError, match="posting changed"):
        preparation_prompt(root, job["job_id"])
    with pytest.raises(ValueError, match="posting changed"):
        submit_preparation_result(root, job["job_id"], "{}")
    assert not list((root / "10_agent_tasks/preparation_results").glob("*.json"))


def test_rebuild_archives_requests_and_retires_late_answers(opportunity, monkeypatch):
    root, job, _ = opportunity
    enrich_job_snapshot(root, job, POSTING, "posting_source")
    inbox = root / "drive"
    inbox.mkdir()
    monkeypatch.setenv("IFAC_GOOGLE_DRIVE_INBOX", str(inbox))
    package_queue.send(root, job)
    result_path = root / f"10_agent_tasks/preparation_results/{job['job_id']}.json"
    write_json_atomic(result_path, {"old": "answer"})
    old_request = package_queue.status_of(root, job["job_id"])["request_id"]
    folder = root / "APPLIED" / application_folder_name(job)
    folder.mkdir(parents=True)
    (folder / "resume.docx").write_text("old documents", encoding="utf-8")
    app = create_app(root)
    app.config["BYPASS_ONBOARDING"] = True
    response = app.test_client().post(f"/jobs/{job['job_id']}/rebuild")
    assert response.status_code == 302
    assert package_queue.status_of(root, job["job_id"])["status"] == "closed"
    assert read_json(inbox / package_queue.REQUEST_NAME)["requests"] == []
    kept = list((root / "04_applications/previous").glob("*"))
    assert len(kept) == 1
    assert (kept[0] / "resume.docx").read_text() == "old documents"
    assert (kept[0] / f"agent_tasks/preparation_requests/{job['job_id']}.json").exists()
    assert read_json(kept[0] / f"agent_tasks/preparation_results/{job['job_id']}.json") == {"old": "answer"}
    assert not (root / f"10_agent_tasks/preparation_requests/{job['job_id']}.json").exists()
    write_json_atomic(inbox / "2027-01-01_package_result.json", {
        "schema": package_queue.RESULT_SCHEMA,
        "results": [{"job_id": job["job_id"], "request_id": old_request, "result": {}}],
    })
    assert package_queue.sync(root)["ignored"] == 1
    assert not folder.exists()


def test_stale_score_is_visible_on_the_job_page(opportunity):
    root, job, _ = opportunity
    enrich_job_snapshot(root, job, POSTING, "posting_source")
    app = create_app(root)
    app.config["BYPASS_ONBOARDING"] = True
    page = app.test_client().get(f"/jobs/{job['job_id']}").data.decode()
    assert "Earlier score" in page
    assert "score it now" in page


def test_submitted_package_cannot_be_rebuilt(opportunity):
    root, job, _ = opportunity
    folder = root / "APPLIED" / application_folder_name(job)
    write_json_atomic(folder / "application_status.json", {"submitted": True})
    app = create_app(root)
    app.config["BYPASS_ONBOARDING"] = True
    app.test_client().post(f"/jobs/{job['job_id']}/rebuild")
    assert read_json(folder / "application_status.json") == {"submitted": True}
    assert not (root / "04_applications/previous").exists()


def test_ready_page_identifies_documents_built_from_the_summary(opportunity):
    root, job, _ = opportunity
    folder = root / "APPLIED" / application_folder_name(job)
    write_json_atomic(folder / "job_metadata.json", job)
    write_json_atomic(folder / "preparation_result.json", {"match": MATCH})
    enrich_job_snapshot(root, job, POSTING, "posting_source")
    app = create_app(root)
    app.config["BYPASS_ONBOARDING"] = True
    page = app.test_client().get(f"/jobs/{job['job_id']}/ready").data.decode()
    assert "Updated posting available. Rebuild your documents." in page
    assert "APPLICATION READY" not in page and "package is ready" not in page


def test_repeat_discovery_does_not_replace_an_existing_assessment(opportunity):
    root, job, record = opportunity
    incoming = root / "09_job_inbox/incoming/repeat.json"
    write_json_atomic(incoming, {
        "schema_version": 1, "run_date": "2027-01-02", "generated_at": "2027-01-02T08:00:00-08:00",
        "jobs": [{"title": job["title"], "company": job["company"], "source_url": job["source_url"],
                  "description": SUMMARY, "pre_application_match": dict(MATCH, score=80, recommendation="APPLY")}],
    })
    import_shortlist_file(root, incoming)
    assert read_json(record)["pre_application_match"] == MATCH
