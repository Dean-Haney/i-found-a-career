"""The saved ZIP + distance + Include remote drive both the queries and the filtering. Uses the bundled Census files; no network."""
import json

from i_found_a_career import geo
from i_found_a_career.local_search import classify_locations
from i_found_a_career.search_settings import settings_for
from i_found_a_career.webapp import create_app


def install(tmp_path, code="95814", miles=25, remote=True):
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
    assert geo.save(tmp_path, code, str(miles), remote) == ""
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


def test_bad_input_is_refused(tmp_path):
    assert geo.save(tmp_path, "abc", "25", True) and geo.save(tmp_path, "95814", "0", True)
    assert geo.saved(tmp_path) == {}


def test_page_controls_and_lists(tmp_path):
    install(tmp_path)
    for name, location in (("near", "Davis, CA"), ("far", "Spain / Spain"), ("unsure", "US / US")):
        folder = tmp_path / "03_job_queue" / "new"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.json").write_text(json.dumps({"job_id": name, "title": name.upper() + " ROLE", "company": "Co",
                                                         "location": location, "status": "new", "created_at": "2026-12-28T00:00:00+00:00"}), encoding="utf-8")
    client = create_app(tmp_path).test_client()
    page = client.get("/").get_data(as_text=True)
    assert 'name="zip" value="95814"' in page and "Include remote" in page and "1 listed jobs outside" in page
    assert "NEAR ROLE" in page and "FAR ROLE" not in page
    assert page.index("Check eligibility") < page.index("UNSURE ROLE") and page.index("NEAR ROLE") < page.index("Check eligibility")
    assert (tmp_path / "03_job_queue" / "new" / "far.json").is_file()
    reply = client.post("/location-settings", data={"zip": "95814", "miles": "40"}, headers={"Origin": "http://localhost"})
    assert reply.status_code == 302 and geo.saved(tmp_path) == {"zip": "95814", "miles": 40, "include_remote": False}
