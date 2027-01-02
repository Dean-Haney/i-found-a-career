"""What a person is told about a listing, duplicate openings, rescoring, and updating a running app."""
import json

import pytest

from i_found_a_career import fetcher, inbox, launcher, listing, local_search, pay, scoring_queue
from i_found_a_career.job_snapshot import capture_job_snapshot, enrich_job_snapshot
from i_found_a_career.storage import application_folder_name, read_json, write_json_atomic
from i_found_a_career.webapp import create_app

POSTING = "Reporting duties and requirements. " * 30


def _job(root, job_id="a1", state="new", **extra):
    job = {"job_id": job_id, "created_at": "2026-12-01T00:00:00+00:00", "status": state, "title": "Analyst", "company": "Co",
           "requisition": "R-1001", "location": "Santa Ana, CA", "compensation": "Not listed", "discovered_by": "chatgpt_morning",
           "source_url": "https://co.example.test/job/123456", "description": "Short summary.", **extra}
    write_json_atomic(root / "03_job_queue" / state / f"{job_id}.json", job)
    capture_job_snapshot(root, job, job["description"], "scheduler_payload")
    return job


def _app(root):
    app = create_app(root)
    app.config["BYPASS_ONBOARDING"] = True
    return app.test_client()


MATCH = {"score": 90, "recommendation": "APPLY_FIRST", "strengths": [], "gaps": [], "risks": [], "rationale": "From the summary."}


def test_a_summary_is_never_presented_as_the_posting(tmp_path):
    job = _job(tmp_path)
    page = _app(tmp_path).get("/jobs/a1").get_data(as_text=True)
    assert "Summary only." in page and "captured page text" not in page and "Pay could not be checked." in page
    assert listing.Listings(tmp_path).of(job)["capture"] == "summary"


def test_a_removed_posting_is_said_so_and_the_job_stays(tmp_path):
    _job(tmp_path)
    write_json_atomic(tmp_path / "07_agent_logs" / "posting_checks.json", {"a1": {"attempts": 1, "reason": "SourceError: HTTP 404"}})
    assert "probably been removed" in _app(tmp_path).get("/jobs/a1").get_data(as_text=True)
    assert (tmp_path / "03_job_queue" / "new" / "a1.json").is_file()


def test_a_score_made_from_a_summary_can_be_redone_and_the_old_one_is_kept(tmp_path):
    job = _job(tmp_path, pre_application_match=MATCH, earlier_scores=[{"match": {"score": 55}}])
    client = _app(tmp_path)
    (tmp_path / "config" / "pre_application_scoring_rubric.txt").write_text("Score the work.", encoding="utf-8")
    enrich_job_snapshot(tmp_path, job, POSTING, "posting_source")
    assert "score it now" in client.get("/jobs/a1").get_data(as_text=True)
    assert client.get("/jobs/a1/score").status_code == 200

    new = {**MATCH, "score": 70, "recommendation": "SAVE", "rationale": "From the posting."}
    client.post("/jobs/a1/score", data={"score_json": json.dumps(new)}, headers={"Origin": "http://localhost"})

    record = read_json(tmp_path / "03_job_queue" / "new" / "a1.json")
    assert record["pre_application_match"]["score"] == 70 and record["pre_application_match_history"][0]["match"]["score"] == 90
    assert record["earlier_scores"] == [{"match": {"score": 55}}]          # scores saved earlier are never dropped
    assert "Score again" not in client.get("/jobs/a1").get_data(as_text=True)


def test_a_score_made_from_the_posting_is_not_replaced(tmp_path):
    _job(tmp_path, pre_application_match=MATCH)
    client = _app(tmp_path)
    assert client.get("/jobs/a1/score").status_code == 302


def test_one_opening_saved_twice_becomes_one_record_with_the_persons_work_kept(tmp_path):
    _job(tmp_path, "a1", compensation="$70,000/year")
    _job(tmp_path, "b2", state="saved", title="Analyst (Hybrid)", source_url="https://boards.example.test/x/123456")

    client = _app(tmp_path)

    kept = read_json(tmp_path / "03_job_queue" / "saved" / "b2.json")
    assert kept["compensation"] == "$70,000/year" and kept["also_found_at"][0]["job_id"] == "a1"
    assert read_json(tmp_path / "03_job_queue" / "merged" / "a1.json")["merged_into"] == "b2"
    assert client.get("/jobs/a1").headers["Location"] == "/jobs/b2"
    page = client.get("/jobs/b2").get_data(as_text=True)
    assert "more than once" not in page and "Other record" not in page
    assert listing.reconcile(tmp_path) == 0


def test_the_same_workday_job_under_another_link_is_not_added_again(tmp_path):
    base = "https://co.wd1.myworkdayjobs.com/careers/job/Santa-Ana/Analyst_R-1001"
    _job(tmp_path, source_url=base)
    assert inbox._find_existing(tmp_path, base.replace(".com/", ".com/en-US/")).name == "a1.json"


