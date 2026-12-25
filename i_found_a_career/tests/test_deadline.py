"""Application-deadline detection and display. Synthetic data only; no network."""
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import synthetic_e2e as e2e  # noqa: E402

from i_found_a_career import deadline as dl  # noqa: E402
from i_found_a_career.storage import queue_file, read_json, write_json_atomic  # noqa: E402

UTC = timezone.utc
COUNTY = ("OPEN TO THE PUBLIC\nThis recruitment is open to the public for a minimum of five (5) business days and will close on "
          "Wednesday, December 02, 2026, at 11:59PM (PST). Applicants are encouraged to apply immediately.\n"
          "Opening Date: Nov 20, 2026\nAssessment deadline: Dec 1, 2026\n")


def at(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=UTC)


class DetectionTests(unittest.TestCase):
    def test_explicit_deadline_keeps_date_time_and_timezone_and_evidence(self):
        r = dl.detect(COUNTY)
        self.assertEqual((r["kind"], r["deadline_date"], r["deadline_time"], r["tz"], r["tz_stated"]), ("deadline", "2026-12-02", "23:59", "PST", True))
        self.assertIn("December 02, 2026", r["evidence"])

    def test_county_of_orange_example_is_deadline_passed_after_the_cutoff(self):
        view = dl.evaluate(dl.detect(COUNTY), at(2026, 12, 22, 20, 0))
        self.assertEqual((view["state"], view["label"]), ("passed", "DEADLINE PASSED · Dec 2, 2026"))

    def test_exact_cutoff_in_a_stated_zone(self):
        record = dl.detect(COUNTY)                      # 11:59 PM PST = 07:59 UTC on Dec 3; the 11:59 minute is still open
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 7, 58))["state"], "future")
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 7, 59, 59))["state"], "future")
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 8, 0, 0))["state"], "passed")
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 7, 58))["label"], "APPLY BY · Dec 2, 2026, 11:59 PM PST")

    def test_daylight_time_is_applied_for_a_generic_pacific_zone(self):
        record = dl.detect("Applications close Tuesday, June 2, 2026 at 5:00 p.m. Pacific.")
        self.assertEqual(record["tz"], "PT")
        self.assertEqual(dl.evaluate(record, at(2026, 6, 3, 0, 0))["state"], "future")        # 5:00 PM PDT = 00:00 UTC; the 5:00 minute is open
        self.assertEqual(dl.evaluate(record, at(2026, 6, 3, 0, 1))["state"], "passed")

    def test_date_only_deadline_never_invents_a_time(self):
        record = dl.detect("Closing Date: December 2, 2026")
        self.assertEqual((record["kind"], record["deadline_time"]), ("deadline", ""))
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 7, 59))["label"], "APPLY BY · Dec 2, 2026")      # still Dec 2 in Pacific
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 8, 0))["label"], "DEADLINE PASSED · Dec 2, 2026")

    def test_label_value_on_the_next_line_is_found(self):
        self.assertEqual(dl.detect("Closing Date:\nWednesday, December 02, 2026\n")["deadline_date"], "2026-12-02")

    def test_closure_notice_at_the_bottom_of_a_posting(self):
        record = dl.detect("Senior Analyst\n" + "Duties. " * 200 + "\n\nThis job posting has been closed.")
        view = dl.evaluate(record)
        self.assertEqual((record["kind"], view["state"], view["label"]), ("closed", "closed", "POSTING CLOSED"))
        self.assertIn("closed", record["evidence"])

    def test_open_until_filled_has_no_date_and_no_badge(self):
        view = dl.evaluate(dl.detect("This position is open until filled."))
        self.assertEqual((view["state"], view["label"]), ("open", ""))

    def test_missing_deadline_is_unknown_not_invented(self):
        record = dl.detect("Posted Nov 20, 2026. Start date January 4, 2027. Assessment deadline: Dec 1, 2026.")
        self.assertEqual(record["kind"], "none")
        self.assertEqual(dl.evaluate(record)["label"], "")

    def test_conflicting_deadlines_are_flagged_for_review(self):
        record = dl.detect("Closing Date: November 24, 2026\nApplication deadline: December 2, 2026")
        view = dl.evaluate(record)
        self.assertEqual((record["kind"], view["state"], view["label"]), ("ambiguous", "review", "DEADLINE UNCLEAR"))

    def test_the_same_deadline_written_twice_is_one_deadline_not_a_conflict(self):
        record = dl.detect("Closing Date 12/2/2026 11:59 PM Pacific\nThis recruitment will close on Wednesday, December 02, 2026, at 11:59PM (PST).")
        self.assertEqual((record["kind"], record["deadline_time"], record["tz"], record["conflict"]), ("deadline", "23:59", "PST", False))

    def test_different_times_on_the_same_day_are_a_conflict(self):
        self.assertEqual(dl.detect("Closing Date: Dec 2, 2026 at 5:00 PM PST\nApplications close Dec 2, 2026 at 11:59 PM PST")["kind"], "ambiguous")

    def test_a_deadline_with_open_until_filled_is_ambiguous(self):
        self.assertEqual(dl.detect("Closing date: December 2, 2026. Open until filled.")["kind"], "ambiguous")

    def test_structured_valid_through_is_used_only_when_the_text_has_no_deadline(self):
        self.assertEqual(dl.detect("No dates here.", valid_through="2026-12-02T00:00:00")["deadline_date"], "2026-12-02")
        self.assertEqual(dl.detect(COUNTY, valid_through="2026-01-01")["deadline_date"], "2026-12-02")


class StoredJobTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.job_id = e2e.make_synthetic_root(self.root, {"mode": "direct", "provider": "ollama"}, 6000)
        self.path = queue_file(self.root, self.job_id)

    def tearDown(self):
        self._tmp.cleanup()

    def _set(self, **fields):
        job = read_json(self.path)
        description = fields.get("description")
        job.update(fields)
        write_json_atomic(self.path, job)
        if description is not None:                    # the scanner reads the captured snapshot text first
            folder = self.root / "03_job_queue" / "records" / self.job_id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "job_description.txt").write_text(description, encoding="utf-8")
            (folder / "job_description_full.txt").unlink(missing_ok=True)

    def test_scan_adds_only_the_availability_record_and_never_changes_workflow(self):
        self._set(viewed_at="2026-12-22T01:00:00+00:00", description=COUNTY + "x " * 600)
        before = read_json(self.path)
        counts = dl.scan_stored_jobs(self.root, at(2026, 12, 22, 20, 0))
        after = read_json(self.path)
        self.assertEqual(counts["written"], 1)
        self.assertEqual(queue_file(self.root, self.job_id), self.path)                          # same queue, nothing moved
        self.assertEqual({k: v for k, v in after.items() if k != "availability"}, {k: v for k, v in before.items() if k != "availability"})
        self.assertEqual(after["availability"]["deadline_date"], "2026-12-02")
        self.assertEqual(dl.scan_stored_jobs(self.root, at(2026, 12, 22, 21, 0))["written"], 0)   # unchanged evidence is not rewritten

    def test_employer_page_evidence_beats_older_stored_text_and_the_change_is_flagged(self):
        self._set(source_url="https://example.test/job/1", availability=dl.detect("Closing Date: November 24, 2026"))

        class Page:
            html, text = "<html></html>", COUNTY
        counts = dl.recheck_jobs(self.root, at(2026, 12, 22, 20, 0), pause_s=0, fetch=lambda url: Page)
        record = read_json(self.path)["availability"]
        self.assertEqual((counts["updated"], record["source"], record["deadline_date"], record["conflict"], record["previous_deadline_date"]),
                         (1, "employer_page", "2026-12-02", True, "2026-11-24"))
        self.assertEqual(dl.scan_stored_jobs(self.root)["written"], 0)                           # older stored text never overwrites it

    def test_page_errors_are_never_treated_as_closure(self):
        self._set(source_url="https://example.test/job/1", description="Plain posting. " * 80)
        status_before = read_json(self.path)["status"]
        dl.scan_stored_jobs(self.root)

        def blocked(url):
            raise dl.fetcher_error("the site requires a human check or sign-in") if hasattr(dl, "fetcher_error") else RuntimeError("HTTP 403 sign-in required")
        counts = dl.recheck_jobs(self.root, at(2026, 12, 22, 20, 0), pause_s=0, fetch=blocked)
        record = read_json(self.path)["availability"]
        self.assertEqual(counts["errors"], 1)
        self.assertIn("403", record["fetch_error"])
        self.assertNotEqual(dl.evaluate(record)["state"], "closed")
        self.assertEqual(dl.evaluate(record)["label"], "")
        self.assertEqual(read_json(self.path)["status"], status_before)

    def test_rechecks_are_limited_and_cached(self):
        for n in range(4):
            job = read_json(self.path)
            job.update(job_id=f"extra{n:02d}", source_url=f"https://example.test/job/{n}")
            write_json_atomic(self.path.parent / f"extra{n:02d}.json", job)
        self._set(source_url="")

        class Page:
            html, text = "<html></html>", "No deadline."
        calls = []
        first = dl.recheck_jobs(self.root, at(2026, 12, 22, 20, 0), limit=2, pause_s=0, fetch=lambda u: calls.append(u) or Page)
        self.assertEqual((first["checked"], len(calls)), (2, 2))
        second = dl.recheck_jobs(self.root, at(2026, 12, 22, 21, 0), limit=8, pause_s=0, fetch=lambda u: calls.append(u) or Page)
        self.assertEqual(second["checked"], 2)                                                    # the other two; the first two are cached
        self.assertEqual(second["skipped_cached"], 2)

    def test_summary_counts_by_state(self):
        self._set(availability=dl.detect(COUNTY))
        counts = dl.summarize(self.root, at(2026, 12, 22, 20, 0))
        self.assertEqual((counts["deadline_passed"], counts["with_deadline"]), (1, 1))


