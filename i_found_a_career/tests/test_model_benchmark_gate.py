"""The benchmark's quiet-hours gate and fixture sanity. No model is called."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import model_benchmark as mb  # noqa: E402
import synthetic_fixture as fx  # noqa: E402


class QuietHoursGateTests(unittest.TestCase):
    def cfg(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "machine.json"
        path.write_text(json.dumps({"quiet_hours": {"timezone": "America/Los_Angeles", "start": "06:20", "end": "13:15", "weekdays_only": True}}), encoding="utf-8")
        return path

    def at(self, y, m, d, hh, mm):  # inputs are UTC
        return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)

    def test_monday_noon_pacific_is_blocked(self):  # 2026-12-21 20:00 UTC = 12:00 PST Monday
        self.assertIn("quiet hours", mb.in_quiet_hours(self.cfg(), self.at(2026, 12, 21, 20, 0)))

    def test_edges(self):
        c = self.cfg()
        self.assertEqual(mb.in_quiet_hours(c, self.at(2026, 12, 21, 21, 15)), "")      # 13:15 PST: window is [start, end)
        self.assertIn("quiet", mb.in_quiet_hours(c, self.at(2026, 12, 21, 21, 14)))    # 13:14 PST
        self.assertEqual(mb.in_quiet_hours(c, self.at(2026, 12, 21, 14, 19)), "")      # 06:19 PST
        self.assertIn("quiet", mb.in_quiet_hours(c, self.at(2026, 12, 21, 14, 20)))    # 06:20 PST

    def test_weekend_is_allowed_and_daylight_time_is_handled(self):
        c = self.cfg()
        self.assertEqual(mb.in_quiet_hours(c, self.at(2026, 12, 19, 20, 0)), "")       # Saturday noon
        self.assertIn("quiet", mb.in_quiet_hours(c, self.at(2026, 7, 15, 19, 0)))      # Wed 12:00 PDT (UTC-7)

    def test_unknown_timezone_without_database_fails_closed(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "m.json"
        path.write_text(json.dumps({"quiet_hours": {"timezone": "Nowhere/Land", "start": "06:20", "end": "13:15"}}), encoding="utf-8")
        with self.assertRaises(Exception):
            mb.in_quiet_hours(path, self.at(2026, 12, 21, 20, 0))


class FixtureTests(unittest.TestCase):
    def test_fixture_profile_is_self_consistent_and_synthetic(self):
        ids = [f["id"] for r in fx.PROFILE["experience"] for f in r["facts"]]
        self.assertEqual(len(ids), len(set(ids)))
        blob = json.dumps(fx.PROFILE) + json.dumps(fx.PREFERENCES)
        for token in ("the owner", "Owner"):
            self.assertNotIn(token, blob)

    def test_synthetic_prompt_sizes_match_the_real_range(self):
        work = mb.build_workloads(12000, 24800)
        self.assertTrue(26000 <= len(work["small"]["prompt"]) <= 29000, len(work["small"]["prompt"]))
        self.assertTrue(38000 <= len(work["large"]["prompt"]) <= 42000, len(work["large"]["prompt"]))


if __name__ == "__main__":
    unittest.main()
