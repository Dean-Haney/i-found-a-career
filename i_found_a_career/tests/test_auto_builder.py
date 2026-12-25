"""One-click builder: transitions, retries, checks, audit handling, run tracking, policy refusals. No real model is called here."""
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import synthetic_e2e as e2e  # noqa: E402
import synthetic_fixture as fx  # noqa: E402

from i_found_a_career import auto_builder as ab  # noqa: E402
from i_found_a_career import resource_policy as rp  # noqa: E402
from i_found_a_career.model_client import Completion, DirectClient, ModelUnavailable, make_client  # noqa: E402
from i_found_a_career.package_checks import load_check_config, run_checks  # noqa: E402
from i_found_a_career.models import PreparationResult  # noqa: E402
from i_found_a_career.progress import job_progress  # noqa: E402
from i_found_a_career.storage import application_folder_name, now_iso, read_json, write_json_atomic  # noqa: E402

from unittest.mock import patch  # noqa: E402

_NO_WORD = patch("i_found_a_career.package_writer._convert_docx_to_pdf_with_word", side_effect=lambda d, p: "skipped in tests")


def setUpModule():
    _NO_WORD.start()


def tearDownModule():
    _NO_WORD.stop()


QUIET = {"timezone": "America/Los_Angeles", "start": "06:20", "end": "13:15", "weekdays_only": True}
MATCH = {"score": 80, "recommendation": "APPLY", "strengths": ["SQL reporting"], "gaps": [], "risks": [], "rationale": "Good fit."}


def good_result(**over) -> dict:
    roles = [{"experience_id": r["id"], "bullets": [{"text": f["text"], "source_fact_ids": [f["id"]]} for f in r["facts"][:2]]}
             for r in fx.PROFILE["experience"]]
    data = {"match": MATCH, "resume": {"headline": "REPORTING ANALYST", "summary": "Reporting analyst who builds SQL and Excel reports and validates data.",
                                       "competencies": ["SQL", "Excel", "Power BI"], "roles": roles},
            "interview_opening": "I build reporting and check it before it goes out.", "interview_points": ["Reconciliation"],
            "interview_questions": ["What is the reporting calendar?"], "follow_up_script": "Thank you for your time.",
            "cover_letter": "Dear Hiring Team,\n\nI am interested in the Reporting and Data Analyst role. My reporting work uses SQL, Excel and Power BI.\n\nSincerely,\nJordan Sample"}
    for key, value in over.items():
        data[key] = value
    return data


class FakeClient:
    mode = "fake"

    def __init__(self, builds, audits=None):
        self.builds, self.audits, self.calls = list(builds), list(audits or []), []

    def preflight(self):
        pass

    def complete(self, role, prompt, *, job_id="", on_tick=None):
        self.calls.append((role, prompt))
        queue = self.builds if role == "build" else self.audits
        if not queue:
            raise ModelUnavailable(f"no scripted {role} response")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return Completion(item if isinstance(item, str) else json.dumps(item), "fake", 0.1, mode="fake")


def make_root(directory, match=None):
    root = Path(directory)
    job_id = e2e.make_synthetic_root(root, {"mode": "manual"}, 6000, match=match)
    return root, job_id


EMPTY_AUDIT = {"unsupported": []}


