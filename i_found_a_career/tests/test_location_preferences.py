"""Preferred places, entered through the real onboarding form, keep their own state. All people and places are invented or generic."""
import tempfile
import unittest
from pathlib import Path

from i_found_a_career.local_search import classify_location
from i_found_a_career.search_settings import settings_for
from i_found_a_career.storage import read_json, write_json_atomic
from i_found_a_career.webapp import create_app


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app = create_app(self.root)
        self.app.testing = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def onboard(self, locations, workplace=("onsite", "hybrid")):
        """Places saved the earlier way (before a search area was confirmed). Existing users keep them."""
        saved = {"target_roles": ["Nurse", "Clinic Coordinator"], "workplace": list(workplace), "exclude_titles": [],
                 "locations": [line.strip() for line in locations.splitlines() if line.strip()]}
        write_json_atomic(self.root / "00_profile" / "work_preferences.json", saved)
        return saved, settings_for(self.root)

    def verdict(self, settings, text):
        return classify_location(text, settings=settings)[0]


class OnboardingLocationTests(Base):
    def post(self, include_areas):
        return self.client.post("/onboarding/preferences", data={"target_roles": "Nurse", "workplace": ["onsite"], "zip": "95814",
                                                                 "miles": "5", "include_areas": include_areas, "confirm_area": "yes"})

    def test_a_city_and_state_stay_one_entry(self):
        self.assertEqual(self.post("Springfield, IL\r\nDecatur, Illinois\r\n").status_code, 302)
        saved = read_json(self.root / "00_profile" / "onboarding_state.json")["preferences"]["search_area"]
        self.assertEqual(saved["include_areas"], ["Springfield, IL", "Decatur, Illinois"])

    def test_two_places_on_one_line_are_refused_not_silently_dropped(self):
        self.assertIn(b"one per line", self.post("Portland, OR, Seattle, WA").data)

    def test_each_city_is_searched_on_usajobs(self):
        from i_found_a_career import local_search as ls
        _, s = self.onboard("Portland, OR\nSeattle, WA")
        asked = []

        class Browser:
            def usajobs_search(self, term, place):
                asked.append((term, place))
                return []

            def close(self):
                pass

        run = ls.Run(self.root, free_ram=lambda: 8.0, browser_factory=Browser, importer=lambda r: {}, env={}, sleep=lambda s: None)
        run.run_source(next(x for x in ls.SOURCES if x.runner == "usajobs"))
        self.assertIn(("nurse", "Seattle, WA"), asked)
        self.assertIn(("nurse", "Portland, OR"), asked)

    def test_one_city_does_not_accept_the_rest_of_its_state(self):
        _, s = self.onboard("Springfield, IL")
        self.assertEqual(self.verdict(s, "Springfield, IL"), "ok")
        self.assertEqual(self.verdict(s, "Springfield, Illinois"), "ok")
        for elsewhere in ("Chicago, Illinois", "Chicago, IL", "Springfield, MA"):
            self.assertEqual(self.verdict(s, elsewhere), "out", elsewhere)

    def test_two_states_are_both_accepted_and_not_crossed(self):
        _, s = self.onboard("Portland, OR\nSeattle, WA")
        for wanted in ("Portland, OR", "Portland, Oregon", "Seattle, WA", "Seattle, Washington", "United States, Washington, Seattle"):
            self.assertEqual(self.verdict(s, wanted), "ok", wanted)
        for crossed in ("Portland, ME", "Seattle, OR", "Spokane, WA"):
            self.assertEqual(self.verdict(s, crossed), "out", crossed)
        self.assertEqual(s.area_label, "Portland, OR or Seattle, WA")

    def test_search_requests_keep_each_city_with_its_state(self):
        _, s = self.onboard("Portland, OR\nSeattle, WA")
        self.assertEqual(s.rh_cities, ("portland-or", "seattle-wa"))
        self.assertEqual(s.usajobs_location, ("Portland, OR", "Seattle, WA"))
        self.assertEqual([p["LocationName"] for p in s.usajobs_api_places], ["Portland, OR", "Seattle, WA"])

    def test_a_county_and_a_whole_state_respect_the_state(self):
        _, s = self.onboard("Sample County, CA\nVermont")
        self.assertEqual(self.verdict(s, "Sample County, CA"), "ok")
        self.assertEqual(self.verdict(s, "Sample County, FL"), "out")
        self.assertEqual(self.verdict(s, "Burlington, VT"), "ok")

    def test_preferences_saved_by_the_comma_splitting_form_are_rejoined(self):
        write_json_atomic(self.root / "00_profile" / "work_preferences.json",
                          {"target_roles": ["Nurse"], "workplace": ["onsite"], "locations": ["Portland", "OR", "Seattle", "Washington"]})
        s = settings_for(self.root)
        self.assertEqual(self.verdict(s, "Seattle, WA"), "ok")
        self.assertEqual(self.verdict(s, "Eugene, OR"), "out")


