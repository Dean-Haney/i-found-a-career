"""The confirmed search area (home ZIP + distance, plus named cities or counties) drives the queries and the filtering. Uses the bundled Census files; no network."""
import json

from i_found_a_career import geo
from i_found_a_career.feedback import build as build_feedback
from i_found_a_career.local_search import classify_locations, job_verdict
from i_found_a_career.pre_application_scoring import reviewed_examples
from i_found_a_career.search_settings import settings_for
from i_found_a_career.webapp import create_app


def install(tmp_path, code="95814", miles=25, remote=True, **extra):
    (tmp_path / "00_profile").mkdir(parents=True, exist_ok=True)
    (tmp_path / "00_profile" / "work_preferences.json").write_text(json.dumps(
        {"target_roles": ["Data Analyst"], "preferred_locations": ["Sacramento County, California"],
         "preferred_workplace": ["onsite", "hybrid", "remote"]}), encoding="utf-8")
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "search_settings.json").write_text(json.dumps(
        {"public_agencies": {"davis": "City of Davis", "sac": "County of Sacramento"}}), encoding="utf-8")
    (tmp_path / "00_profile" / "verified_experience.json").write_text(json.dumps(
        {"identity": {"name": "Test Person"}, "experience": [{"employer": "Example"}]}), encoding="utf-8")
    (tmp_path / "config" / "agent_config.json").write_text("{}", encoding="utf-8")
    area, problem = geo.check_area({"zip": code, "miles": str(miles), "include_remote": remote, **extra})
    assert problem == ""
    geo.save(tmp_path, area)
    return settings_for(tmp_path)


def verdict(text, settings, **kw):
    return classify_locations(text, settings=settings, **kw)[0]


def test_distance(tmp_path):
    s = install(tmp_path)
    for text in ("Davis, CA", "Roseville, California", "CA - Folsom", "United States of America, California, West Sacramento"):
        assert verdict(text, s) == "ok", text
    for text in ("San Diego, CA", "Fresno, CA", "New York, NY", "Spain / Spain"):
        assert verdict(text, s) == "out", text
    for text in ("", "US / US", "Sacramento County", "California", "Davis", "2 Locations"):
        assert verdict(text, s) == "uncertain", text
    assert verdict("Davis, CA", install(tmp_path, miles=2)) == "out"


def test_remote(tmp_path):
    s = install(tmp_path)
    assert verdict("Remote - United States", s) == "ok"
    assert verdict("Remote, California", s) == "ok"
    assert verdict("Remote", s) == "uncertain"
    assert verdict("US / US", s, workplace="remote") == "ok"
    for text in ("Spain / Spain", "Madrid, Spain / ESP Work at Home", "Remote - India"):
        assert verdict(text, s, workplace="remote") == "out", text
    assert verdict("Remote - Texas", s) == "uncertain"
    off = install(tmp_path, remote=False)
    assert verdict("Remote - United States", off) == "out"


def test_queries_follow_the_zip(tmp_path):
    s = install(tmp_path, code="10001", miles=10)
    assert s.home_state == "new york" and s.rh_cities[0] == "new-york-ny" and all(c.endswith("-ny") for c in s.rh_cities)
    assert s.usajobs_location == "New York, New York"
    assert s.usajobs_api_places[0] == {"LocationName": "New York, New York", "Radius": "10"}
    assert s.calcareers_terms == () and s.public_agencies == {}
    assert any("NOT COVERED" in n for n in s.coverage_notes)
    near = install(tmp_path, miles=25)
    assert near.calcareers_terms and set(near.public_agencies) == {"davis", "sac"} and near.rh_cities[0].endswith("-ca")


def test_named_counties_and_cities_add_to_the_distance(tmp_path):
    s = install(tmp_path, miles=2, include_areas="Fresno County, CA\nDavis")
    for text in ("Fresno, CA", "Fresno County, California", "Davis, CA", "Clovis, California", "Sacramento, CA"):
        assert verdict(text, s) == "ok", text
    for text in ("San Diego, CA", "Roseville, CA", "Fresno County, Texas"):
        assert verdict(text, s) != "ok", text
    assert any(p["LocationName"].startswith("Fresno") for p in s.usajobs_api_places)


def test_relocation_and_permitted_countries_go_to_review(tmp_path):
    s = install(tmp_path, relocate=True, other_countries="Canada")
    assert verdict("New York, NY", s) == "uncertain"
    assert verdict("Toronto, Canada", s) == "uncertain"
    assert verdict("Spain / Spain", s) == "out"