def test_different_jobs_on_one_careers_page_are_never_combined(tmp_path):
    page = "https://co.example.test/careers"
    _job(tmp_path, "a1", requisition="", source_url=page)
    _job(tmp_path, "b2", requisition="", source_url=page, title="Paralegal")
    assert listing.reconcile(tmp_path) == 0


def test_a_reused_requisition_with_different_posting_numbers_is_two_openings():
    a = {"company": "Co", "requisition": "1631", "title": "Expert", "source_url": "https://b.test/jobs/4654186101"}
    assert not listing.same_opening(a, {**a, "source_url": "https://b.test/jobs/4654187101"})


def test_shutdown_needs_the_app_itself_to_ask(tmp_path):
    client = _app(tmp_path)
    assert client.post("/_shutdown", headers={"Origin": "http://elsewhere.test"}).status_code == 403
    assert client.post("/_shutdown", headers={"Origin": "http://localhost"}).status_code == 200


def test_an_outdated_server_that_cannot_be_asked_is_reported(tmp_path, monkeypatch):
    old = {"app": "i_found_a_career", "root_id": launcher.root_id(tmp_path), "pid": 1}
    monkeypatch.setattr(launcher, "probe_identity", lambda *a, **k: old)
    code, result = launcher.ensure(tmp_path, 8766, timeout=2)
    assert code == 0 and result["restart_needed"]


def test_archive_keeps_everything_and_restore_puts_it_back(tmp_path):
    job = _job(tmp_path, state="saved")
    client = _app(tmp_path)
    here = {"Origin": "http://localhost"}
    client.post("/jobs/a1/archive", headers=here)

    assert (tmp_path / "03_job_queue" / "archived" / "a1.json").is_file() and (tmp_path / "03_job_queue" / "records" / "a1").is_dir()
    assert "/jobs/a1" not in client.get("/section/saved").get_data(as_text=True)
    assert "Restore" in client.get("/overview").get_data(as_text=True)
    assert inbox._find_existing(tmp_path, job["source_url"]).parent.name == "archived"      # seen again is not new

    client.post("/jobs/a1/restore", headers=here)
    restored = read_json(tmp_path / "03_job_queue" / "saved" / "a1.json")
    assert restored["status"] == "saved" and "archived_at" not in restored


def test_there_is_no_way_to_delete_a_job_from_the_app(tmp_path):
    _job(tmp_path)
    assert _app(tmp_path).post("/jobs/a1/delete", headers={"Origin": "http://localhost"}).status_code == 404


@pytest.mark.parametrize("stated,below", [
    ("$50,000 - $60,000/year", True), ("$65,000 - $85,000/year", False), ("$65k-$85k", False), ("$28 - $30 per hour", True),
    ("$30 - $40 per hour", False), ("Not listed", False), ("", False), ("$60,000+ per year", False),
    ("Listed in posting (check which applies): $50,000 - $60,000/year; $70,000 - $90,000/year", False),
    ("Listed in posting (check which applies): $50,000 - $60,000/year; 2 more", False), ("£50,000 per year", False)])
def test_strict_minimum_judges_the_top_of_the_range_and_never_unknown_pay(stated, below):
    assert pay.below_minimum(stated, 70000) is below


def test_strict_minimum_is_off_until_switched_on(tmp_path):
    _job(tmp_path, compensation="$50,000 - $60,000/year")
    client = _app(tmp_path)
    assert "/jobs/a1" in client.get("/section/shortlist").get_data(as_text=True)

    client.post("/settings/pay", data={"minimum_pay": "$70,000 a year", "strict_minimum_pay": "yes"}, headers={"Origin": "http://localhost"})
    assert "/jobs/a1" not in client.get("/section/shortlist").get_data(as_text=True)
    assert "1 new jobs are hidden" in client.get("/settings").get_data(as_text=True)
    assert (tmp_path / "03_job_queue" / "new" / "a1.json").is_file()


class _Workday:
    """A link whose path the board refuses, as Workday does for a stale or removed posting."""

    def __init__(self, on_board):
        self.on_board = on_board

    def get_json(self, url, **kw):
        if not url.endswith("/job/Santa-Ana/Analyst_JR1234"):
            raise RuntimeError("HTTP 403")
        return {"jobPostingInfo": {"jobDescription": POSTING + " Pay Range: $70,000 - $90,000 Annually"}}

    def request(self, method, url, **kw):
        return json.dumps({"jobPostings": [{"externalPath": "/job/Santa-Ana/Analyst_JR1234", "bulletFields": ["JR1234"]}] if self.on_board else []})


SHORT_LINK = "https://co.wd1.myworkdayjobs.com/en-US/careers/job/Analyst_JR1234"