if __name__ == "__main__":
    unittest.main()


class ResidenceTests(Base):
    """Remote eligibility follows where the person lives, not where they are looking."""

    def live_in(self, residence, locations="Portland, OR"):
        write_json_atomic(self.root / "00_profile" / "verified_experience.json", {"identity": {"location": residence}})
        return self.onboard(locations, ("onsite", "remote"))[1]

    def test_a_remote_role_tied_to_the_searched_state_is_not_accepted_for_another_resident(self):
        for residence in ("Springfield, IL", "Springfield IL 62701", "Springfield, Illinois"):
            s = self.live_in(residence)
            for text in ("Remote, Oregon", "Remote - OR", "Oregon (Remote)"):
                self.assertEqual(self.verdict(s, text), "uncertain", (residence, text))
            for text in ("Remote, Illinois", "Remote - IL", "Remote - United States", "Remote", "Portland, OR"):
                self.assertEqual(self.verdict(s, text), "ok", (residence, text))

    def test_an_unknown_residence_is_never_assumed_from_the_search_places(self):
        s = self.live_in("")
        self.assertEqual(self.verdict(s, "Remote, Oregon"), "uncertain")
        self.assertEqual(self.verdict(s, "Remote - United States"), "ok")
        self.assertEqual(self.verdict(s, "Portland, OR"), "ok")

    def test_naming_the_united_states_does_not_open_another_states_remote_role(self):
        s = self.live_in("Springfield, IL")
        for text in ("Remote, Oregon, United States", "Oregon, USA (Remote)", "USA, Texas, Remote", "Remote (US), Arlington, VA or Richmond, VA"):
            self.assertEqual(self.verdict(s, text), "uncertain", text)
        for text in ("Remote - US; IL, OR", "Remote, Illinois, United States", "Remote - United States (except Hawaii)",
                     "Remote - United States, excluding Alaska and Hawaii", "Remote (in the US)", "Remote - US or Canada", "Remote, United States"):
            self.assertEqual(self.verdict(s, text), "ok", text)
        self.assertEqual(self.verdict(s, "Remote - United States (except Illinois)"), "out")


def test_remote_jobs_in_any_other_country_are_out():
    """2026-12-28: "Spain / Spain" marked remote was shown, because only a short list of countries was rejected."""
    from i_found_a_career.local_search import classify_locations
    from i_found_a_career.search_settings import derive, SearchSettings
    import dataclasses
    s = SearchSettings(**{f.name: _blank(f) for f in dataclasses.fields(SearchSettings)})
    s = dataclasses.replace(s, home_state="california", home_state_codes=("ca",), allow_remote=True, allow_local=True, area_terms=("sacramento county",))
    for text in ("Spain / Spain", "Madrid, Spain / ESP Work at Home", "Portugal", "France / France", "Tel Aviv, Israel", "Remote - Japan"):
        assert classify_locations(text, settings=s, workplace="remote")[0] == "out", text
    for text in ("US / US", "United States", "Remote", "Albuquerque, New Mexico", "Spain / United States"):
        assert classify_locations(text, settings=s, workplace="remote")[0] != "out", text


def _blank(f):
    return "" if "str" == str(f.type) else True if "bool" in str(f.type) else ()
