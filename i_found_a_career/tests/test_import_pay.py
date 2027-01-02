"""The scheduled import asks the posting's own source for pay the shortlist left out. No network."""
import json
import sys

from i_found_a_career import enrich, fetcher, inbox, local_search, pay
from i_found_a_career.job_snapshot import snapshot_description
from i_found_a_career.webapp import create_app
from i_found_a_career.preparation_queue import preparation_prompt, request_preparation
from i_found_a_career.storage import application_folder_name, read_json

URL = "https://co.wd1.myworkdayjobs.com/en-US/careers/job/USA-California-Santa-Ana/Financial-Analyst_R1"


class Http:
    def get_json(self, url, **kw):
        return {"jobPostingInfo": {"jobDescription": "<p>" + "Reporting duties and requirements. " * 30
                                   + "</p><p>Pay Range: $64,300.00 - $85,700.00 Annually</p>"}}


def test_scheduled_import_fills_pay_the_shortlist_left_out(tmp_path, monkeypatch):
    incoming = tmp_path / "09_job_inbox" / "incoming"
    incoming.mkdir(parents=True)
    (incoming / "2027-01-01_morning_shortlist.json").write_text(json.dumps({
        "schema_version": 1, "run_date": "2027-01-01", "generated_at": "2027-01-01T08:00:00-08:00", "producer": "chatgpt_morning_job_shortlist_google_drive",
        "jobs": [{"title": "Financial Analyst", "company": "Co", "location": "Santa Ana, CA", "compensation": "Not listed",
                  "requisition": "R1", "source_url": URL, "description": "A short summary without pay."}]}), encoding="utf-8")
    monkeypatch.setattr(local_search, "Http", Http)
    monkeypatch.setattr(sys, "argv", ["inbox", "--root", str(tmp_path)])

    assert inbox.main() == 0

    (record,) = (tmp_path / "03_job_queue" / "new").glob("*.json")
    assert read_json(record)["compensation"] == "$64,300-$85,700/year"


def test_application_prompt_carries_the_full_posting_and_its_pay(tmp_path, monkeypatch):
    test_scheduled_import_fills_pay_the_shortlist_left_out(tmp_path, monkeypatch)
    (record,) = (tmp_path / "03_job_queue" / "new").glob("*.json")

    request_preparation(tmp_path, read_json(record), False)

    prompt = preparation_prompt(tmp_path, record.stem)
    assert "Reporting duties and requirements." in prompt
    assert '"compensation": "$64,300-$85,700/year"' in prompt
    original = (tmp_path / "03_job_queue" / "records" / record.stem / "job_description.txt").read_text(encoding="utf-8")
    assert original.strip() == "A short summary without pay."        # first-seen evidence is kept


def test_the_employers_posting_wins_even_when_shorter_than_the_summary(tmp_path, monkeypatch):
    summary = "A long summary of the role. " * 100
    job = _imported(tmp_path, monkeypatch, summary)
    assert "Reporting duties" in snapshot_description(tmp_path, job)


def test_a_listing_page_is_never_stored_as_the_posting(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "read_description", lambda *a, **k: "Financial Analyst $50,000 - $60,000 other jobs " * 900)
    job = _imported(tmp_path, monkeypatch, "Short summary.", url="https://jobs.example.test/list")
    assert snapshot_description(tmp_path, job) == "Short summary."


def test_the_apps_own_finds_are_not_refetched(tmp_path, monkeypatch):
    job = _imported(tmp_path, monkeypatch, "Short summary.", url="https://jobs.example.test/x")
    record = tmp_path / "03_job_queue" / "new" / f"{job['job_id']}.json"
    record.write_text(json.dumps({**job, "discovered_by": "local_board_search", "source_url": URL}), encoding="utf-8")

    assert enrich.full_postings(tmp_path, Http()) == {"added": 0, "failed": 0}


def test_a_job_already_applied_for_is_left_as_it_was(tmp_path, monkeypatch):
    sent = tmp_path / "APPLIED" / "earlier"
    sent.mkdir(parents=True)
    (sent / "application_status.json").write_text('{"job_id": "other", "submitted": true}', encoding="utf-8")
    (sent / "job_metadata.json").write_text('{"requisition": "R1"}', encoding="utf-8")

    job = _imported(tmp_path, monkeypatch, "Short summary.")

    assert snapshot_description(tmp_path, job) == "Short summary."


def test_several_pay_ranges_are_shown_not_dropped():
    got = pay.read_pay("Base salary ranges: Newport Beach: $103,140 - $126,060. Omaha: $89,010 - $108,790 per year.")
    assert got["compensation"] == "" and "$103,140-$126,060" in got["listed"] and "$89,010-$108,790" in got["listed"]


def test_rebuild_keeps_the_old_documents(tmp_path, monkeypatch):
    job = _imported(tmp_path, monkeypatch, "Short summary.")
    old = tmp_path / "APPLIED" / application_folder_name(job)
    old.mkdir(parents=True)
    (old / "resume.docx").write_text("old", encoding="utf-8")
    app = create_app(tmp_path)
    app.config["BYPASS_ONBOARDING"] = True

    app.test_client().post(f"/jobs/{job['job_id']}/rebuild")

    assert not old.exists()
    assert [p.read_text(encoding="utf-8") for p in (tmp_path / "04_applications" / "previous").glob("*/resume.docx")] == ["old"]


def _imported(root, monkeypatch, description, url=URL):
    incoming = root / "09_job_inbox" / "incoming"
    incoming.mkdir(parents=True)
    (incoming / "2027-01-01_morning_shortlist.json").write_text(json.dumps({
        "schema_version": 1, "run_date": "2027-01-01", "generated_at": "2027-01-01T08:00:00-08:00",
        "producer": "chatgpt_morning_job_shortlist_google_drive",
        "jobs": [{"title": "Financial Analyst", "company": "Co", "location": "Santa Ana, CA", "compensation": "Not listed",
                  "requisition": "R1", "source_url": url, "description": description}]}), encoding="utf-8")

    class Source(Http):
        def get(self, url, **kw):
            return "<html></html>"

    monkeypatch.setattr(local_search, "Http", Source)
    monkeypatch.setattr(sys, "argv", ["inbox", "--root", str(root)])
    assert inbox.main() == 0
    (record,) = (root / "03_job_queue" / "new").glob("*.json")
    return read_json(record)