class StructuredDeadlineTests(unittest.TestCase):
    def test_a_timestamp_with_an_offset_keeps_its_time_and_changes_state_at_the_real_cutoff(self):
        record = dl.detect("No dates in the text.", valid_through="2026-12-02T17:00:00-05:00")          # 5 PM Eastern = 22:00 UTC
        self.assertEqual((record["kind"], record["deadline_date"], record["deadline_time"], record["offset_minutes"]), ("deadline", "2026-12-02", "17:00", -300))
        self.assertEqual(dl.evaluate(record, at(2026, 12, 2, 22, 0, 0))["state"], "future")              # still the stated second
        self.assertEqual(dl.evaluate(record, at(2026, 12, 2, 22, 0, 0))["label"], "APPLY BY · Dec 2, 2026, 5:00 PM UTC-05:00")
        self.assertEqual(dl.evaluate(record, at(2026, 12, 2, 22, 0, 1))["state"], "passed")
        self.assertEqual(dl.evaluate(record, at(2026, 12, 2, 21, 59, 59))["state"], "future")
        # the date-only reading would have shown it open until 05:00 UTC the next day
        self.assertEqual(dl.detect("x", valid_through="2026-12-02")["deadline_time"], "")

    def test_zulu_and_positive_offsets_and_fractional_seconds(self):
        self.assertEqual(dl.evaluate(dl.detect("x", valid_through="2026-12-02T23:59:59Z"), at(2026, 12, 3, 0, 0, 0))["state"], "passed")
        self.assertEqual(dl.evaluate(dl.detect("x", valid_through="2026-12-02T23:59:59.000Z"), at(2026, 12, 2, 23, 59, 59))["state"], "future")
        record = dl.detect("x", valid_through="2026-12-03T09:00:00+09:00")                               # 00:00 UTC Dec 3
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 0, 0, 0))["state"], "future")
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 0, 0, 1))["state"], "passed")

    def test_malformed_values_are_rejected_safely(self):
        for bad in ("2026-13-40", "2026-12-02T25:00:00Z", "2026-12-02T10:61:00Z", "2026-12-02T10:00:00+99:00", "tomorrow", "2026/12/02", "", None):
            self.assertEqual(dl.detect("x", valid_through=bad)["kind"], "none", bad)

    def test_a_timestamp_without_an_offset_keeps_its_time_and_assumes_pacific(self):
        record = dl.detect("x", valid_through="2026-12-02T17:00:00")
        self.assertEqual((record["deadline_time"], record["tz_stated"]), ("17:00", False))
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 1, 0, 0))["state"], "future")              # 5 PM PST = 01:00 UTC; the 5:00 minute is open
        self.assertEqual(dl.evaluate(record, at(2026, 12, 3, 1, 1, 0))["state"], "passed")


