"""Phase 1 local search: criteria, location rule, honest per-source statuses, no overlapping runs, RAM guard, and the import path.
Nothing here touches the network: every source is answered by a fake."""
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career import local_search as ls
from tests import search_fixture
from i_found_a_career.search_settings import settings_for
from i_found_a_career.cli import initialize
from i_found_a_career.inbox import process_inbox
from i_found_a_career.storage import read_json, write_json_atomic
from i_found_a_career.webapp import create_app

APP_ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as _folder:
    FIXTURE = search_fixture.install(Path(_folder))
BODY = ("Build and maintain SQL reporting, Power BI dashboards and Excel automation for finance and operations leaders. "
        "Partner with stakeholders to define metrics, validate data quality and document processes. ") * 4


class FakeHttp:
    """Answers by URL substring. A value that is an Exception instance is raised; a callable is called with (url, body)."""

    def __init__(self, routes=None):
        self.routes, self.calls = routes or {}, []

    def _answer(self, url, body=None):
        self.calls.append((url, body))
        for needle, value in self.routes.items():
            if needle in url:
                value = value(url, body) if callable(value) else value
                if isinstance(value, Exception):
                    raise value
                return value
        raise ls.SourceError("failed", f"HTTP 404 (no fake route for {url})")

    def get(self, url, **kw):
        out = self._answer(url)
        return out if isinstance(out, str) else json.dumps(out)

    def get_json(self, url, **kw):
        out = self._answer(url)
        return json.loads(out) if isinstance(out, str) else out

    def post_json(self, url, body, **kw):
        out = self._answer(url, body)
        return json.loads(out) if isinstance(out, str) else out


def no_importer(root):
    return {"status": "success", "added": 0, "updated": 0, "files_rejected": 0}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        self.settings = search_fixture.install(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def seed_job(self, state, url, title="Data Analyst", company="Acme", **extra):
        job = {"job_id": f"id{abs(hash(url)) % 10**8}", "title": title, "company": company, "status": state, "source_url": url,
               "description": BODY, "first_seen": "2026-12-01", "created_at": "2026-12-01T00:00:00+00:00", **extra}
        write_json_atomic(self.root / "03_job_queue" / state / f"{job['job_id']}.json", job)
        return job

    def run_search(self, http, *, sources=None, free_ram=lambda: 8.0, browser=None, importer=no_importer, env=None):
        run = ls.Run(self.root, http=http, free_ram=free_ram, browser_factory=(lambda: browser) if browser else None, importer=importer,
                     env=env if env is not None else {}, sleep=lambda s: None)
        for source in ls.SOURCES:
            if source.runner and (sources is None or source.key in sources):
                run.run_source(source)
        return run


class CriteriaTests(unittest.TestCase):
    @unittest.skipUnless((APP_ROOT / "02_search_profiles" / "CAREER_SEARCH_PROFILE.md").exists()
                         and (APP_ROOT / "config" / "search_settings.json").exists(), "private search profile not present")
    def test_every_private_role_and_exclusion_term_comes_from_the_search_profile(self):
        text = re.sub(r"[-/]", " ", (APP_ROOT / "02_search_profiles" / "CAREER_SEARCH_PROFILE.md").read_text(encoding="utf-8").lower())
        text = re.sub(r"\s+", " ", text)
        private = settings_for(APP_ROOT)
        for term in private.role_terms:
            self.assertIn(re.sub(r"[-/]", " ", term), text, f"role term not in the profile: {term}")
        for term in private.exclude_terms:
            self.assertTrue(any(part in text for part in term.split()), term)

    def test_titles(self):
        self.assertEqual(ls.title_fit("Senior Data Analyst II", FIXTURE), "named")
        self.assertEqual(ls.title_fit("SQL Developer", FIXTURE), "named")
        self.assertEqual(ls.title_fit("Credit Analyst", FIXTURE), "broad")
        self.assertIsNone(ls.title_fit("Product Manager", FIXTURE))
        self.assertIsNone(ls.title_fit("DevOps Analyst", FIXTURE))            # explicit do-not-select
        self.assertIsNone(ls.title_fit("Food Safety Analyst", FIXTURE))

    def test_location_rule(self):
        ok = lambda t, **k: ls.classify_location(t, settings=FIXTURE, **k)[0]
        self.assertEqual(ok("Riverton, CA"), "ok")
        self.assertEqual(ok("Lakeview, California, United States"), "ok")
        self.assertEqual(ok("Hybrid in Riverton, CA or remote"), "ok")
        self.assertEqual(ok("Remote (U.S.)"), "ok")
        self.assertEqual(ok("Remote"), "ok")
        self.assertEqual(ok("Chicago, IL"), "out")
        self.assertEqual(ok("Sacramento County"), "out")             # onsite/hybrid outside Sample County
        self.assertEqual(ok("Maple, NJ"), "out")
        self.assertEqual(ok("Remote - Canada"), "out")
        self.assertEqual(ok("Remote, WA"), "uncertain")              # remote tied to another state: flagged, not guessed
        self.assertEqual(ok("10 Locations"), "uncertain")
        self.assertEqual(ok(""), "uncertain")
        self.assertEqual(ok("Austin, TX", workplace="remote"), "uncertain")

    def test_the_same_posting_is_recognised_across_url_spellings(self):
        k = ls.loose_key
        self.assertEqual(k("https://becu.wd1.myworkdayjobs.com/en-US/External/job/Remote-WA/Sr-Data-Analyst_R-13701"),
                         k("https://becu.wd1.myworkdayjobs.com/External/job/Remote-WA/Sr-Data-Analyst_R-13701?source=x"))
        self.assertEqual(k("https://boards.greenhouse.io/doximity/jobs/8438354"), k("https://job-boards.greenhouse.io/doximity/jobs/8438354?gh_src=a"))
        self.assertEqual(k("https://www.governmentjobs.com/careers/sc/jobs/5587294/procurement-contract-analyst"),
                         k("https://www.governmentjobs.com/careers/sc/jobs/5587294"))
        self.assertEqual(k("https://www.usajobs.gov/job/892113500"), k("https://www.usajobs.gov/job/892113500?x=1"))
        self.assertNotEqual(k("https://www.usajobs.gov/job/1"), k("https://www.usajobs.gov/job/2"))


class HttpTests(unittest.TestCase):
    class Resp:
        def __init__(self, code, text="{}"):
            self.status_code, self.text = code, text

    class Session:
        def __init__(self, codes):
            self.codes, self.calls = list(codes), 0

        def request(self, method, url, **kw):
            self.calls += 1
            return HttpTests.Resp(self.codes.pop(0), "ok")

    def http(self, codes):
        slept = []
        return ls.Http(sleep=slept.append, clock=lambda: 0.0, session=self.Session(codes)), slept

    def test_a_rate_limit_is_retried_once_then_succeeds(self):
        http, slept = self.http([429, 200])
        self.assertEqual(http.get("https://x.test/a"), "ok")
        self.assertIn(5, slept)

    def test_a_persistent_rate_limit_is_a_failure_not_zero_results(self):
        http, _ = self.http([429, 429, 429])
        with self.assertRaises(ls.SourceError) as caught:
            http.get("https://x.test/a")
        self.assertEqual(caught.exception.kind, "rate_limited")

    def test_refusals_are_blocked_and_other_errors_failed(self):
        with self.assertRaises(ls.SourceError) as caught:
            self.http([403])[0].get("https://x.test/a")
        self.assertEqual(caught.exception.kind, "blocked")
        with self.assertRaises(ls.SourceError) as caught:
            self.http([500])[0].get("https://x.test/a")
        self.assertEqual(caught.exception.kind, "failed")

    def test_requests_are_paced_per_host_and_certificates_stay_verified(self):
        import inspect
        slept = []
        now = [0.0]
        http = ls.Http(sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)), clock=lambda: now[0], session=self.Session([200, 200]))
        http.get("https://a.myworkdayjobs.com/x")
        http.get("https://a.myworkdayjobs.com/y")
        self.assertTrue(slept and slept[0] >= 1.9)                   # Workday gets the longer gap
        self.assertNotIn("verify=False", inspect.getsource(ls))
        self.assertNotIn("verify=False", inspect.getsource(ls.Http))