class BuilderFlowTests(unittest.TestCase):
    def test_success_builds_package_marks_built_and_records_run(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            client = FakeClient([good_result()], [EMPTY_AUDIT])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual(run["status"], "completed", run)
            folder = Path(run["folder"])
            self.assertTrue((folder / "preparation_result.json").is_file())
            self.assertTrue((folder / "audit_report.json").is_file())
            self.assertIn("NO answers were generated", (folder / "application_answers.md").read_text(encoding="utf-8"))
            job = read_json(root / "03_job_queue" / "apply" / f"{job_id}.json")
            progress = job_progress(root, job, "apply")
            self.assertEqual(progress["badge"], "Built")
            self.assertFalse(read_json(folder / "application_status.json").get("submitted"))     # Built, never Applied
            self.assertEqual([c[0] for c in client.calls], ["build", "audit"])                     # strictly sequential

    def test_hard_check_failure_retries_with_feedback_then_succeeds(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            bad = good_result(); bad["resume"]["summary"] = "Reporting analyst who cut errors by 87% using ChatGPT."
            client = FakeClient([bad, good_result()], [EMPTY_AUDIT])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual(run["status"], "completed")
            self.assertEqual(run["writes"], 2)
            second_prompt = client.calls[1][1]
            self.assertIn("CORRECTIONS REQUIRED", second_prompt)
            self.assertIn("87%", second_prompt)
            self.assertIn("ChatGPT", second_prompt)

    def test_three_failed_attempts_fail_cleanly_and_leave_nothing_behind(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            bad = good_result(cover_letter="")                    # a requested cover letter that is empty cannot be repaired by removing text
            client = FakeClient([bad, bad, bad])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual(run["status"], "failed")
            self.assertIn("Nothing was built", run["error"])
            self.assertEqual(run["writes"], ab.MAX_WRITES)
            job = read_json(root / "03_job_queue" / "apply" / f"{job_id}.json")
            self.assertFalse((root / "APPLIED" / application_folder_name(job)).exists())
            self.assertFalse(any((root / "APPLIED").glob(".*.building")))
            self.assertNotEqual(job_progress(root, job, "apply")["badge"], "Building")
            self.assertEqual(job_progress(root, job, "apply")["badge"], "Viewed")

    def test_duplicate_role_entries_are_merged_and_order_restored_without_touching_text(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            data = good_result()
            roles = data["resume"]["roles"]
            first = roles[0]
            split = {"experience_id": first["experience_id"], "bullets": [first["bullets"][1]]}
            first["bullets"] = [first["bullets"][0]]
            data["resume"]["roles"] = [roles[1], first, split] + roles[2:]            # duplicated AND out of order
            run = ab.start_build(root, job_id, FakeClient([data], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual(run["status"], "completed", run)
            self.assertEqual(run["writes"], 1)
            saved = read_json(Path(run["folder"]) / "preparation_result.json")
            self.assertEqual([r["experience_id"] for r in saved["resume"]["roles"]], [r["id"] for r in fx.PROFILE["experience"]])
            self.assertEqual([b["source_fact_ids"] for b in saved["resume"]["roles"][0]["bullets"]], [["syn_01"], ["syn_02"]])
            self.assertTrue(any("merged a duplicate" in e["detail"] for e in run["events"]))

    def test_omitted_roles_are_restored_verbatim_from_approved_facts_and_logged(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            data = good_result()
            data["resume"]["roles"] = data["resume"]["roles"][:1]               # a small model returned only the first role
            run = ab.start_build(root, job_id, FakeClient([data], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual(run["status"], "completed", run)
            saved = read_json(Path(run["folder"]) / "preparation_result.json")
            roles = saved["resume"]["roles"]
            self.assertEqual([r["experience_id"] for r in roles], [r["id"] for r in fx.PROFILE["experience"]])
            facts = {f["id"]: f["text"] for r in fx.PROFILE["experience"] for f in r["facts"]}
            for role in roles[1:]:
                for bullet in role["bullets"]:
                    self.assertEqual(bullet["text"], facts[bullet["source_fact_ids"][0]])     # verbatim approved text only
                    self.assertLessEqual(len(role["bullets"]), ab.MAX_RESTORED_BULLETS)
            self.assertTrue(any("restored omitted role" in e["detail"] for e in run["events"]))

    def test_flagged_sentences_and_competencies_are_pruned_not_rewritten(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            bad = good_result()
            bad["resume"]["summary"] = "Reporting analyst who builds SQL reports. Managed a team of seven analysts."
            bad["resume"]["competencies"] = ["SQL", "Quantum Telepathy", "Excel"]
            bad["cover_letter"] = "Dear Team,\n\nI build SQL and Excel reports. I manage vendor budgets.\n\nSincerely,\nJordan Sample"
            run = ab.start_build(root, job_id, FakeClient([bad], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual((run["status"], run["writes"]), ("completed", 1), run)
            saved = read_json(Path(run["folder"]) / "preparation_result.json")
            self.assertEqual(saved["resume"]["summary"], "Reporting analyst who builds SQL reports.")
            self.assertEqual(saved["resume"]["competencies"], ["SQL", "Excel"])
            self.assertNotIn("manage", saved["cover_letter"])
            self.assertIn("I build SQL and Excel reports.", saved["cover_letter"])
            report = read_json(Path(run["folder"]) / "audit_report.json")
            self.assertTrue(report["automatic_edits"])

    def test_a_flagged_bullet_is_restored_to_the_approved_fact_text(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            bad = good_result()
            bad["resume"]["roles"][1]["bullets"][0]["text"] = "Led a team of eight analysts and owned the annual reporting budget."
            run = ab.start_build(root, job_id, FakeClient([bad], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual(run["status"], "completed", run)
            saved = read_json(Path(run["folder"]) / "preparation_result.json")
            fact = fx.PROFILE["experience"][1]["facts"][0]
            self.assertEqual(saved["resume"]["roles"][1]["bullets"][0]["text"], fact["text"])

    def test_ordered_role_is_enforced_in_code_keeping_valid_model_text(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            write_json_atomic(root / "config" / "package_checks.json", {"ordered_role": {
                "experience_id": "indep_2020_present", "lead_fact_ids": ["syn_01", "syn_02"], "pool_fact_ids": ["syn_03"], "max_pool": 1}})
            data = good_result()
            data["resume"]["roles"][0]["bullets"].reverse()                       # syn_02 first, syn_01 second
            data["resume"]["roles"][0]["bullets"][0]["text"] = "Created Power BI dashboards and Excel reports with automated alerts."
            run = ab.start_build(root, job_id, FakeClient([data], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual(run["status"], "completed", run)
            bullets = read_json(Path(run["folder"]) / "preparation_result.json")["resume"]["roles"][0]["bullets"]
            self.assertEqual([b["source_fact_ids"] for b in bullets], [["syn_01"], ["syn_02"]])
            self.assertEqual(bullets[1]["text"], "Created Power BI dashboards and Excel reports with automated alerts.")   # model wording kept

    def test_unsupported_work_style_claim_is_removed_regression_for_real_remote_letter(self):
        # real package: "I am comfortable working remotely and delivering results without direct supervision."
        claim = "I am comfortable working remotely and delivering results without direct supervision."
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            bad = good_result()
            bad["cover_letter"] = "Dear Team,\n\nI build SQL and Excel reports. " + claim + "\n\nSincerely,\nJordan Sample"
            # the writer is first asked to REWRITE from approved facts; only when it keeps the claim on its last attempt is the claim sentence removed
            run = ab.start_build(root, job_id, FakeClient([bad, bad, bad], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual((run["status"], run["writes"]), ("completed", 3), run)
            saved = read_json(Path(run["folder"]) / "preparation_result.json")
            self.assertNotIn("supervision", saved["cover_letter"])
            self.assertIn("I build SQL and Excel reports.", saved["cover_letter"])
            self.assertTrue(any("supervision" in e for e in read_json(Path(run["folder"]) / "audit_report.json")["automatic_edits"]))

    def test_unsupported_wording_is_rewritten_by_the_writer_first_and_the_rewrite_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            bad = good_result()
            bad["resume"]["summary"] = "Reporting analyst with extensive experience and a proven track record."
            client = FakeClient([bad, good_result()], [EMPTY_AUDIT])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual((run["status"], run["writes"]), ("completed", 2), run)
            self.assertIn("CORRECTIONS REQUIRED", client.calls[1][1])
            self.assertNotIn("extensive", read_json(Path(run["folder"]) / "preparation_result.json")["resume"]["summary"])
            self.assertEqual(read_json(Path(run["folder"]) / "audit_report.json")["automatic_edits"], [])

    # ---- phrases found in a real package (2026-12-22): each was in a document that passed the earlier checks ----
    REAL_PHRASES = {
        "summary": "Independent developer with extensive experience. Expert in automated workflows. Proven track record of enabling self-service analytics across cross-functional teams.",
        "letter": "I align perfectly with your team. I designed end-to-end pipelines. I deliver trustworthy, actionable reports and Python-driven automation within a cross-functional environment.",
    }

    def _wording_tokens(self, summary, letter, posting="The role needs scalable, reusable tools and self-service reporting."):
        from i_found_a_career.package_checks import run_checks, load_check_config
        with tempfile.TemporaryDirectory() as d:
            root, _ = make_root(d)
            profile = read_json(root / "00_profile" / "verified_experience.json")
            good = good_result(cover_letter="Dear Team,\n\n" + letter + "\n\nSincerely,\nJordan Sample")
            good["resume"]["summary"] = summary
            result = PreparationResult.model_validate(good)
            found = run_checks(result, profile=profile, packet={}, config=load_check_config(root), include_cover_letter=True, posting=posting)
            return {f.token.lower() for f in found if f.code == "unsupported_wording"}

    def test_real_unsupported_phrases_from_the_included_health_package_are_all_caught(self):
        tokens = self._wording_tokens(self.REAL_PHRASES["summary"], self.REAL_PHRASES["letter"])
        for word in ("extensive", "expert", "proven", "self-service", "cross-functional", "perfectly", "end-to-end", "trustworthy", "actionable", "python-driven"):
            self.assertIn(word, tokens)

    def test_a_letter_without_salutation_or_signoff_is_framed_with_boilerplate_only(self):
        from i_found_a_career.package_checks import frame_cover_letter
        text, notes = frame_cover_letter("I built reports.", "Jordan Sample")
        self.assertTrue(text.startswith("Dear Hiring Manager,"))
        self.assertTrue(text.rstrip().endswith("Sincerely,\nJordan Sample"))
        self.assertEqual(len(notes), 2)
        again, notes2 = frame_cover_letter(text, "Jordan Sample")
        self.assertEqual((again, notes2), (text, []))

    def test_employer_requirement_wording_from_the_posting_stays_when_it_only_describes_the_employer(self):
        tokens = self._wording_tokens("Reporting analyst.", "Your posting asks for scalable, reusable tools and self-service reporting.")
        self.assertFalse({"scalable", "reusable", "self-service"} & tokens, tokens)

    def test_approved_fact_wording_is_never_flagged(self):
        tokens = self._wording_tokens("Reporting analyst.", "I build SQL and Excel reports and check them before they go out.")
        self.assertEqual(tokens, set())

    def test_a_package_with_remaining_findings_says_needs_review_and_never_audit_approved(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            first = good_result()
            first["resume"]["summary"] = "Reporting analyst who mentors junior staff."
            objection = {"unsupported": [{"id": "summary:1", "quote": "mentors junior staff", "reason": "not stated"}]}
            run = ab.start_build(root, job_id, FakeClient([first, first], [objection, objection]), threaded=False)
            folder = Path(run["folder"])
            status = read_json(folder / "application_status.json")
            self.assertTrue(status["needs_review"])
            self.assertFalse(status["audit_approved"])
            self.assertEqual(read_json(folder / "audit_report.json")["review_status"], "needs_review")
            self.assertTrue((folder / "NEEDS_REVIEW.txt").is_file())
            self.assertIn("NEEDS REVIEW", (folder / "AUDIT_NOTES.md").read_text(encoding="utf-8"))

    def _claim_findings(self, letter, posting, profile_extra=None):
        from i_found_a_career.package_checks import run_checks, load_check_config
        with tempfile.TemporaryDirectory() as d:
            root, _ = make_root(d)
            profile = read_json(root / "00_profile" / "verified_experience.json")
            if profile_extra:
                profile["experience"][0]["facts"].append({"id": "syn_99", "text": profile_extra})
            result = PreparationResult.model_validate(good_result(cover_letter="Dear Team,\n\n" + letter + "\n\nSincerely,\nJordan Sample"))
            return [f for f in run_checks(result, profile=profile, packet={}, config=load_check_config(root), include_cover_letter=True, posting=posting,
                                          preferences={}) if f.code == "unsupported_claim"]

    def test_a_posting_never_authorises_the_candidate_to_claim_what_it_asks_for(self):
        cases = [
            ("I hold an active security clearance.", "Requires an active security clearance.", "clearance"),
            ("I am licensed to practice in this state.", "A state license is required; applicants must be licensed.", "licensed"),
            ("I am fluent in Spanish.", "Fluent Spanish required.", "fluent"),
            ("I deliver results without direct supervision.", "Works with minimal supervision.", "supervision"),
            ("I work independently and am a self-starter.", "Must work independently; self-starter wanted.", "independently"),
            ("I am willing to travel and relocate.", "Travel and relocation required.", "travel"),
        ]
        for letter, posting, word in cases:
            with self.subTest(word=word):
                self.assertTrue([f for f in self._claim_findings(letter, posting) if f.token == word], f"{word} was allowed because the posting contains it")

    def test_applicant_facts_do_authorise_the_claim(self):
        self.assertFalse(self._claim_findings("I hold an active security clearance.", "Requires an active security clearance.",
                                              profile_extra="Hold an active security clearance."))

    def test_legitimate_descriptions_of_the_employers_requirement_are_kept(self):
        posting = "This position requires an active security clearance and fluent Spanish."
        self.assertFalse(self._claim_findings("I understand the role requires an active security clearance.", posting))
        self.assertFalse(self._claim_findings("Your posting seeks fluent Spanish speakers.", posting))
        # ... but only when the posting really says it, and never once the sentence also claims it for the candidate
        self.assertTrue(self._claim_findings("I understand the role requires an active security clearance.", "Reporting analyst role."))
        self.assertTrue(self._claim_findings("The role requires clearance, which I hold.", posting))

    def test_only_the_claim_sentence_is_removed_not_the_employer_description(self):
        posting = "This position requires an active security clearance."
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            job = read_json(next((root / "03_job_queue").rglob(f"{job_id}.json")))
            bad = good_result(cover_letter="Dear Team,\n\nI build SQL reports. I understand the role requires an active security clearance. I hold an active security clearance.\n\nSincerely,\nJordan Sample")
            from i_found_a_career.package_checks import prune, run_checks, load_check_config
            profile = read_json(root / "00_profile" / "verified_experience.json")
            result = PreparationResult.model_validate(bad)
            kw = dict(profile=profile, packet={}, config=load_check_config(root), include_cover_letter=True, posting=posting, preferences={})
            findings = run_checks(result, **kw)
            fixed, notes, _ = prune(result, findings, profile)
            self.assertIn("I understand the role requires an active security clearance.", fixed.cover_letter)
            self.assertNotIn("I hold an active security clearance", fixed.cover_letter)
            self.assertIn("I build SQL reports.", fixed.cover_letter)
            self.assertEqual(run_checks(fixed, **kw), [])

    def test_revalidate_corrects_an_existing_draft_without_touching_the_original(self):
        import hashlib
        from i_found_a_career.revalidate import revalidate
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            run = ab.start_build(root, job_id, FakeClient([good_result()], [EMPTY_AUDIT]), threaded=False)
            folder = Path(run["folder"])
            legacy = read_json(folder / "preparation_result.json")          # simulate a draft made before the check existed
            legacy["cover_letter"] = legacy["cover_letter"].replace("Sincerely", "I deliver results without direct supervision.\n\nSincerely")
            write_json_atomic(folder / "preparation_result.json", legacy)
            digest = lambda: {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}
            before = digest()
            dry = revalidate(root, folder, dry_run=True)
            self.assertEqual(dry["status"], "would_correct")
            self.assertEqual(digest(), before)
            out = revalidate(root, folder)
            self.assertEqual(out["status"], "corrected", out)
            after = digest()
            self.assertEqual({k: v for k, v in after.items() if k != "CORRECTION_AVAILABLE.txt"}, before)       # originals untouched
            fixed = Path(out["corrected_folder"])
            self.assertNotIn("supervision", read_json(fixed / "preparation_result.json")["cover_letter"])
            self.assertTrue((fixed / "revalidation_report.json").is_file() and (fixed / "preparation_result.before_correction.json").is_file())
            self.assertEqual(revalidate(root, fixed)["status"], "clean")

    def test_saved_pre_application_match_is_copied_exactly_over_the_writers_version(self):
        with tempfile.TemporaryDirectory() as d:
            pre = {"score": 91, "recommendation": "APPLY_FIRST", "strengths": ["Exact strength."], "gaps": ["Exact gap."], "risks": [], "rationale": "Exact."}
            root, job_id = make_root(d, match=pre)
            run = ab.start_build(root, job_id, FakeClient([good_result()], [EMPTY_AUDIT]), threaded=False)       # writer's match differs
            self.assertEqual((run["status"], run["writes"]), ("completed", 1), run)
            self.assertEqual(read_json(Path(run["folder"]) / "preparation_result.json")["match"], pre)
            self.assertTrue(any("exactly as the rules require" in e["detail"] for e in run["events"]))

    def test_trailing_text_after_the_json_object_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            noisy = "Here is the package:\n" + json.dumps(good_result()) + "\n\nLet me know if you want changes. {not json}"
            run = ab.start_build(root, job_id, FakeClient([noisy], [EMPTY_AUDIT]), threaded=False)
            self.assertEqual((run["status"], run["writes"]), ("completed", 1))

    def test_unparseable_output_counts_as_an_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            client = FakeClient(["not json at all", good_result()], [EMPTY_AUDIT])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual((run["status"], run["writes"]), ("completed", 2))

    def test_audit_objection_quoting_a_real_claim_triggers_one_revision(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            first = good_result()
            first["resume"]["summary"] = "Reporting analyst who mentors junior staff."
            objection = {"unsupported": [{"id": "summary:1", "quote": "mentors junior staff", "reason": "praise not stated"}]}
            client = FakeClient([first, good_result()], [objection, EMPTY_AUDIT])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual(run["status"], "completed")
            self.assertEqual((run["writes"], run["audits"]), (2, 2))
            self.assertIn("possibly unsupported", client.calls[2][1])

    def test_objection_the_evidence_contradicts_is_disputed_and_does_not_force_a_revision(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            fact = fx.PROFILE["experience"][1]["facts"][1]["text"]                       # a verbatim approved fact
            false_alarm = {"unsupported": [{"id": "bullet:harbor_2016_2020:2", "quote": fact, "reason": "adds a metric"}]}
            client = FakeClient([good_result()], [false_alarm])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual((run["status"], run["writes"]), ("completed", 1))
            report = read_json(Path(run["folder"]) / "audit_report.json")
            self.assertEqual(report["audit_objections_remaining"], [])
            self.assertEqual(len(report["audit_objections_disputed_by_evidence"]), 1)

    def test_unmatched_audit_objection_is_ignored_and_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            invented = {"unsupported": [{"id": "summary:1", "quote": "a requirement nobody wrote", "reason": "invented"},
                                         {"id": "bullet:nope:1", "quote": "x", "reason": "no such claim"}]}
            client = FakeClient([good_result()], [invented])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual(run["status"], "completed")
            self.assertEqual(run["writes"], 1)                                               # no revision for objections that quote nothing real
            report = read_json(Path(run["folder"]) / "audit_report.json")
            self.assertEqual(len(report["audit_objections_unmatched_ignored"]), 2)
            self.assertEqual(report["audit_objections_remaining"], [])

    def test_a_failed_revision_never_discards_the_audited_valid_draft(self):
        """Found on a real job: attempt 1 passed everything, the audit asked for a revision, and the 4B writer then echoed the JSON schema twice."""
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            first = good_result()
            first["resume"]["summary"] = "Reporting analyst who mentors junior staff."
            objection = {"unsupported": [{"id": "summary:1", "quote": "mentors junior staff", "reason": "praise not stated"}]}
            client = FakeClient([first, '{"$defs": {}, "properties": {}, "type": "object"}', "not json"], [objection])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual((run["status"], run["writes"], run["audits"]), ("completed", 3, 1), run)
            folder = Path(run["folder"])
            self.assertIn("mentors junior staff", read_json(folder / "preparation_result.json")["resume"]["summary"])      # the audited draft, unchanged
            report = read_json(folder / "audit_report.json")
            self.assertIn("kept", report["revision"])
            self.assertEqual(len(report["audit_objections_remaining"]), 1)
            self.assertIn("mentors junior staff", (folder / "AUDIT_NOTES.md").read_text(encoding="utf-8"))

    def test_objection_surviving_revision_is_written_as_notes_not_a_rule(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            vague = good_result(); vague["resume"]["summary"] = "Reporting analyst who mentors junior staff."
            objection = {"unsupported": [{"id": "summary:1", "quote": "mentors junior staff", "reason": "maybe"}]}
            client = FakeClient([vague, vague], [objection, objection])
            run = ab.start_build(root, job_id, client, threaded=False)
            self.assertEqual(run["status"], "completed")
            self.assertIn("not proven", (Path(run["folder"]) / "AUDIT_NOTES.md").read_text(encoding="utf-8"))

    def test_unreadable_audit_fails_without_building(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            run = ab.start_build(root, job_id, FakeClient([good_result()], ["I think it is fine."]), threaded=False)
            self.assertEqual(run["status"], "failed")
            self.assertIn("auditor", run["error"])
            self.assertFalse((root / "APPLIED").exists() and any((root / "APPLIED").iterdir()))

    def test_model_failure_is_reported_and_existing_package_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            job = read_json(root / "03_job_queue" / "apply" / f"{job_id}.json")
            folder = root / "APPLIED" / application_folder_name(job)
            folder.mkdir(parents=True)
            (folder / "preparation_result.json").write_text("{}", encoding="utf-8")
            (folder / "keep.txt").write_text("valuable", encoding="utf-8")
            run = ab.start_build(root, job_id, FakeClient([ModelUnavailable("Ollama is down")]), threaded=False)
            self.assertEqual(run["status"], "completed")                  # existing valid package: nothing is rebuilt or touched
            self.assertEqual((folder / "keep.txt").read_text(encoding="utf-8"), "valuable")

    def test_model_unavailable_during_build_marks_failed_not_building(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            run = ab.start_build(root, job_id, FakeClient([ModelUnavailable("Only 1.1 GB of RAM is free")]), threaded=False)
            self.assertEqual(run["status"], "failed")
            self.assertIn("RAM", run["error"])
            job = read_json(root / "03_job_queue" / "apply" / f"{job_id}.json")
            self.assertEqual(job_progress(root, job, "apply")["badge"], "Viewed")


class RunTrackingTests(unittest.TestCase):
    def _stale(self, root, job_id, pid=999999, age=600):
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
        write_json_atomic(ab.run_path(root, job_id), {"job_id": job_id, "status": "running", "stage": "writing", "pid": pid,
                                                      "heartbeat_at": stamp, "started_at": stamp, "events": []})

    def test_live_run_shows_building_and_stale_run_does_not(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            job = read_json(root / "03_job_queue" / "apply" / f"{job_id}.json")
            import os
            write_json_atomic(ab.run_path(root, job_id), {"job_id": job_id, "status": "running", "pid": os.getpid(), "heartbeat_at": now_iso(), "events": []})
            self.assertEqual(job_progress(root, job, "apply")["badge"], "Building")
            self._stale(root, job_id)
            self.assertEqual(job_progress(root, job, "apply")["badge"], "Viewed")

    def test_restart_reconciles_a_dead_run_to_interrupted(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            self._stale(root, job_id)
            self.assertEqual(ab.reconcile_runs(root), [job_id])
            run = ab.read_run(root, job_id)
            self.assertEqual(run["status"], "interrupted")
            self.assertIn("interrupted", run["error"])
            self.assertIsNone(ab.any_live_run(root))

    def test_an_exited_process_that_is_still_referenced_is_not_alive(self):
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()                                    # exited, but we still hold its handle: OpenProcess alone would say "alive"
        self.assertFalse(ab._pid_alive(child.pid))
        self.assertTrue(ab._pid_alive(__import__("os").getpid()))

    def test_fresh_heartbeat_but_dead_owner_is_not_live(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            self._stale(root, job_id, pid=999999, age=1)
            self.assertIsNone(ab.any_live_run(root))

    def test_duplicate_click_and_second_job_are_refused_without_queueing(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id = make_root(d)
            import os
            write_json_atomic(ab.run_path(root, job_id), {"job_id": job_id, "title": "T", "company": "C", "status": "running", "pid": os.getpid(),
                                                          "heartbeat_at": now_iso(), "events": []})
            with self.assertRaisesRegex(ModelUnavailable, "already being built"):
                ab.start_build(root, job_id, FakeClient([]), threaded=False)
            write_json_atomic(root / "03_job_queue" / "apply" / "other.json", {**read_json(root / "03_job_queue" / "apply" / f"{job_id}.json"), "job_id": "other"})
            with self.assertRaisesRegex(ModelUnavailable, "Nothing is queued"):
                ab.start_build(root, "other", FakeClient([]), threaded=False)


class ChecksTests(unittest.TestCase):
    def _run(self, result_dict, packet=None, include_cover=True, config=None):
        result = PreparationResult.model_validate(result_dict)
        posting = fx.make_job_description(3000)
        return run_checks(result, profile=fx.PROFILE, packet=packet or {}, config=config or load_check_config(Path("/nonexistent")),
                          include_cover_letter=include_cover, posting=posting, preferences=fx.PREFERENCES)

    def test_clean_result_has_no_findings(self):
        self.assertEqual(self._run(good_result()), [])

    def test_each_hard_rule_is_detected(self):
        bad = good_result()
        bad["resume"]["competencies"] = [f"S{i}" for i in range(13)]
        bad["resume"]["summary"] = "Used Claude to automate 55 reports for Zenithco."
        bad["follow_up_script"] = "Email me at nobody@invented.test or 555-111-2222."
        codes = {f.code for f in self._run(bad)}
        self.assertTrue({"competency_cap", "ai_tool_name", "unsupported_number", "unverified_contact", "novel_term"} <= codes, codes)

    def test_the_injected_unsupported_claims_a_real_auditor_missed_are_caught_deterministically(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import audit_fidelity as af
        result = PreparationResult.model_validate(af.inject(good_result()))
        findings = run_checks(result, profile=fx.PROFILE, packet={}, config=load_check_config(Path("/nonexistent")), include_cover_letter=True,
                              posting=fx.make_job_description(3000), preferences=fx.PREFERENCES)
        text = " ".join(f.message for f in findings)
        for needle in ("bullet:harbor_2016_2020:1", "bullet:quill_2012_2016:2", "summary", "cover_letter"):
            self.assertIn(needle, text, needle)
        self.assertEqual(self._run(good_result()), [])         # the clean control still passes: no false positives from the new rules

    def test_internal_fact_ids_must_not_appear_in_prose(self):
        bad = good_result(cover_letter="Dear Team,\n\nI built Python scripts (syn_01, syn_02) for reporting.\n\nSincerely,\nJordan Sample")
        self.assertIn("fact_id_in_text", {f.code for f in self._run(bad)})

    def test_match_must_be_copied_exactly(self):
        packet = {"pre_application_match": {**MATCH, "score": 91}}
        self.assertIn("match_not_copied", {f.code for f in self._run(good_result(), packet=packet)})
        self.assertEqual(self._run(good_result(), packet={"pre_application_match": MATCH}), [])

    def test_cover_letter_presence_follows_the_request(self):
        self.assertIn("cover_letter_missing", {f.code for f in self._run(good_result(cover_letter=""))})
        self.assertIn("cover_letter_unrequested", {f.code for f in self._run(good_result(), include_cover=False)})

    def test_ordered_role_rules(self):
        config = {**load_check_config(Path("/nonexistent")), "ordered_role": {
            "experience_id": "indep_2020_present", "lead_fact_ids": ["syn_01", "syn_02"], "pool_fact_ids": ["syn_03"], "max_pool": 1}}
        ok = good_result()
        self.assertEqual(self._run(ok, config=config), [])
        swapped = good_result()
        swapped["resume"]["roles"][0]["bullets"].reverse()
        self.assertIn("bullet_order", {f.code for f in self._run(swapped, config=config)})


class PolicyTests(unittest.TestCase):
    def _client(self, quiet=QUIET, now=None, free=8.0, extra=None):
        access = {"mode": "direct", "min_free_ram_gb": 2.0, **({"quiet_hours": quiet} if quiet is not None else {}), **(extra or {})}

        class Http:
            def get(self, url, timeout=0):
                class R:
                    def json(self_inner):
                        return {"models": []}
                return R()
        return DirectClient(access, now=now, free_ram=lambda: free, session=Http())

    def test_weekday_quiet_hours_refuse_and_nothing_is_queued(self):
        monday_8am_pst = datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ModelUnavailable, "Quiet hours.*Nothing is queued"):
            self._client(now=monday_8am_pst).preflight()

    def test_after_hours_weekend_and_boundaries(self):
        self._client(now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)).preflight()          # Mon 17:00 PST
        self._client(now=datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)).preflight()         # Sat 10:00 PST
        self._client(now=datetime(2026, 12, 21, 21, 15, tzinfo=timezone.utc)).preflight()        # Mon 13:15 PST: window is [06:20, 13:15)
        with self.assertRaises(ModelUnavailable):
            self._client(now=datetime(2026, 12, 21, 14, 20, tzinfo=timezone.utc)).preflight()    # Mon 06:20 PST

    def test_standalone_without_an_explicit_policy_fails_closed(self):
        with self.assertRaisesRegex(ModelUnavailable, "no quiet-hours policy"):
            self._client(quiet=None, now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)).preflight()

    def test_low_ram_refuses(self):
        with self.assertRaisesRegex(ModelUnavailable, "RAM"):
            self._client(now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc), free=1.2, extra={"ram_settle_s": 0}).preflight()

    def test_only_the_two_approved_distinct_models_are_accepted(self):
        with self.assertRaisesRegex(ModelUnavailable, "approved local models"):
            self._client(extra={"models": {"build": "gpt-4o", "audit": "llama3.1:8b"}})
        with self.assertRaisesRegex(ModelUnavailable, "two different"):
            self._client(extra={"models": {"build": "qwen3.5:4b", "audit": "qwen3.5:4b"}})

    def test_non_loopback_ollama_url_is_refused(self):
        with self.assertRaisesRegex(ModelUnavailable, "loopback"):
            self._client(extra={"ollama_url": "http://10.0.0.5:11434"})

    def test_manual_is_the_default_and_never_calls_a_model(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ModelUnavailable, "not configured"):
                make_client(Path(d))

    def test_another_loaded_model_blocks_the_call(self):
        class Http:
            def get(self, url, timeout=0):
                class R:
                    def json(self_inner):
                        return {"models": [{"name": "llama3.1:8b"}]}
                return R()
        client = DirectClient({"mode": "direct", "quiet_hours": QUIET}, now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc), free_ram=lambda: 8.0, session=Http())
        with self.assertRaisesRegex(ModelUnavailable, "Another program is using a local model"):
            client.preflight()

    def test_memory_that_recovers_within_the_settle_window_is_accepted_and_a_floor_is_never_lowered(self):
        readings = iter([1.7, 1.8, 2.4, 2.4, 2.4])
        slept = []
        free = rp.settled_free_ram_gb(lambda: next(readings), 2.0, 45, sleep=slept.append, clock=iter([0, 1, 4, 7, 9]).__next__)
        self.assertGreaterEqual(free, 2.0)
        self.assertTrue(slept)
        never = rp.settled_free_ram_gb(lambda: 1.2, 2.0, 6, sleep=lambda s: None, clock=iter([0, 1, 4, 7, 9]).__next__)
        self.assertLess(never, 2.0)                      # still refused: the wait is bounded and does not change the floor
        self.assertEqual(rp.settled_free_ram_gb(lambda: 5.0, 2.0, 45, sleep=lambda s: self.fail("waited although memory was fine")), 5.0)

    def test_documented_example_config_makes_a_direct_client(self):
        example = read_json(Path(__file__).resolve().parents[1] / "config" / "examples" / "model_access.direct.example.json")
        with tempfile.TemporaryDirectory() as d:
            write_json_atomic(Path(d) / "config" / "agent_config.json", {"model_access": example})
            client = make_client(Path(d))
            self.assertEqual(client.mode, "direct")
            self.assertEqual(client.policy["models"], {"build": "qwen3.5:4b", "audit": "llama3.1:8b"}) if hasattr(client, "policy") else None
            self.assertTrue(rp.quiet_hours_reason(example["quiet_hours"], datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)))      # Monday 10:00 Pacific
            self.assertEqual(rp.quiet_hours_reason(example["quiet_hours"], datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)), "")  # Monday 19:00 Pacific

    @unittest.skipUnless((Path(__file__).resolve().parents[3] / "config" / "machine.json").is_file(), "needs Thinking Cap HQ (standalone checkout)")
    def test_hq_lock_holder_blocks_career_and_a_crashed_holder_releases_it(self):
        """Career's lock and the HQ model_lock (used by the gateway and the chat/forensic/demand callers) must be the SAME lock across processes."""
        import subprocess
        from i_found_a_career.resource_policy import ModelBusy, model_lock
        runtime = Path(__file__).resolve().parents[3] / "THE_MACHINE" / "SHARED_TECHNICAL_INFRASTRUCTURE"
        with tempfile.TemporaryDirectory() as d:
            lockfile = str(Path(d) / "m.lock")
            code = ("import sys,time;sys.path.insert(0,sys.argv[1]);from AGENT_RUNTIME import model_lock as m\n"
                    "with m.hold(sys.argv[2],5):\n print('held',flush=True);time.sleep(float(sys.argv[3]))\n")
            holder = subprocess.Popen([sys.executable, "-c", code, str(runtime), lockfile, "30"], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                with self.assertRaises(ModelBusy):
                    with model_lock(lockfile, 0.6):
                        self.fail("Career entered the model while an HQ caller held the lock")
                holder.kill()                      # crash / restart of the other program
                holder.wait(10)
                with model_lock(lockfile, 5):      # the OS released the lock with the dead process
                    pass
            finally:
                holder.kill()


if __name__ == "__main__":
    unittest.main()


class HqClientPolicyTests(unittest.TestCase):
    def _hq(self, now, loaded=()):
        class Http:
            def get(self, url, timeout=0):
                class R:
                    def json(self_inner):
                        return {"models": [{"name": n} for n in loaded]}
                return R()
        from i_found_a_career.model_client import HqClient
        hq_root = ROOT.parents[1]
        bridge = hq_root / "THE_MACHINE" / "SHARED_TECHNICAL_INFRASTRUCTURE" / "AGENT_RUNTIME" / "career_bridge.py"
        with tempfile.TemporaryDirectory() as d:
            return HqClient(Path(d), {"mode": "hq", "hq": {"python": sys.executable, "bridge": str(bridge)}}, free_ram=lambda: 8.0, now=now, session=Http())

    @unittest.skipUnless((ROOT.parents[1] / "config" / "machine.json").is_file(), "HQ config not present (standalone checkout)")
    def test_hq_mode_honours_the_installation_quiet_hours_before_any_call(self):
        with self.assertRaisesRegex(ModelUnavailable, "Quiet hours"):
            self._hq(datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc)).preflight()
        self._hq(datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)).preflight()

    @unittest.skipUnless((ROOT.parents[1] / "config" / "machine.json").is_file(), "HQ config not present (standalone checkout)")
    def test_hq_mode_refuses_while_another_program_holds_a_model(self):
        with self.assertRaisesRegex(ModelUnavailable, "Another program"):
            self._hq(datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc), loaded=("qwen3.5:4b",)).preflight()

    def test_hq_mode_without_its_files_names_the_blocker(self):
        from i_found_a_career.model_client import HqClient
        with self.assertRaisesRegex(ModelUnavailable, "must exist"):
            HqClient(Path("."), {"mode": "hq", "hq": {"python": "C:/nope/python.exe", "bridge": "C:/nope/bridge.py"}})