def test_description_limits_a_remote_job(tmp_path):
    s = install(tmp_path)
    def of(text):
        return job_verdict({"location": "Remote - United States", "description": text}, s)[0]
    assert of("You will travel to the office a few times a year.") == "ok"
    assert of("Candidates must reside in Texas or Florida.") == "uncertain"
    assert of("You must be located in California.") == "ok"
    assert of("This position is remote for candidates living in North America.") == "ok"
    assert of("Applicants must be based in India.") == "out"
    assert of("Expect 3 days per week in the office.") == "uncertain"
    assert of("This position is remote, candidate must reside in MST or PST time zones.") == "ok"
    assert of("Candidates must reside in Eastern time zones.") == "uncertain"
    assert verdict("IN - Hyderabad / IN - Chennai", s) == "out"


def test_a_resume_address_is_not_a_search_area(tmp_path):
    (tmp_path / "00_profile").mkdir(parents=True)
    (tmp_path / "00_profile" / "work_preferences.json").write_text(json.dumps({"target_roles": ["Data Analyst"]}), encoding="utf-8")
    (tmp_path / "00_profile" / "verified_experience.json").write_text(json.dumps({"identity": {"location": "Davis, CA"}}), encoding="utf-8")
    s = settings_for(tmp_path)
    assert s.places == () and verdict("Davis, CA", s) == "uncertain" and verdict("Fresno, CA", s) == "uncertain"


def test_bad_input_is_refused(tmp_path):
    for bad in ({"zip": "abc", "miles": "25"}, {"zip": "95814", "miles": "0"}, {"zip": "95814", "miles": "5", "include_areas": "Nowhereville, CA"}):
        assert geo.check_area(bad)[1], bad
    assert geo.saved(tmp_path) == {}


def test_only_approved_examples_reach_the_model(tmp_path):
    folder = tmp_path / "00_profile" / "reviewed_examples"
    folder.mkdir(parents=True)
    (folder / "a.json").write_text(json.dumps({"approved": True, "situation": "A", "lesson": "keep this"}), encoding="utf-8")
    (folder / "b.json").write_text(json.dumps({"situation": "B", "lesson": "never this"}), encoding="utf-8")
    text = "\n".join(reviewed_examples(tmp_path))
    assert "keep this" in text and "never this" not in text


def test_settings_page_and_lists(tmp_path):
    install(tmp_path)
    for name, location in (("near", "Davis, CA"), ("far", "Spain / Spain"), ("unsure", "US / US")):
        folder = tmp_path / "03_job_queue" / "new"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.json").write_text(json.dumps({"job_id": name, "title": name.upper() + " ROLE", "company": "Co",
                                                         "location": location, "status": "new", "created_at": "2026-12-28T00:00:00+00:00"}), encoding="utf-8")
    client = create_app(tmp_path).test_client()
    page = client.get("/").get_data(as_text=True)
    assert 'name="zip"' not in page and "Settings</a>" in page
    assert "NEAR ROLE" in page and "FAR ROLE" not in page
    assert page.index("NEAR ROLE") < page.index("Needs review (1)") < page.index("UNSURE ROLE")
    assert client.get("/api/summary").get_json()["counts"]["Active"] == 1
    assert (tmp_path / "03_job_queue" / "new" / "far.json").is_file()
    assert 'name="zip" value="95814"' in client.get("/settings").get_data(as_text=True)
    origin = {"Origin": "http://localhost"}
    assert client.post("/settings", data={"zip": "95814", "miles": "40", "workplace": ["onsite"]}, headers=origin).status_code == 400
    reply = client.post("/settings", data={"zip": "95814", "miles": "40", "workplace": ["onsite"], "confirm_area": "yes"}, headers=origin)
    area = geo.saved(tmp_path)
    assert reply.status_code == 302 and area["miles"] == 40 and area["include_remote"] is False
    record = json.loads((tmp_path / "00_profile" / "work_preferences.json").read_text(encoding="utf-8"))
    assert record["target_roles"] == ["Data Analyst"] and "preferred_locations" not in record
    assert list((tmp_path / "00_profile" / "versions").glob("work_preferences.before_*.json"))
    assert build_feedback(tmp_path)["search_preferences"]["home_zip"] == "95814"
