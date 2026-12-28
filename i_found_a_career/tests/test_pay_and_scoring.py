"""Missing pay is read from captured text or the posting's source, only into empty fields; queued scores attach once. No network."""
import json

import pytest

from i_found_a_career import enrich, pay, scoring_queue
from i_found_a_career.storage import read_json


@pytest.mark.parametrize("text, expected", [
    ("The US base salary range for this position is $52,200 to $65,300 + Performance based bonus, and fulltime benefits.", "$52,200-$65,300/year"),
    ("Pay Range: $70,100.00 - $126,200.00 per year", "$70,100-$126,200/year"),
    ("Salary Range: $134,256 -$140,400/year", "$134,256-$140,400/year"),
    ("The rate is $25.50 - $30 per hour.", "$25.50-$30/hour"),
    ("Pay Range: $53.94 - $86.30 Scheduled Weekly Hours: 40", "$53.94-$86.30"),
    ("Annual compensation starting at $100,000, depending on experience.", "$100,000/year"),
    ("The Salary Range for the role is $57,784.00 - $85,000.00 per year. Minimum wage: Seattle: $21.30/hour.", "$57,784-$85,000/year"),
    ("Pay rate $25/hour ($52,000 annually).", "$52,000/year"),
    ("We offer a pay range of $8\u2011to\u2011$65 per hour.", "$8-$65/hour"),
])
def test_stated_pay_is_read(text, expected):
    got = pay.read_pay(text)
    assert (got["status"], got["compensation"]) == ("found", expected)


@pytest.mark.parametrize("text, status", [
    ("You may earn a $5,000 sign-on bonus.", "absent"),
    ("Tuition reimbursement of up to $5,250 during the first year.", "absent"),
    ("We manage over $50 billion of assets and $180B of AUM.", "absent"),
    ("This employer does not publish a salary. Third-party job boards show $75,000-$90,000.", "absent"),
    ("Competitive pay and great benefits.", "absent"),
    ("Remote USA $177,800 — $222,200 USD", "ambiguous"),
    ("United States of America (Exempt) $83,426 - $114,712 - $145,997", "ambiguous"),
    ("Annual base salary for Canada ranging from CAD $125,200 to $195,600.", "ambiguous"),
    ("Annual salary: California: $110,343-$129,816. New York City: $100,312-$118,014.", "ambiguous"),
    ("Salary determined by experience and location: California: $110,343-$129,816. DC Metro Area and the surrounding counties including all of its suburbs: $100,312-$118,014.", "ambiguous"),
    ("Salary: $84,104-$134,543 for candidates based in Alaska.", "ambiguous"),
])
def test_other_amounts_are_not_pay(text, status):
    got = pay.read_pay(text)
    assert got["status"] == status and got["compensation"] == "", got


def test_bonus_and_overtime_are_kept_apart():
    got = pay.read_pay("Base salary $60,000 - $70,000 per year. Eligible for an annual performance bonus. Overtime eligible.")
    assert got["compensation"] == "$60,000-$70,000/year" and "bonus" in got["bonus"] and "Overtime" in got["overtime"]


def job(root, job_id, **extra):
    data = {"job_id": job_id, "title": job_id, "company": "Co", "location": "Remote - United States", "status": "new",
            "created_at": "2026-12-28T00:00:00+00:00", "first_seen": "2026-12-28", "compensation": "Not listed",
            "source_url": f"https://jobs.lever.co/co/{job_id}", "description": "Duties and requirements. " * 30, **extra}
    folder = root / "03_job_queue" / "new"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{job_id}.json").write_text(json.dumps(data), encoding="utf-8")
    return data


class Http:
    def __init__(self):
        self.asked = []

    def get_json(self, url):
        self.asked.append(url)
        if url.endswith("/structured"):
            return {"salaryRange": {"min": 52200, "max": 65300, "currency": "USD", "interval": "per-year-salary"}}
        if url.endswith("/none"):
            return {"descriptionPlain": "No figures here."}
        raise ValueError("HTTP 500")


