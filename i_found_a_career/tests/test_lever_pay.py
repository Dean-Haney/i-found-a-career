"""Lever keeps pay outside the description fields; such postings were stored as 'Not listed'. Invented employer. No network."""
import json

from i_found_a_career.local_search import Run, lever_pay
from i_found_a_career.webapp import create_app

RANGE = {"min": 52200, "max": 65300, "currency": "USD", "interval": "per-year-salary"}
PAY_TEXT = "The US base salary range for this position is $52,200 to $65,300 + Performance based bonus, and fulltime benefits. Overtime Eligible"


def test_pay_and_bonus_are_captured():
    class Http:
        def get_json(self, url):
            return [{"text": "Solutions Analyst", "categories": {"location": "Remote, USA"}, "hostedUrl": "https://jobs.lever.co/x/1",
                     "descriptionPlain": "Duties.", "additionalPlain": "Benefits.", "salaryRange": RANGE, "salaryDescriptionPlain": PAY_TEXT}]

    run = Run.__new__(Run)
    run.http = Http()
    run._board_company = lambda *a: "Example Health"
    posting, = run._lever("x")
    assert posting.compensation == "$52,200 - $65,300 per year"
    assert "Performance based bonus" in posting.description and "Overtime Eligible" in posting.description


def test_pay_forms():
    assert lever_pay(None) == "" and lever_pay({}) == ""
    assert lever_pay({"min": 25.5, "max": 25.5, "currency": "USD", "interval": "per-hour-wage"}) == "$25.50 per hour"


def test_unscored_finds_are_listed_apart(tmp_path):
    (tmp_path / "00_profile").mkdir(parents=True)
    (tmp_path / "config").mkdir()
    (tmp_path / "00_profile" / "verified_experience.json").write_text(json.dumps({"identity": {"name": "T"}, "experience": [{"employer": "E"}]}), encoding="utf-8")
    (tmp_path / "config" / "agent_config.json").write_text("{}", encoding="utf-8")
    folder = tmp_path / "03_job_queue" / "new"
    folder.mkdir(parents=True)
    score = {"score": 80, "recommendation": "APPLY", "strengths": [], "gaps": [], "risks": [], "rationale": "r"}
    for name, extra in (("scored", {"pre_application_match": score, "discovered_by": "chatgpt_morning_job_shortlist_google_drive"}),
                        ("found", {"discovered_by": "local_board_search"})):
        (folder / f"{name}.json").write_text(json.dumps({"job_id": name, "title": name.upper() + " ROLE", "company": "Co", "location": "Remote",
                                                         "status": "new", "created_at": "2026-12-28T00:00:00+00:00", **extra}), encoding="utf-8")
    client = create_app(tmp_path).test_client()
    page = client.get("/").get_data(as_text=True)
    assert page.index("SCORED ROLE") < page.index("Found, not scored yet (1)") < page.index("FOUND ROLE")
    assert client.get("/api/summary").get_json()["counts"]["Active"] == 1
    assert client.get("/jobs/found").status_code == 200