class RecheckSchedulingTests(unittest.TestCase):
    class Page:
        def __init__(self, text="No deadline here.", html="<html></html>"):
            self.text, self.html = text, html

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.first_id = e2e.make_synthetic_root(self.root, {"mode": "direct", "provider": "ollama"}, 6000)
        self.first = queue_file(self.root, self.first_id)

    def tearDown(self):
        self._tmp.cleanup()

    def _jobs(self, n):
        ids = []
        for i in range(n):
            job = read_json(self.first)
            job.update(job_id=f"job{i:03d}", source_url=f"https://example.test/job/{i}")
            job.pop("availability", None)
            write_json_atomic(self.first.parent / f"job{i:03d}.json", job)
            ids.append(f"job{i:03d}")
        job = read_json(self.first)
        job["source_url"] = ""
        write_json_atomic(self.first, job)                 # the fixture job has no URL: never rechecked
        return ids

    def test_a_queue_larger_than_the_batch_is_covered_over_several_days(self):
        self._jobs(20)
        calls = []
        fetch = lambda u: calls.append(u) or self.Page()          # noqa: E731
        dl.recheck_jobs(self.root, at(2026, 12, 22, 9, 0), limit=8, pause_s=0, fetch=fetch)
        dl.recheck_jobs(self.root, at(2026, 12, 22, 15, 0), limit=8, pause_s=0, fetch=fetch)          # same day: the next eight, not the same eight
        self.assertEqual(len(set(calls)), 16)
        self.assertEqual(len(calls), 16)
        dl.recheck_jobs(self.root, at(2026, 12, 23, 9, 0), limit=8, pause_s=0, fetch=fetch)           # never-checked jobs first, then the oldest attempts
        self.assertEqual(len(set(calls)), 20)
        self.assertEqual(set(calls[16:20]), {u for u in (f"https://example.test/job/{i}" for i in range(20))} - set(calls[:16]))
        self.assertEqual(calls[20:24], calls[:4])                                                      # then the oldest attempts again

    def test_after_the_cooldown_the_oldest_attempt_goes_first(self):
        ids = self._jobs(10)
        order = []
        dl.recheck_jobs(self.root, at(2026, 12, 22, 8, 0), limit=8, pause_s=0, fetch=lambda u: order.append(u) or self.Page())
        dl.recheck_jobs(self.root, at(2026, 12, 22, 9, 0), limit=8, pause_s=0, fetch=lambda u: order.append(u) or self.Page())   # the last two
        self.assertEqual(len(set(order)), 10)
        third = []
        dl.recheck_jobs(self.root, at(2026, 12, 23, 8, 30), limit=2, pause_s=0, fetch=lambda u: third.append(u) or self.Page())
        self.assertEqual(third, order[:2])                  # the two oldest attempts (checked at 08:00), not the 09:00 ones

    def test_failed_attempts_use_the_cooldown_and_do_not_hog_the_first_slots(self):
        ids = self._jobs(10)
        blocked = {f"https://example.test/job/{i}" for i in range(8)}
        calls = []

        def fetch(url):
            calls.append(url)
            if url in blocked:
                raise RuntimeError("HTTP 403 sign-in required")
            return self.Page()
        first = dl.recheck_jobs(self.root, at(2026, 12, 22, 8, 0), limit=8, pause_s=0, fetch=fetch)
        self.assertEqual((first["checked"], first["errors"]), (8, 8))
        calls.clear()
        second = dl.recheck_jobs(self.root, at(2026, 12, 22, 9, 0), limit=8, pause_s=0, fetch=fetch)       # same day: only the 2 never-checked jobs
        self.assertEqual((second["checked"], sorted(calls)), (2, ["https://example.test/job/8", "https://example.test/job/9"]))
        self.assertEqual(second["skipped_cached"], 8)
        calls.clear()
        nextday = dl.recheck_jobs(self.root, at(2026, 12, 23, 9, 0), limit=8, pause_s=0, fetch=fetch)       # cooldown over: the blocked ones are eligible again
        self.assertEqual(nextday["checked"], 8)
        self.assertEqual(read_json(self.first.parent / "job000.json")["availability"]["fetch_checked_at"], at(2026, 12, 23, 9, 0).isoformat())

    def test_passed_employer_records_are_rechecked_after_a_bounded_interval_and_extensions_are_found(self):
        ids = self._jobs(1)
        path = self.first.parent / "job000.json"

        class Old:
            html, text = "<html></html>", "Closing Date: December 21, 2026 at 11:59 PM PST"
        dl.recheck_jobs(self.root, at(2026, 12, 20, 12, 0), pause_s=0, fetch=lambda u: Old)
        self.assertEqual(dl.evaluate(read_json(path)["availability"], at(2026, 12, 20, 12, 0))["state"], "future")
        self.assertEqual(dl.evaluate(read_json(path)["availability"], at(2026, 12, 22, 12, 0))["state"], "passed")
        calls = []

        class Extended:
            html, text = "<html></html>", "Closing Date: January 15, 2027 at 11:59 PM PST"
        within = dl.recheck_jobs(self.root, at(2026, 12, 22, 12, 0), pause_s=0, fetch=lambda u: calls.append(u) or Extended)
        self.assertEqual(within["checked"], 1)                                 # 48 h after the last attempt (Dec 20 12:00): eligible exactly now
        record = read_json(path)["availability"]
        self.assertEqual((record["deadline_date"], dl.evaluate(record, at(2026, 12, 22, 12, 0))["state"]), ("2027-01-15", "future"))
        self.assertTrue(record["conflict"])

    def test_a_passed_employer_record_is_not_refetched_within_the_interval(self):
        self._jobs(1)

        class Closed:
            html, text = "<html></html>", "This job posting has been closed."
        dl.recheck_jobs(self.root, at(2026, 12, 20, 12, 0), pause_s=0, fetch=lambda u: Closed)
        calls = []
        soon = dl.recheck_jobs(self.root, at(2026, 12, 21, 18, 0), pause_s=0, fetch=lambda u: calls.append(u) or Closed)      # 30 h later: cooldown over, closed interval not
        self.assertEqual((soon["checked"], soon["skipped_resolved"], calls), (0, 1, []))
        later = dl.recheck_jobs(self.root, at(2026, 12, 22, 12, 1), pause_s=0, fetch=lambda u: calls.append(u) or Closed)
        self.assertEqual(later["checked"], 1)

    def test_workflow_state_and_other_fields_are_untouched_by_rechecks(self):
        self._jobs(2)
        before = {p.name: {k: v for k, v in read_json(p).items() if k != "availability"} for p in self.first.parent.glob("*.json")}
        dl.recheck_jobs(self.root, at(2026, 12, 22, 12, 0), pause_s=0, fetch=lambda u: self.Page("This job posting has been closed."))
        after = {p.name: {k: v for k, v in read_json(p).items() if k != "availability"} for p in self.first.parent.glob("*.json")}
        self.assertEqual(before, after)