def test_records_are_repaired_field_by_field(tmp_path):
    job(tmp_path, "intext", description="Salary range: $80,000 - $95,000 per year. " + "Duties. " * 80, status_note="keep")
    job(tmp_path, "structured")
    job(tmp_path, "none")
    job(tmp_path, "broken")
    complete = job(tmp_path, "complete", compensation="$1/hour")
    http = Http()
    counts = enrich.from_sources(tmp_path, http)
    assert counts == {"filled": 2, "confirmed_absent": 1, "ambiguous": 0, "failed": 1, "pending": 0}
    queue = tmp_path / "03_job_queue" / "new"
    got = read_json(queue / "intext.json")
    assert got["compensation"] == "$80,000-$95,000/year" and got["status_note"] == "keep" and got["created_at"] == "2026-12-28T00:00:00+00:00"
    assert read_json(queue / "structured.json")["compensation"] == "$52,200 - $65,300 per year"
    assert read_json(queue / "complete.json") == complete
    assert not any(u.endswith(("/intext", "/complete")) for u in http.asked)
    assert len((tmp_path / enrich.LOG).read_text(encoding="utf-8").splitlines()) == 2
    assert list((tmp_path / enrich.BACKUPS).glob("*.zip"))
    again = Http()
    enrich.from_sources(tmp_path, again)
    assert again.asked == []                                      # filled, confirmed absent, and a failure waiting for its retry


SCORE = {"score": 80, "recommendation": "APPLY", "strengths": ["s"], "gaps": [], "risks": [], "rationale": "r"}


def test_scores_attach_once_and_only_when_valid(tmp_path, monkeypatch):
    inbox = tmp_path / "drive"
    inbox.mkdir()
    monkeypatch.setenv("IFAC_GOOGLE_DRIVE_INBOX", str(inbox))
    for name in ("good", "wrong", "other"):
        job(tmp_path, name, discovered_by="local_board_search")
        from i_found_a_career.job_snapshot import capture_job_snapshot
        data = read_json(tmp_path / "03_job_queue" / "new" / f"{name}.json")
        capture_job_snapshot(tmp_path, data, data["description"], "scheduler_payload")
    assert scoring_queue.sync(tmp_path)["waiting"] == 3
    request = read_json(inbox / scoring_queue.REQUEST_NAME)
    url = {j["job_id"]: j["source_url"] for j in request["jobs"]}
    (inbox / "2026-12-29_scoring_result.json").write_text(json.dumps({"schema": scoring_queue.RESULT_SCHEMA, "request_id": request["request_id"], "results": [
        {"job_id": "good", "source_url": url["good"], **SCORE},
        {"job_id": "wrong", "source_url": url["wrong"], **{**SCORE, "recommendation": "PASS"}},
        {"job_id": "other", "source_url": "https://example.test/else", **SCORE},
        {"job_id": "never_asked", "source_url": "x", **SCORE}]}), encoding="utf-8")
    first = scoring_queue.sync(tmp_path)
    assert (first["scored"], first["rejected"], first["ignored"]) == (1, 2, 1)
    saved = read_json(tmp_path / "03_job_queue" / "new" / "good.json")
    assert saved["pre_application_match"]["score"] == 80 and saved["status"] == "new"
    assert not read_json(tmp_path / "03_job_queue" / "new" / "wrong.json").get("pre_application_match")
    second = scoring_queue.sync(tmp_path)
    assert (second["scored"], second["rejected"]) == (0, 0) and second["waiting"] == 2


def test_batches_advance_and_a_rewritten_request_keeps_earlier_answers(tmp_path, monkeypatch):
    from i_found_a_career.job_snapshot import capture_job_snapshot
    inbox = tmp_path / "drive"
    inbox.mkdir()
    monkeypatch.setenv("IFAC_GOOGLE_DRIVE_INBOX", str(inbox))
    queue = tmp_path / "03_job_queue" / "new"
    for n in range(12):
        data = job(tmp_path, f"j{n:02}", discovered_by="local_board_search")
        capture_job_snapshot(tmp_path, data, data["description"], "scheduler_payload")
    assert scoring_queue.sync(tmp_path)["waiting"] == 10
    first = read_json(inbox / scoring_queue.REQUEST_NAME)
    passed = tmp_path / "03_job_queue" / "passed"
    passed.mkdir()
    gone = first["jobs"][0]["job_id"]
    (queue / f"{gone}.json").rename(passed / f"{gone}.json")          # the user passes one while the task is scoring
    scoring_queue.sync(tmp_path)
    assert read_json(inbox / scoring_queue.REQUEST_NAME)["request_id"] != first["request_id"]
    (inbox / "2026-12-29_scoring_result.json").write_text(json.dumps({
        "schema": scoring_queue.RESULT_SCHEMA, "request_id": first["request_id"],
        "results": [{"job_id": j["job_id"], "source_url": j["source_url"], **SCORE} for j in first["jobs"][1:]]}), encoding="utf-8")
    done = scoring_queue.sync(tmp_path)                                # state comes from disk, as after a restart
    assert done["scored"] == 9 and done["waiting"] == 2
    second = read_json(inbox / scoring_queue.REQUEST_NAME)
    assert not {j["job_id"] for j in second["jobs"]} & {j["job_id"] for j in first["jobs"]}