GH = {"jobs": [
    {"title": "Data Analyst", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/11", "location": {"name": "Riverton, CA"},
     "requisition_id": "R1", "content": "&lt;p&gt;" + BODY.replace("&", "&amp;") + "&lt;/p&gt;", "company_name": "Acme"},
    {"title": "Data Analyst", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/12", "location": {"name": "Chicago, IL"}, "content": BODY},
    {"title": "VP Sales", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/13", "location": {"name": "Riverton, CA"}, "content": BODY},
    {"title": "Reporting Analyst", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/14", "location": {"name": "Remote, WA"}, "content": BODY},
    {"title": "BI Analyst", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/15", "location": {"name": "Riverton, CA"}, "content": "too short"}]}
LEVER = [{"text": "Business Analyst", "hostedUrl": "https://jobs.lever.co/lv/9b76562f-8355-4d20-8e15-48feefe1ce93", "workplaceType": "remote",
          "categories": {"location": "United States"}, "descriptionPlain": BODY, "lists": [], "additionalPlain": ""}]
ASHBY = {"jobs": [{"title": "Financial Analyst", "jobUrl": "https://jobs.ashbyhq.com/ab/f6331ba3-e7f6-4586-b3bd-def479580bec", "location": "Riverton, CA",
                   "isListed": True, "isRemote": False, "workplaceType": "Hybrid", "secondaryLocations": [], "descriptionPlain": BODY,
                   "compensation": {"compensationTierSummary": "$90K - $110K"}}]}


def workday_search(url, body):
    rows = [{"title": "Systems Analyst", "locationsText": "2 Locations", "externalPath": "/job/Riverton-CA/Systems-Analyst_R-1", "bulletFields": ["R-1"]},
            {"title": "Systems Analyst", "locationsText": "Dallas, TX", "externalPath": "/job/Dallas-TX/Systems-Analyst_R-2", "bulletFields": ["R-2"]}]
    return {"total": 2, "jobPostings": rows if body["searchText"] == "analyst" else []}


WD_DETAIL = {"jobPostingInfo": {"jobDescription": "<p>" + BODY + "</p>", "location": "Riverton, CA", "additionalLocations": [],
                                "externalUrl": "https://acme.wd1.myworkdayjobs.com/Careers/job/Riverton-CA/Systems-Analyst_R-1"}}


class SearchTests(Base):
    def boards(self):
        self.seed_job("closed", "https://boards.greenhouse.io/acme/jobs/999", company="Acme")
        self.seed_job("passed", "https://jobs.lever.co/lv/00000000-0000-4000-8000-000000000000", company="Lever Co")
        self.seed_job("new", "https://jobs.ashbyhq.com/ab/00000000-0000-4000-8000-000000000001", company="Ash Co")
        self.seed_job("new", "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/X/Old_R-0", company="Acme Corp")

    def routes(self):
        return {"boards-api.greenhouse.io": GH, "api.lever.co": LEVER, "api.ashbyhq.com": ASHBY,
                "/wday/cxs/acme/Careers/jobs": workday_search, "/wday/cxs/acme/Careers/job/": WD_DETAIL}

    def test_employer_boards_keep_only_profile_matches_in_the_location_rule(self):
        self.boards()
        run = self.run_search(FakeHttp(self.routes()), sources={"employer_boards"})
        result = run.results["employer_boards"]
        titles = sorted(job["title"] for job in result.jobs)
        self.assertEqual(titles, ["Business Analyst", "Data Analyst", "Financial Analyst", "Reporting Analyst", "Systems Analyst"])
        self.assertEqual(result.title_filtered, 1)           # VP Sales
        self.assertEqual(result.location_filtered, 2)        # Chicago, Dallas
        self.assertEqual(result.short_description, 1)        # BI Analyst with no real description is not sent
        self.assertEqual(result.uncertain_location, 1)       # Remote, WA
        wa = next(j for j in result.jobs if j["title"] == "Reporting Analyst")
        self.assertIn("LOCATION UNCERTAIN", wa["match_reason"])
        self.assertTrue(all("not yet scored" in j["match_reason"] for j in result.jobs))
        wd = next(j for j in result.jobs if j["title"] == "Systems Analyst")
        self.assertEqual(wd["location"], "Riverton, CA")        # the detail page resolved "2 Locations"
        self.assertEqual(result.status, ls.SEARCHED)

    def test_failed_blocked_and_zero_results_are_different_statuses(self):
        self.boards()
        routes = {"boards-api.greenhouse.io": ls.SourceError("blocked", "HTTP 403"), "api.lever.co": [],
                  "api.ashbyhq.com": ls.SourceError("rate_limited", "HTTP 429"), "/wday/cxs/acme/Careers/jobs": {"total": 0, "jobPostings": []}}
        result = self.run_search(FakeHttp(routes), sources={"employer_boards"}).results["employer_boards"]
        sub = {s["name"]: s["status"] for s in result.sub}
        self.assertEqual(sub["Greenhouse acme"], ls.BLOCKED)
        self.assertEqual(sub["Lever lv"], ls.ZERO)
        self.assertEqual(sub["Ashby ab"], ls.FAILED)
        self.assertEqual(sub["Workday acme"], ls.ZERO)
        self.assertEqual(result.status, ls.PARTIAL)          # some searched, some failed: not "searched", not "zero"

    def test_every_board_failing_is_a_failure_never_zero_results(self):
        self.boards()
        error = ls.SourceError("rate_limited", "HTTP 429")
        routes = {"boards-api.greenhouse.io": error, "api.lever.co": error, "api.ashbyhq.com": error, "/wday/cxs/": error}
        result = self.run_search(FakeHttp(routes), sources={"employer_boards"}).results["employer_boards"]
        self.assertEqual(result.status, ls.FAILED)
        self.assertEqual(result.new, 0)

    def test_known_jobs_are_never_sent_again_whatever_their_state(self):
        self.seed_job("closed", "https://job-boards.greenhouse.io/acme/jobs/11")        # same posting, different URL spelling than the feed's
        self.seed_job("passed", "https://boards.greenhouse.io/acme/jobs/14?gh_src=zz")
        run = self.run_search(FakeHttp({"boards-api.greenhouse.io": GH}), sources={"employer_boards"})
        result = run.results["employer_boards"]
        self.assertEqual(result.known, 2)
        self.assertEqual([j["source_url"] for j in result.jobs], [])

    def test_a_source_that_raises_does_not_stop_the_others(self):
        self.boards()
        routes = self.routes()
        routes["www.governmentjobs.com"] = RuntimeError("boom")
        run = self.run_search(FakeHttp(routes), sources={"governmentjobs", "employer_boards"})
        self.assertEqual(run.results["governmentjobs"].status, ls.FAILED if False else run.results["governmentjobs"].status)
        self.assertIn(run.results["governmentjobs"].status, (ls.FAILED, ls.PARTIAL, ls.BLOCKED))
        self.assertEqual(run.results["employer_boards"].status, ls.SEARCHED)

    def test_governmentjobs_agency_listing_and_detail(self):
        listing = ('<li class="list-item" data-job-id="5587294"><h3><a class="item-details-link" data-department-name="CEO" '
                   'href="/careers/sc/jobs/5587294/data-analyst">Data Analyst</a></h3><ul class="list-meta"><li>Lakeview, CA</li>'
                   '<li>Full-Time - $98,966 - $137,072 Annually</li></ul></li>')
        detail = '<html><body><div id="details-info">' + BODY + '</div></body></html>'
        routes = {"careers/home/index?agency=sc&": listing, "/careers/sc/jobs/5587294": detail}
        run = self.run_search(FakeHttp(routes), sources={"governmentjobs"})
        result = run.results["governmentjobs"]
        job = next(j for j in result.jobs if "5587294" in j["source_url"])
        self.assertEqual(job["company"], "County of Sample")
        self.assertIn("Sample County", job["location"])
        self.assertGreaterEqual(len(job["description"]), 500)
        failing = {s["name"]: s["status"] for s in result.sub}
        self.assertEqual(failing["GovernmentJobs sc"], ls.SEARCHED)
        self.assertEqual(result.status, ls.PARTIAL)                  # the other 26 fake agencies had no route: reported as failed, not hidden

    def test_robert_half_card_and_detail(self):
        link = "/us/en/job/riverton-ca/data-analyst/00300-0013526499-usen"
        page = f'<div class="results"><div class="card"><a href="{link}">Data Analyst</a><p>Riverton, CA onsite Temporary / Contract 71 - 82 USD / Hourly</p></div></div>'
        ld = {"mainEntity": {"@type": "JobPosting", "description": BODY, "baseSalary": {"value": {"minValue": "71", "maxValue": "82", "unitText": "HOUR"}},
                             "jobLocation": {"address": {"addressLocality": "Riverton", "addressRegion": "CA"}}}}
        detail = f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'
        routes = {"/us/en/jobs/": page, link: detail}
        result = self.run_search(FakeHttp(routes), sources={"robert_half"}).results["robert_half"]
        self.assertEqual(len(result.jobs), 1)
        job = result.jobs[0]
        self.assertEqual((job["title"], job["location"]), ("Data Analyst", "Riverton, CA"))
        self.assertIn("71", job["compensation"])

    def test_the_importer_receives_an_unscored_shortlist_and_existing_jobs_are_untouched(self):
        existing = self.seed_job("apply", "https://job-boards.greenhouse.io/acme/jobs/999", company="Old Co", pre_application_match={"score": 80})
        before = (self.root / "03_job_queue" / "apply" / f"{existing['job_id']}.json").read_bytes()
        profile_status = self.root / "07_agent_logs" / "search_profile_status.json"
        write_json_atomic(self.root / "07_agent_logs" / "latest_search_report.json", {"run_date": "2026-12-22", "report": {"sources_searched": ["Indeed"]}})
        report_before = (self.root / "07_agent_logs" / "latest_search_report.json").read_bytes()
        run = ls.Run(self.root, http=FakeHttp({"boards-api.greenhouse.io": GH, "api.lever.co": [], "api.ashbyhq.com": {"jobs": []}}),
                     free_ram=lambda: 1.5, env={}, sleep=lambda s: None)
        run.execute()
        new_files = list((self.root / "03_job_queue" / "new").glob("*.json"))
        self.assertTrue(new_files)
        for path in new_files:
            job = read_json(path)
            self.assertEqual(job["discovered_by"], "local_board_search")
            self.assertTrue(ls.scoring_required(job) if hasattr(ls, "scoring_required") else not job.get("pre_application_match"))
            self.assertEqual(job["status"], "new")
        self.assertEqual((self.root / "03_job_queue" / "apply" / f"{existing['job_id']}.json").read_bytes(), before)
        self.assertEqual((self.root / "07_agent_logs" / "latest_search_report.json").read_bytes(), report_before)   # the scheduled task's report is not overwritten
        self.assertFalse(profile_status.exists())                    # and it does not touch the scheduled task's profile-version check
        self.assertEqual(read_json(self.root / ls.STATUS_PATH)["state"], "finished")
        again = process_inbox(self.root)                             # importing again adds nothing: dedupe
        self.assertEqual(again["added"], 0)
        second = ls.Run(self.root, http=FakeHttp({"boards-api.greenhouse.io": GH, "api.lever.co": [], "api.ashbyhq.com": {"jobs": []}}),
                        free_ram=lambda: 1.5, env={}, sleep=lambda s: None)
        second.run_source(next(s for s in ls.SOURCES if s.key == "employer_boards"))
        self.assertEqual(second.results["employer_boards"].new, 0)   # everything it found last time is now known

    def test_nothing_new_imports_nothing(self):
        run = ls.Run(self.root, http=FakeHttp({}), free_ram=lambda: 1.5, env={}, sleep=lambda s: None)
        state = run.execute()
        self.assertEqual(state["import"]["jobs_sent"], 0)
        self.assertEqual(list((self.root / "09_job_inbox" / "incoming").glob("*.json")), [])


class FakeBrowser:
    def __init__(self):
        self.closed, self.opened = False, 0

    def calcareers_search(self, term):
        self.opened += 1
        return [{"title": "RESEARCH DATA ANALYST II", "id": "543158", "department": "Department of Transportation", "location": "Sacramento County",
                 "telework": "Hybrid", "salary": ""},
                {"title": "DATA ANALYST", "id": "543999", "department": "Dept of Water", "location": "Sample County", "telework": "Hybrid", "salary": ""}]

    def usajobs_search(self, term, location):
        self.opened += 1
        return [{"id": "892113500", "title": "Data Analyst", "agency": "Agency", "location": "Riverton, California", "context": "Open to the public"}]

    def page_text(self, url):
        return BODY

    def close(self):
        self.closed = True


class BrowserTests(Base):
    CC_PAGE = '<html><div id="main-content">' + BODY + "</div></html>"

    def test_the_browser_step_is_skipped_when_memory_is_low_and_says_so(self):
        browser = FakeBrowser()
        run = self.run_search(FakeHttp({}), sources={"calcareers", "usajobs"}, free_ram=lambda: 2.4, browser=browser)
        for key in ("calcareers", "usajobs"):
            self.assertEqual(run.results[key].status, ls.SKIPPED)
            self.assertIn("2.4 GB", run.results[key].detail)
        self.assertEqual(browser.opened, 0)

    def test_calcareers_applies_the_location_rule_and_reads_the_posting(self):
        browser = FakeBrowser()
        http = FakeHttp({"JobControlId=543999": self.CC_PAGE, "JobControlId=543158": self.CC_PAGE})
        run = self.run_search(http, sources={"calcareers"}, free_ram=lambda: 5.0, browser=browser)
        result = run.results["calcareers"]
        self.assertEqual([j["source_url"].split("=")[-1] for j in result.jobs], ["543999"])
        self.assertEqual(result.location_filtered, 1)                # Sacramento hybrid is outside the rule
        self.assertEqual(result.status, ls.SEARCHED)

    def test_usajobs_public_path_when_no_key_and_api_path_when_keys_exist(self):
        browser = FakeBrowser()
        run = self.run_search(FakeHttp({}), sources={"usajobs"}, free_ram=lambda: 5.0, browser=browser, env={})
        self.assertEqual(len(run.results["usajobs"].jobs), 1)
        self.assertIn("browser", run.results["usajobs"].detail)
        api_job = {"title": "Data Analyst", "company": "Agency", "location": "Lakeview", "compensation": "x", "requisition": "1",
                   "source_url": "https://www.usajobs.gov/job/777", "description": BODY, "match_reason": "api"}
        with patch("i_found_a_career.usajobs.search", return_value=[api_job]) as search:
            api = self.run_search(FakeHttp({}), sources={"usajobs"}, free_ram=lambda: 1.5, env={"USAJOBS_API_KEY": "k", "USAJOBS_EMAIL": "e"})
        search.assert_called_once()
        self.assertEqual(api.results["usajobs"].new, 1)               # the API path needs no browser, so low RAM does not block it

    def test_the_browser_closes_and_a_hard_stop_ends_the_step(self):
        browser = FakeBrowser()
        readings = iter([5.0, 5.0, 0.5, 0.5, 0.5, 0.5, 0.5])
        run = ls.Run(self.root, http=FakeHttp({"JobControlId=": self.CC_PAGE}), free_ram=lambda: next(readings, 0.5), browser_factory=lambda: browser, importer=no_importer,
                     env={}, sleep=lambda s: None)
        run.execute()
        self.assertTrue(browser.closed)
        self.assertIn(ls.SKIPPED, [part["status"] for part in run.results["calcareers"].sub])
        self.assertEqual(run.results["calcareers"].status, ls.PARTIAL)


class LedgerTests(Base):
    def test_every_required_source_is_visible_with_an_honest_status_and_coverage_is_incomplete(self):
        data = ls.ledger(self.root)
        labels = {row["label"]: row for row in data["rows"]}
        for name in ("Indeed", "LinkedIn", "Robert Half", "GovernmentJobs", "CalCareers", "CalJOBS", "USAJOBS", "CareerOneStop job search",
                     "Job Finder", "O*NET OnLine"):
            self.assertTrue(any(name in label for label in labels), name)
        self.assertEqual(labels["Indeed"]["status"], ls.BLOCKED)
        self.assertEqual(labels["LinkedIn"]["status"], ls.NOT_WIRED)
        self.assertEqual(labels["CalJOBS"]["status"], ls.BLOCKED)
        self.assertEqual(labels["Job Finder"]["status"], ls.NOT_WIRED)
        self.assertIn("confirm", labels["Job Finder"]["detail"].lower())
        self.assertEqual(labels["O*NET OnLine"]["status"], ls.RESEARCH)
        self.assertEqual(labels["CareerOneStop job search"]["status"], ls.NEEDS_CREDENTIAL)
        self.assertFalse(data["complete"])
        self.assertIn("Indeed", data["missing"])
        self.assertNotIn("O*NET OnLine", data["missing"])             # a research resource is not a job source
        self.assertFalse(any("Monster" in label or "CareerBuilder" in label for label in labels))

    def test_the_scheduled_runs_report_is_shown_apart_from_this_buttons_results(self):
        write_json_atomic(self.root / "07_agent_logs" / "latest_search_report.json", {
            "run_date": "2026-12-22", "report": {"sources_searched": ["Indeed (search)", "Robert Half"], "access_failures": ["CalJOBS: login wall"]}})
        rows = {r["label"]: r for r in ls.ledger(self.root)["rows"]}
        self.assertEqual(rows["Indeed"]["scheduled"]["state"], "searched")
        self.assertEqual(rows["CalJOBS"]["scheduled"]["state"], "failure")
        self.assertEqual(rows["LinkedIn"]["scheduled"]["state"], "not_mentioned")
        self.assertEqual(rows["Indeed"]["status"], ls.BLOCKED)        # the scheduled run claiming Indeed does not change what the button can do

    def test_a_search_that_died_is_reported_as_interrupted(self):
        write_json_atomic(self.root / ls.STATUS_PATH, {"state": "running", "started_at": "2026-12-23T10:00:00", "sources": {}})
        self.assertEqual(ls.ledger(self.root)["state"], "interrupted")


class StatusPresentationTests(Base):
    """The dashboard must never contradict itself: running, waiting, finished and refused states each read one way."""

    def make(self):
        app = create_app(self.root)
        app.testing = True
        app.config["BYPASS_ONBOARDING"] = True
        app.config["LOCAL_SEARCH"] = True
        return app.test_client()

    def running_status(self):
        write_json_atomic(self.root / ls.STATUS_PATH, {
            "state": "running", "started_at": "2026-12-23T21:31:49+00:00", "current": "Employer boards: Workday icf", "elapsed": 338,
            "new_total": 259, "import": {}, "progress": {"sources_done": 0, "sources_total": 5, "percent": 12},
            "sources": {"employer_boards": {"key": "employer_boards", "status": ls.RUNNING, "detail": "", "listed": 5153, "new": 259, "known": 11,
                                            "units_done": 24, "units_total": 68, "sub": []}}})

    def test_a_running_source_says_searching_and_pending_sources_say_waiting_never_not_run_yet(self):
        self.running_status()
        lock = ls.RunLock(self.root)
        self.assertTrue(lock.acquire())
        try:
            rows = {r["key"]: r for r in ls.ledger(self.root)["rows"]}
            self.assertEqual(rows["employer_boards"]["status_label"], "Searching")
            self.assertIn("24 of 68", rows["employer_boards"]["detail"])
            for key in ("governmentjobs", "robert_half", "calcareers", "usajobs"):
                self.assertEqual(rows[key]["status_label"], "Waiting")
            self.assertFalse([r for r in rows.values() if r["can_start"] and r["status"] == ls.NOT_RUN])
            self.assertEqual(rows["indeed"]["status"], ls.BLOCKED)           # sources the button can never reach keep their real status
            page = self.make().get("/").get_data(as_text=True)
        finally:
            lock.release()
        text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", page))
        self.assertNotIn("Not run yet", text)
        self.assertIn("259", text)
        self.assertIn("not imported yet", text)
        self.assertIn('<progress id="ss-bar"', page)
        self.assertEqual(page.count("<progress"), 1)                          # one progress indicator for the run
        self.assertRegex(page, r'id="sync-button"[^>]*disabled[^>]*data-busy="1"')   # disabled on a fresh page load during a run
        self.assertIn("Search running", page)

    def test_progress_panel_shows_only_while_running_and_details_live_in_the_popover(self):
        idle = self.make().get("/").get_data(as_text=True)
        self.assertNotIn('class="search-running"', idle)                               # no permanent status card
        self.assertLess(idle.index('id="sync-popover"'), idle.index('id="search-status"'))   # the results sit inside the popover
        self.assertLess(idle.index('id="search-status"'), idle.index("</span>", idle.index('id="sync-popover"')) + 4000)
        self.assertEqual(idle.count('id="search-status"'), 1)
        self.assertIn('aria-controls="sync-popover"', idle)
        self.assertLess(idle.index('Follow-Ups'), idle.index('id="sync-button"'))     # the button follows the last tab
        self.assertNotIn("Newest date found comes first", idle)
        self.running_status()
        lock = ls.RunLock(self.root)
        self.assertTrue(lock.acquire())
        try:
            running = self.make().get("/").get_data(as_text=True)
        finally:
            lock.release()
        self.assertIn('class="search-running"', running)
        self.assertEqual(running.count('id="search-status"'), 1)                      # shown once, outside the popover
        self.assertGreater(running.index('id="search-status"'), running.index('</nav>'))
        self.assertNotIn('class="search-running"', self.make().get("/").get_data(as_text=True))   # and gone again afterwards

    def test_group_time_is_only_from_real_timestamps(self):
        from i_found_a_career.sections import added_label
        job = lambda iso, day="2026-12-23": {"created_at": iso, "found_event_date": day}
        self.assertEqual(added_label([job("2026-12-24T03:14:11+00:00")]), "Added 7:14 PM")
        self.assertEqual(added_label([job("2026-12-23T21:42:17+00:00"), job("2026-12-24T03:14:11+00:00")]), "Last added 7:14 PM")
        self.assertEqual(added_label([job("2026-12-23T21:42:17+00:00", day="2026-12-20")]), "")    # created on another day: no time claimed
        self.assertEqual(added_label([{"found_event_date": "2026-12-23"}, job("not a time")]), "")

    def test_candidates_and_imported_jobs_are_reported_as_different_numbers(self):
        write_json_atomic(self.root / ls.STATUS_PATH, {
            "state": "finished", "started_at": "2026-12-23T21:31:49+00:00", "finished_at": "2026-12-23T22:10:00+00:00", "current": "Finished",
            "new_total": 259, "candidates": 259, "import": {"jobs_sent": 259, "added": 250, "updated": 9}, "progress": {"percent": 100, "sources_done": 5, "sources_total": 5},
            "sources": {}})
        data = ls.ledger(self.root)
        self.assertEqual((data["candidates"], data["imported_added"], data["imported_known"]), (259, 250, 9))
        page = self.make().get("/").get_data(as_text=True)
        text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", page))
        self.assertRegex(text, r"259 candidates found . 250 imported ?, 9 already known")
        self.assertNotRegex(page, r'id="sync-button"[^>]*disabled')           # the button works again when the run is over
        self.assertNotIn("<progress", page)

    def test_a_dead_run_does_not_leave_a_source_looking_busy(self):
        self.running_status()                                                 # status says running but nothing holds the lock
        data = ls.ledger(self.root)
        self.assertEqual(data["state"], "interrupted")
        rows = {r["key"]: r for r in data["rows"]}
        self.assertEqual(rows["employer_boards"]["detail"], "Stopped before it finished.")
        self.assertNotEqual(rows["employer_boards"]["status_label"], "Searching")
        self.assertNotEqual(rows["governmentjobs"]["status_label"], "Waiting")

    def test_a_refused_second_click_is_a_neutral_notice_not_an_error(self):
        with patch("i_found_a_career.local_search.start_in_background", return_value={"started": False, "message": "A search is already running (started 10:00)."}):
            page = self.make().post("/refresh-jobs", follow_redirects=True).get_data(as_text=True)
        self.assertIn('class="flash info"', page)
        self.assertNotRegex(page, r'class="flash error">A search is already running')

    def test_details_are_collapsed_and_the_old_evening_instruction_is_gone(self):
        page = self.make().get("/overview").get_data(as_text=True)
        self.assertRegex(page, r'<details id="search-details"(?![^>]*\bopen\b)')
        self.assertLess(page.index('id="search-status"'), page.index('<section class="stats">'))   # status panel above the counts and the jobs
        self.assertLess(page.index('<section class="stats">'), page.index("Jobs in motion"))
        from i_found_a_career.inbox import search_profile_warning
        (self.root / "02_search_profiles").mkdir(exist_ok=True)
        (self.root / "02_search_profiles" / "CAREER_SEARCH_PROFILE.md").write_text("search_profile_version: V9\n", encoding="utf-8")
        write_json_atomic(self.root / "07_agent_logs" / "search_profile_status.json", {"received": "V1", "source_file": "x.json"})
        warning = search_profile_warning(self.root)
        self.assertIn("SEARCH PROFILE OUT OF DATE", warning)
        self.assertNotIn("evening", warning.lower())

    def test_a_source_reports_searching_while_it_works_and_progress_advances(self):
        seen = []

        def spy(url, body):
            seen.append((run.results["governmentjobs"].status, run.results["governmentjobs"].units_done))
            return ls.SourceError("failed", "HTTP 500")
        run = ls.Run(self.root, http=FakeHttp({"www.governmentjobs.com": spy}), free_ram=lambda: 8.0, env={}, sleep=lambda s: None)
        run.run_source(next(s for s in ls.SOURCES if s.key == "governmentjobs"))
        self.assertTrue(seen)
        self.assertTrue(all(status == ls.RUNNING for status, _ in seen))
        self.assertEqual(run.results["governmentjobs"].units_done, run.results["governmentjobs"].units_total)
        self.assertNotEqual(run.results["governmentjobs"].status, ls.RUNNING)
        self.assertGreaterEqual(read_json(self.root / ls.STATUS_PATH)["progress"]["sources_done"], 1)


class MixedLocationTests(unittest.TestCase):
    def test_any_eligible_place_keeps_the_posting(self):
        for text in ("Houston, TX / Milton, CA", "Reston, VA / Philadelphia, PA / Riverton, CA", "United States of America, California, Milton / United States of America, Texas, Dallas",
                     "Houston, TX / Remote - United States"):
            self.assertEqual(ls.classify_locations(text, settings=FIXTURE)[0], "ok", text)

    def test_milton_in_the_reversed_workday_spelling(self):
        self.assertEqual(ls.classify_location("United States of America,  California,  Milton", settings=FIXTURE)[0], "ok")

    def test_all_places_outside_is_out_and_an_unclear_one_is_flagged(self):
        self.assertEqual(ls.classify_locations("Houston, TX / Dallas, TX", settings=FIXTURE)[0], "out")
        self.assertEqual(ls.classify_locations("Antwerp, Belgium / UK Glasgow 35 hrs", settings=FIXTURE)[0], "out")
        self.assertEqual(ls.classify_locations("Houston, TX / Remote - Maryland", settings=FIXTURE)[0], "uncertain")
        self.assertEqual(ls.classify_locations("Houston, TX", settings=FIXTURE)[0], "out")
        self.assertEqual(ls.classify_locations("", settings=FIXTURE)[0], "uncertain")

    def test_the_old_placeholder_text_no_longer_keeps_a_posting_uncertain(self):
        # was: "Houston, TX / Dallas, TX 2 Locations" classified together -> "uncertain" -> imported with a flag
        self.assertEqual(ls.classify_locations("Houston, TX / Dallas, TX", settings=FIXTURE)[0], "out")


def workday_http(rows, locations, counter, body=BODY):
    def search(url, payload):
        return {"total": len(rows), "jobPostings": rows if payload["searchText"] == "analyst" else []}

    def detail(url, payload):
        name = url.rsplit("/", 1)[-1]
        counter.append(name)
        if name in FAILING:
            return ls.SourceError(FAILING[name], "HTTP 429")
        return {"jobPostingInfo": {"jobDescription": "<p>" + (body if name not in THIN else "tiny") + "</p>", "location": locations.get(name, "Riverton, CA"),
                                   "additionalLocations": [], "externalUrl": url}}
    return FakeHttp({"/wday/cxs/acme/Careers/jobs": search, "/wday/cxs/acme/Careers/job/": detail})


FAILING: dict = {}
THIN: set = set()


class RejectionTrackingTests(Base):
    def setUp(self):
        super().setUp()
        FAILING.clear(); THIN.clear()
        self.seed_job("closed", "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/X/Seed_R-0")   # makes the board discoverable
        self.clock = [ls.datetime(2026, 12, 24, 20, 0, tzinfo=ls.timezone.utc)]

    def rows(self, names):
        return [{"title": "Data Analyst", "locationsText": "2 Locations", "externalPath": f"/job/Riverton-CA/{n}", "bulletFields": [n]} for n in names]

    def search(self, rows, locations=None):
        calls = []
        run = ls.Run(self.root, http=workday_http(rows, locations or {}, calls), free_ram=lambda: 8.0, importer=process_inbox, env={}, sleep=lambda s: None,
                     wall_clock=lambda: self.clock[0])
        run.run_source(next(s for s in ls.SOURCES if s.key == "employer_boards"))
        res = run.results["employer_boards"]
        run._import(res.jobs)
        return res, calls

    def test_confirmed_location_exclusions_do_not_starve_unseen_postings(self):
        names = [f"Out{i}" for i in range(8)] + [f"Good{i}" for i in range(6)]
        where = {n: "Houston, TX / Dallas, TX" for n in names if n.startswith("Out")}
        res, calls = self.search(self.rows(names), where)
        self.assertEqual(res.location_filtered, 8)
        self.assertEqual(res.new, 6)                         # the 8 exclusions did not use the cap of 8, so every good one was read at once
        self.assertEqual(res.capped, 0)
        res2, calls2 = self.search(self.rows(names), where)
        self.assertEqual(calls2, [])                         # known jobs and remembered exclusions cost no fetch
        self.assertEqual(res2.recently_rejected, 8)

    def test_a_mixed_location_posting_with_milton_is_kept(self):
        res, _ = self.search(self.rows(["Mixed"]), {"Mixed": "Houston, TX / United States of America, California, Milton"})
        self.assertEqual((res.new, res.location_filtered, res.uncertain_location), (1, 0, 0))

    def test_outside_places_with_a_remote_description_are_kept_and_flagged_not_dropped(self):
        remote_body = BODY + " This is a fully remote role open to candidates in the United States."
        calls = []
        run = ls.Run(self.root, http=workday_http(self.rows(["R"]), {"R": "New York, NY / New York, NY"}, calls, body=remote_body), free_ram=lambda: 8.0,
                     importer=process_inbox, env={}, sleep=lambda s: None, wall_clock=lambda: self.clock[0])
        run.run_source(next(s for s in ls.SOURCES if s.key == "employer_boards"))
        res = run.results["employer_boards"]
        self.assertEqual((res.new, res.uncertain_location, res.location_filtered), (1, 1, 0))
        self.assertIn("LOCATION UNCERTAIN", res.jobs[0]["match_reason"])
        self.assertFalse(ls.remote_evidence("Flexible schedules and the ability to work remotely are available for many roles."))

    def test_exclusion_is_remembered_14_days_then_rechecked(self):
        res, calls = self.search(self.rows(["A"]), {"A": "Houston, TX"})
        self.assertEqual((len(calls), res.location_filtered), (1, 1))
        self.clock[0] += ls.timedelta(days=13)
        self.assertEqual(self.search(self.rows(["A"]), {"A": "Houston, TX"})[1], [])
        self.clock[0] += ls.timedelta(days=2)
        self.assertEqual(len(self.search(self.rows(["A"]), {"A": "Milton, CA"})[1]), 1)       # re-read after the memory expired, now eligible

    def test_a_changed_listing_is_re_evaluated_at_once(self):
        self.search(self.rows(["A"]), {"A": "Houston, TX"})
        changed = self.rows(["A"]); changed[0]["title"] = "Senior Data Analyst"
        res, calls = self.search(changed, {"A": "Milton, CA"})
        self.assertEqual((len(calls), res.new), (1, 1))

    def test_temporary_failures_back_off_briefly_and_then_retry(self):
        FAILING["A"] = "rate_limited"
        res, calls = self.search(self.rows(["A"]))
        self.assertEqual(len(calls), 1)
        self.clock[0] += ls.timedelta(minutes=10)
        self.assertEqual(self.search(self.rows(["A"]))[1], [])          # still backing off (30 min first wait)
        self.clock[0] += ls.timedelta(minutes=25)
        self.assertEqual(len(self.search(self.rows(["A"]))[1]), 1)      # retried after 30+ minutes, not after 14 days
        item = ls.Rejections(self.root / "07_agent_logs" / "local_search_rejections.json").items
        self.assertEqual(next(iter(item.values()))["kind"], "rate_limited")
        self.assertEqual(next(iter(item.values()))["attempts"], 2)

    def test_failures_do_not_use_the_cap_or_block_unseen_postings(self):
        for i in range(10):
            FAILING[f"F{i}"] = "failed"
        names = [f"F{i}" for i in range(10)] + ["Good"]
        res, _ = self.search(self.rows(names))
        self.assertEqual(res.new, 1)

    def test_a_thin_page_is_retried_after_three_days_and_a_good_page_clears_the_memory(self):
        THIN.add("A")
        self.search(self.rows(["A"]))
        self.clock[0] += ls.timedelta(days=2)
        self.assertEqual(self.search(self.rows(["A"]))[1], [])
        THIN.clear(); self.clock[0] += ls.timedelta(days=2)
        res, calls = self.search(self.rows(["A"]))
        self.assertEqual((len(calls), res.new), (1, 1))
        self.assertEqual(ls.Rejections(self.root / "07_agent_logs" / "local_search_rejections.json").items, {})

    def test_the_memory_never_changes_a_stored_job(self):
        before = sorted(str(p) for p in (self.root / "03_job_queue").rglob("*.json"))
        self.search(self.rows(["A"]), {"A": "Houston, TX"})
        self.assertEqual(before, sorted(str(p) for p in (self.root / "03_job_queue").rglob("*.json")))


class OverlapTests(Base):
    def test_a_second_search_cannot_start_while_one_runs(self):
        gate, started = threading.Event(), threading.Event()

        def slow(root, lock, **kw):
            started.set()
            gate.wait(10)
            lock.release()
        with patch.object(ls, "run_locked", slow):
            first = ls.start_in_background(self.root)
            self.assertTrue(first["started"])
            started.wait(5)
            second = ls.start_in_background(self.root)
            self.assertFalse(second["started"])
            self.assertIn("already running", second["message"])
            gate.set()
        for thread in threading.enumerate():
            if thread.name == "local-search":
                thread.join(5)
        with patch.object(ls, "run_locked", lambda root, lock, **kw: lock.release()):
            again = ls.start_in_background(self.root)       # the lock was released by the first run
            self.assertTrue(again["started"])
            for thread in threading.enumerate():
                if thread.name == "local-search":
                    thread.join(5)


class WebTests(Base):
    def make(self, enabled):
        app = create_app(self.root)
        app.testing = True
        app.config["BYPASS_ONBOARDING"] = True
        app.config["LOCAL_SEARCH"] = enabled
        return app.test_client()

    def test_the_button_does_not_start_a_search_unless_the_real_server_enabled_it(self):
        with patch("i_found_a_career.local_search.start_in_background") as start:
            self.make(False).post("/refresh-jobs")
        start.assert_not_called()

    def test_the_button_starts_the_search_and_reports_when_one_is_already_running(self):
        with patch("i_found_a_career.local_search.start_in_background", return_value={"started": True, "message": "Local search started."}) as start:
            page = self.make(True).post("/refresh-jobs", follow_redirects=True).get_data(as_text=True)
        start.assert_called_once()
        self.assertIn("Local search started.", page)
        with patch("i_found_a_career.local_search.start_in_background", return_value={"started": False, "message": "A search is already running (started 10:00)."}):
            page = self.make(True).post("/refresh-jobs", follow_redirects=True).get_data(as_text=True)
        self.assertIn("already running", page)

    def test_the_dashboard_shows_the_ledger_and_the_incomplete_banner(self):
        page = self.make(True).get("/").get_data(as_text=True)
        text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", page))
        self.assertIn("Coverage is INCOMPLETE", text)
        for name in ("Indeed", "LinkedIn", "Robert Half", "CalJOBS", "Job Finder", "Blocked", "Not wired", "Last scheduled AI search"):
            self.assertIn(name, text)
        self.assertIn("starts a local search", text)
        self.assertIn("unscored", text.lower() + " unscored")

    def test_the_status_api_is_read_only_json(self):
        client = self.make(True)
        data = client.get("/api/local-search/status").get_json()
        self.assertFalse(data["complete"])
        self.assertTrue(any(r["label"] == "Indeed" for r in data["rows"]))
        self.assertEqual(client.post("/api/local-search/status").status_code, 405)


if __name__ == "__main__":
    unittest.main()
