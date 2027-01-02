"""The built-in search, scoring caps, Drive sync and résumé suggestions follow THIS user's information, not the author's.
All people, places and employers here are invented."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from i_found_a_career.webapp import create_app
from unittest import mock

from i_found_a_career import local_search as ls
from i_found_a_career import scoring_claims as sc
from i_found_a_career.cli import initialize
from i_found_a_career.onboarding import suggest_profile
from i_found_a_career.search_settings import settings_for
from i_found_a_career.storage import write_json_atomic

APP = Path(__file__).resolve().parents[1]
NURSE = {"target_roles": ["Registered Nurse", "Clinic Coordinator"], "workplace": ["onsite"], "locations": ["Springfield, IL"],
         "minimum_pay": "$30/hour", "exclude_titles": ["travel"]}
WRITER = {"target_roles": ["Technical Writer"], "workplace": ["remote"], "locations": ["Austin, TX"], "minimum_pay": "$83,200/year"}

RESUME = """Jordan Sample
Springfield, IL | jordan@example.com
Summary
Careful clinic professional.
Work Experience
Clinic Coordinator | Riverbend Health Services | Springfield, IL | Jan 2021 - Present
• Scheduled 30 patients a day.
• Trained two new front desk staff.
Nursing Assistant, Maple Care Group
June 2018 - December 2020
Recorded vital signs for residents.
Restocked supply rooms every shift.
Education
Associate of Science in Nursing, Lakeview Community College
Skills
Care: patient intake, scheduling, charting; CPR
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def settings(self, preferences):
        write_json_atomic(self.root / "00_profile" / "work_preferences.json", preferences)
        return settings_for(self.root)


class PreferenceTests(Base):
    def test_titles_and_places_come_from_the_user(self):
        s = self.settings(NURSE)
        self.assertEqual(ls.title_fit("Registered Nurse II", s), "named")
        self.assertIsNone(ls.title_fit("Travel Registered Nurse", s))
        self.assertIsNone(ls.title_fit("Data Analyst", s))
        self.assertEqual(ls.classify_location("Springfield, IL", settings=s)[0], "ok")
        self.assertEqual(ls.classify_location("Springfield, MA", settings=s)[0], "out")
        self.assertEqual(ls.classify_location("Riverton, CA", settings=s)[0], "out")
        self.assertEqual(ls.classify_location("Remote", settings=s)[0], "out")          # they did not ask for remote work

    def test_remote_only_and_home_state_eligibility(self):
        write_json_atomic(self.root / "00_profile" / "verified_experience.json", {"identity": {"location": "Austin, TX"}})
        s = self.settings(WRITER)
        self.assertEqual(ls.title_fit("Senior Technical Writer", s), "named")
        self.assertEqual(ls.classify_location("Austin, TX", settings=s)[0], "out")
        self.assertEqual(ls.classify_location("Remote, Texas", settings=s)[0], "ok")
        self.assertEqual(ls.classify_location("Remote, WA", settings=s)[0], "uncertain")

    def test_two_users_send_different_searches_and_no_California_source_elsewhere(self):
        nurse = self.settings(NURSE)
        self.assertEqual((nurse.rh_cities, nurse.calcareers_terms, nurse.public_agencies), (("springfield-il",), (), {}))
        self.assertEqual(nurse.usajobs_location, "Springfield, IL")
        self.assertEqual(self.settings(WRITER).usajobs_api_places, ({"RemoteIndicator": "True"},))

    def test_nothing_is_searched_without_preferences(self):
        s = settings_for(self.root)
        self.assertEqual((s.role_terms, s.rh_cities, s.usajobs_terms, s.calcareers_terms), ((), (), (), ()))
        self.assertIsNone(ls.title_fit("Data Analyst", s))

    def test_pay_points_follow_the_stated_target(self):
        s = self.settings(NURSE)
        self.assertEqual(sc.pay_choices("$30/hr", settings=s), {10})
        self.assertEqual(sc.pay_choices("$17/hr", settings=s), {0})
        self.assertEqual(sc.pay_choices("$90/hr", settings=self.settings({"target_roles": ["Cook"]})), {5})

    def test_a_private_override_wins_for_the_keys_it_names(self):
        write_json_atomic(self.root / "config" / "search_settings.json", {"area_label": "Greater Springfield", "unknown_key": 1})
        s = self.settings(NURSE)
        self.assertEqual((s.area_label, s.places), ("Greater Springfield", ("springfield, illinois",)))


class ResumeSuggestionTests(unittest.TestCase):
    def test_roles_education_and_skills_are_suggested(self):
        found = suggest_profile(RESUME)
        first, second = found["experience"]
        self.assertEqual((first["title"], first["employer"], first["location"]), ("Clinic Coordinator", "Riverbend Health Services", "Springfield, IL"))
        self.assertEqual(first["dates"], "Jan 2021 - Present")
        self.assertEqual([f["text"] for f in first["facts"]], ["Scheduled 30 patients a day.", "Trained two new front desk staff."])
        self.assertEqual((second["title"], second["employer"], len(second["facts"])), ("Nursing Assistant", "Maple Care Group", 2))
        self.assertEqual(found["education"], [{"degree": "Associate of Science in Nursing", "school": "Lakeview Community College"}])
        self.assertEqual(found["skills"], ["patient intake", "scheduling", "charting", "CPR"])

    def test_an_unreadable_resume_suggests_nothing(self):
        found = suggest_profile("just some words with no headings")
        self.assertFalse(any(found.values()))


@unittest.skipUnless(os.name == "nt", "Windows PowerShell script")
class DriveSyncTests(Base):
    def run_sync(self, *extra):
        env = {k: v for k, v in os.environ.items() if k != "IFAC_GOOGLE_DRIVE_INBOX"}
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(APP / "Sync-Google-Drive-Shortlist.ps1"),
                               "-ProjectRoot", str(self.root), *extra], capture_output=True, text=True, env=env, timeout=60)

    def test_an_unconfigured_drive_is_never_reported_as_connected(self):
        with mock.patch.dict(os.environ, {"IFAC_GOOGLE_DRIVE_INBOX": ""}):
            app = create_app(self.root)
            app.testing = True
            app.config["BYPASS_ONBOARDING"] = True
            app.config["LOCAL_SEARCH"] = False
            page = app.test_client().post("/refresh-jobs", follow_redirects=True)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"Google Drive is connected", page.data)

    def test_drive_is_optional(self):
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not configured", result.stdout)

    def test_the_configured_inbox_is_used_and_nothing_in_drive_is_removed(self):
        drive = self.root / "drive"
        inbox = drive / "inbox"
        inbox.mkdir(parents=True)
        for path in (drive / "family-photos.txt", inbox / "notes.txt"):
            path.write_text("keep me", encoding="utf-8")
        handoff = inbox / "2026-12-01_morning_shortlist.json"
        handoff.write_text(json.dumps({"schema_version": 1, "run_date": "2026-12-01", "generated_at": "2026-12-01T08:00:00", "jobs": []}), encoding="utf-8")
        write_json_atomic(self.root / "config" / "agent_config.json", {"google_drive_inbox": str(inbox)})
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "09_job_inbox" / "incoming" / handoff.name).exists(), result.stdout + result.stderr)
        for path in (drive / "family-photos.txt", inbox / "notes.txt", handoff):
            self.assertTrue(path.exists(), path)


if __name__ == "__main__":
    unittest.main()