class ReopeningTests(unittest.TestCase):
    CLOSED = "Senior Analyst - Example County REQ-1234\nThis job posting has been closed."

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        job_id = e2e.make_synthetic_root(self.root, {"mode": "direct", "provider": "ollama"}, 6000)
        self.path = queue_file(self.root, job_id)
        job = read_json(self.path)
        job.update(title="Senior Analyst", company="Example County", requisition="REQ-1234", source_url="https://example.test/job/1")
        write_json_atomic(self.path, job)

    def tearDown(self):
        self._tmp.cleanup()

    def _check(self, text, when, fetch=None):
        class Page:
            html = "<html></html>"
        Page.text = text
        return dl.recheck_jobs(self.root, when, pause_s=0, fetch=fetch or (lambda u: Page))

    def _close_first(self):
        self._check(self.CLOSED, at(2026, 12, 20, 12, 0))
        self.assertEqual(dl.evaluate(read_json(self.path)["availability"])["state"], "closed")

    def test_confirmed_reopening_without_a_deadline_clears_the_closure(self):
        self._close_first()
        before = {k: v for k, v in read_json(self.path).items() if k != "availability"}
        self._check("Senior Analyst - Example County REQ-1234\nApplications are now being accepted. Apply now.", at(2026, 12, 23, 12, 0))
        record = read_json(self.path)["availability"]
        view = dl.evaluate(record)
        self.assertEqual((record["kind"], view["state"], view["label"]), ("reopened", "open", ""))
        self.assertIn("closed", record["previous_closure"])
        self.assertIn("accepted", record["evidence"])
        self.assertEqual({k: v for k, v in read_json(self.path).items() if k != "availability"}, before)       # workflow untouched
        self.assertEqual(dl.scan_stored_jobs(self.root)["written"], 0)                                       # older stored text cannot bring the badge back

    def test_inconclusive_pages_keep_the_prior_closure_evidence(self):
        self._close_first()
        original = read_json(self.path)["availability"]
        cases = {
            "generic page": "Welcome to Example County careers. Browse jobs. Apply now to any opening. Sign in.",
            "no closure text, no acceptance wording": "Senior Analyst - Example County REQ-1234\nDuties and qualifications.",
            "acceptance wording for another job": "Junior Clerk - Example County REQ-9999\nApplications are now being accepted. Apply now.",
            "this job but no requisition or company": "Senior Analyst\nApply now.",
            "login wall": "Please sign in to continue. Senior Analyst Example County. Apply now after login.",
        }
        day = 23
        for name, text in cases.items():
            day += 1
            self._check(text, at(2026, 12, day, 12, 0))
            record = read_json(self.path)["availability"]
            self.assertEqual((record["kind"], dl.evaluate(record)["state"]), ("closed", "closed"), name)
            self.assertEqual(record["evidence"], original["evidence"], name)
        # (the login-wall text above still names the job and says "apply now"; see the next test for why error pages never reach this check)

    def test_a_fetch_error_never_counts_as_reopening(self):
        self._close_first()

        def blocked(url):
            raise RuntimeError("HTTP 403 sign-in required")
        self._check("", at(2026, 12, 23, 12, 0), fetch=blocked)
        record = read_json(self.path)["availability"]
        self.assertEqual((record["kind"], dl.evaluate(record)["state"]), ("closed", "closed"))
        self.assertIn("403", record["fetch_error"])

    def test_a_page_that_still_says_closed_stays_closed_even_with_apply_wording(self):
        self._close_first()
        self._check("Senior Analyst - Example County REQ-1234\nThis job posting has been closed. Apply now to other openings.", at(2026, 12, 23, 12, 0))
        self.assertEqual(dl.evaluate(read_json(self.path)["availability"])["state"], "closed")