def _live(tmp_path, monkeypatch, on_board):
    monkeypatch.setattr(local_search, "Http", lambda: _Workday(on_board))
    monkeypatch.setattr(fetcher, "read_description", lambda *a, **k: (_ for _ in ()).throw(ValueError("unreadable")))
    app = create_app(tmp_path)
    app.config.update(BYPASS_ONBOARDING=True, LOCAL_SEARCH=True)
    _job(tmp_path, source_url=SHORT_LINK, requisition="JR1234")
    return app.test_client()


def test_prepare_application_fetches_the_posting_and_pay_itself(tmp_path, monkeypatch):
    client = _live(tmp_path, monkeypatch, on_board=True)
    page = client.get("/jobs/a1").get_data(as_text=True)
    assert 'title="Add the full job description first">Prepare Application' not in page

    answer = client.post("/jobs/a1/decision", data={"decision": "apply"}, headers={"Origin": "http://localhost"})

    assert answer.status_code == 302 and "/prepare" in answer.headers["Location"]
    assert read_json(tmp_path / "03_job_queue" / "apply" / "a1.json")["compensation"] == "$70,000-$90,000/year"


def test_a_posting_gone_from_the_board_says_so_and_nothing_is_built(tmp_path, monkeypatch):
    client = _live(tmp_path, monkeypatch, on_board=False)
    page = client.post("/jobs/a1/decision", data={"decision": "apply"}, headers={"Origin": "http://localhost"},
                       follow_redirects=True).get_data(as_text=True)
    assert "probably been removed" in page
    assert (tmp_path / "03_job_queue" / "new" / "a1.json").is_file()


def test_an_outdated_score_is_sent_to_be_scored_again(tmp_path):
    _job(tmp_path, state="saved", pre_application_match=MATCH)
    enrich_job_snapshot(tmp_path, read_json(tmp_path / "03_job_queue" / "saved" / "a1.json"), POSTING, "test")

    assert [j["job_id"] for j in scoring_queue._eligible(tmp_path)] == ["a1"]


def _drive(tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.setenv("IFAC_GOOGLE_DRIVE_INBOX", str(drive))
    return drive


def _answer(drive, request, name):
    rows = [{"job_id": j["job_id"], "source_url": j["source_url"], "score": 80, "recommendation": "APPLY",
             "strengths": ["s"], "gaps": [], "risks": [], "rationale": name} for j in request["jobs"]]
    (drive / f"{name}_scoring_result.json").write_text(json.dumps(
        {"schema": scoring_queue.RESULT_SCHEMA, "request_id": request["request_id"], "results": rows}), encoding="utf-8")


def test_a_late_answer_about_older_text_is_never_recorded_as_a_score_of_the_new_text(tmp_path, monkeypatch):
    drive = _drive(tmp_path, monkeypatch)
    job = _job(tmp_path, state="saved", pre_application_match=MATCH)
    path = tmp_path / "03_job_queue" / "saved" / "a1.json"
    enrich_job_snapshot(tmp_path, job, POSTING, "test")
    scoring_queue.sync(tmp_path)
    first = read_json(drive / scoring_queue.REQUEST_NAME)

    enrich_job_snapshot(tmp_path, job, POSTING + " The employer added a requirement.", "test")
    scoring_queue.sync(tmp_path)                       # the posting changed while the task still had the old text
    second = read_json(drive / scoring_queue.REQUEST_NAME)
    assert "added a requirement" in second["jobs"][0]["description"]

    _answer(drive, first, "old")
    scoring_queue.sync(tmp_path)
    assert read_json(path)["pre_application_match"]["rationale"] == MATCH["rationale"]

    _answer(drive, second, "new")
    scoring_queue.sync(tmp_path)
    saved = read_json(path)
    assert saved["pre_application_match"]["rationale"] == "new"
    assert saved["pre_application_match_history"][0]["match"] == MATCH


def test_an_application_already_sent_is_not_scored_again(tmp_path):
    job = _job(tmp_path, state="apply", pre_application_match=MATCH)
    enrich_job_snapshot(tmp_path, job, POSTING, "test")
    write_json_atomic(tmp_path / "APPLIED" / application_folder_name(job) / "application_status.json", {"submitted": True})
    assert scoring_queue._eligible(tmp_path) == []


def test_an_answer_arriving_after_the_application_was_sent_changes_nothing(tmp_path, monkeypatch):
    drive = _drive(tmp_path, monkeypatch)
    job = _job(tmp_path, state="apply", pre_application_match=MATCH)
    path = tmp_path / "03_job_queue" / "apply" / "a1.json"
    enrich_job_snapshot(tmp_path, job, POSTING, "test")
    scoring_queue.sync(tmp_path)
    request = read_json(drive / scoring_queue.REQUEST_NAME)
    write_json_atomic(tmp_path / "APPLIED" / application_folder_name(job) / "application_status.json", {"submitted": True})
    before = read_json(path)

    _answer(drive, request, "late")
    result = scoring_queue.sync(tmp_path)

    assert read_json(path) == before and result["scored"] == 0 and result["waiting"] == 0