class DisplayTests(unittest.TestCase):
    def test_pages_show_the_badge_and_keep_every_button_and_status(self):
        from unittest.mock import patch
        from i_found_a_career.webapp import create_app
        with tempfile.TemporaryDirectory() as d, patch("i_found_a_career.package_writer._convert_docx_to_pdf_with_word", side_effect=lambda a, b: "skipped"):
            root = Path(d)
            job_id = e2e.make_synthetic_root(root, {"mode": "direct", "provider": "ollama"}, 6000)
            path = queue_file(root, job_id)
            job = read_json(path)
            job["availability"] = dl.detect(COUNTY)
            write_json_atomic(path, job)
            self.assertEqual(dl.evaluate(job["availability"], at(2026, 12, 22, 20, 0))["state"], "passed")
            app = create_app(root)
            app.testing = True
            app.config["BYPASS_ONBOARDING"] = True
            client = app.test_client()
            page = client.get(f"/jobs/{job_id}").get_data(as_text=True)
            self.assertIn("DEADLINE PASSED · Dec 2, 2026", page)
            self.assertIn("deadline-passed", page)
            for button in ("Back to Jobs", "Job Closed", "Pass", "Save for Later", "Mark Applied", "Prepare Application"):
                self.assertIn(button, page)
            self.assertIn("Deadline evidence", page)
            self.assertLess(page.index("8374") if "8374" in page else 0, page.index("DEADLINE PASSED"))
            home = client.get("/").get_data(as_text=True)
            self.assertIn("DEADLINE PASSED · Dec 2, 2026", home)
            after = read_json(queue_file(root, job_id))
            self.assertEqual(after["status"], job["status"])                                      # viewing never closes or passes a job
            self.assertEqual(queue_file(root, job_id).parent.name, path.parent.name)


if __name__ == "__main__":
    unittest.main()
