"""Provisional batch scoring, tested with a FAKE client only: no model is ever called.
Covers the source-linked claims (validation, rubric arithmetic and caps, the claim-by-claim audit), complete-response checkpoints and their
invalidation, bounded/cancellable unload waiting, the protected-work guard, grouping and scoped residency, and separation from accepted scores."""
import json
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from i_found_a_career import batch_scoring as bs
from i_found_a_career import local_search as ls
from tests import search_fixture
from i_found_a_career import scoring_claims as sc
from i_found_a_career.cli import initialize
from i_found_a_career.inbox import process_inbox
from i_found_a_career.model_client import Completion, DirectClient, ModelUnavailable
from i_found_a_career.storage import queue_file, read_json, write_json_atomic

APP_ROOT = Path(__file__).resolve().parents[1]
SENTENCE = "Build and maintain SQL reporting, Power BI dashboards and Excel automation for finance and operations leaders."
BODY = (SENTENCE + " Partner with stakeholders to define metrics, validate data quality and document processes. "
        "Fairview, CA is the home office and Remote - US candidates are considered. ") * 3
CTX = {"ctx": {"build": 16384, "audit": 12288}, "models": {"build": "qwen-fake", "audit": "llama-fake"}, "source": "test"}
FACTS = {"experience": [{"id": "r1", "title": "Analyst", "employer": "Northwind", "dates": "2015-2020",
                         "facts": [{"id": "f1", "text": "Built SQL Server reporting and Excel VBA automation for operations."},
                                   {"id": "f2", "text": "Validated data quality for month-end reconciliation."}]}], "skills": ["SQL", "Excel", "VBA"]}


def draft(**over):
    value = {"factors": {"A": 30, "B": 15, "C": 8, "D": 8, "E": 3, "F": 5},
             "claims": [{"kind": "strength", "text": "Built SQL Server reporting and Excel VBA automation.", "fact_ids": ["f1"]},
                        {"kind": "gap", "text": "The posting wants Power BI dashboards; the profile does not document Power BI.", "topic": "Power BI", "quote": SENTENCE},
                        {"kind": "risk", "text": "The role needs close stakeholder partnership on metrics.", "quote": "Partner with stakeholders to define metrics"}],
             "essential_mismatch": None, "rationale": "The reporting duties match documented SQL and Excel work. Power BI is the main undocumented tool."}
    value.update(over)
    return value


class FakeClient:
    """writer: list of raw texts or exceptions for role build; auditor likewise, or None = approve every claim id found in the prompt."""

    def __init__(self, writer=None, auditor=None, writer_model="qwen-fake", auditor_model="llama-fake", ps=None):
        self.writer = writer or [json.dumps(draft())]
        self.auditor, self.calls, self.prompts = auditor, [], []
        self.models = {"build": writer_model, "audit": auditor_model}
        self.allow_resident, self.unloaded, self.ps = frozenset(), [], ps
        self.digests, self.digest_error, self.temperatures = {}, None, []
        self.events, self.session, self.session_report = [], None, {"confirmed": True, "message": ""}

    def complete(self, role, prompt, *, job_id="", on_tick=None, temperature=None):
        self.temperatures.append(temperature)
        self.calls.append((role, job_id, set(self.allow_resident)))
        self.prompts.append(prompt)
        queue = self.writer if role == "build" else self.auditor
        if role == "audit" and queue is None:
            ids = re.findall(r"^(\w+:\d+) \[", prompt, flags=re.M)
            return Completion(json.dumps({"verdicts": [{"id": i, "ok": True} for i in ids]}), self.models[role], 1.0)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return Completion(item, self.models[role], 1.5)

    def model_parameters(self, name):
        return {"temperature": 1.0, "presence_penalty": 1.5, "top_p": 0.95}

    def model_digests(self, names):
        if self.digest_error:
            raise ModelUnavailable(self.digest_error)
        return {n: self.digests.get(n, "sha256:" + n) for n in names}

    def loaded_models(self):
        return list(self.ps() if callable(self.ps) else (self.ps or []))

    def open_session(self, models, *, cancel=None, max_hold_seconds=0):
        outer = self

        class Session:
            def __init__(self):
                self.cancelled = threading.Event()
                self.report = dict(outer.session_report)

            def __enter__(self):
                outer.events.append(("open", sorted(models), max_hold_seconds))
                outer.session = self
                return self

            def __exit__(self, *exc):
                outer.events.append(("close",))
                outer.session = None
                return False
        return Session()

    def unload_model(self, model):
        self.unloaded.append(model)


_saved_open_session = FakeClient.open_session


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize(self.root)
        (self.root / "config").mkdir(exist_ok=True)
        shutil.copy(APP_ROOT / "config" / "pre_application_scoring_rubric.txt", self.root / "config" / "pre_application_scoring_rubric.txt")
        write_json_atomic(self.root / "00_profile" / "verified_experience.json", FACTS)
        write_json_atomic(self.root / "00_profile" / "work_preferences.json", {"location": "Sample County"})
        self.settings = search_fixture.install(self.root)
        write_json_atomic(self.root / "00_profile" / "prohibited_claims.json", {"rules": ["Never claim Jira or Agile experience without new verified evidence."]})

    def tearDown(self):
        self.tmp.cleanup()

    def import_jobs(self, *specs):
        jobs = [{"title": t, "company": c, "location": loc, "compensation": "Not listed", "requisition": "", "source_url": url, "description": desc or BODY,
                 "match_reason": "Found by the local search of employer boards; not yet scored."} for t, c, loc, url, desc in specs]
        write_json_atomic(self.root / "09_job_inbox" / "incoming" / "2026-12-23_120000_local_search_shortlist.json",
                          {"schema_version": 1, "run_date": "2026-12-23", "generated_at": "2026-12-23T12:00:00-08:00", "producer": ls.PRODUCER,
                           "search_report": {"sources_searched": [], "access_failures": [], "new_count": len(jobs), "notes": ""}, "jobs": jobs})
        process_inbox(self.root)
        return list(bs._jobs(self.root))

    def one(self, location="Riverton, CA", title="Data Analyst", url="https://boards.greenhouse.io/acme/jobs/1", desc=None):
        return self.import_jobs((title, "Acme", location, url, desc))[0]

    def run_it(self, client, job, **kw):
        kw.setdefault("require_approval", None)
        kw.setdefault("context", CTX)
        kw.setdefault("protected_check", lambda: [])
        return bs.run(self.root, client, [job["job_id"]] if isinstance(job, dict) else job, **kw)

    def validate(self, value, location_kind="oc", **job_over):
        job = self.one()
        job = {**read_json(queue_file(self.root, job["job_id"])), **job_over}
        raw = value if isinstance(value, str) else json.dumps(value)
        return sc.validate_draft(raw, job, self.root, location_kind)


class ValidationTests(Base):
    def test_a_good_draft_is_accepted_and_the_code_does_the_arithmetic(self):
        result, problems = self.validate(draft())
        self.assertEqual(problems, [])
        self.assertEqual(result["factors"], {"A": 30, "B": 15, "C": 8, "D": 8, "E": 3, "F": 5, "G": 7, "H": 3})
        self.assertEqual((result["match"]["score"], result["match"]["recommendation"]), (79, "APPLY"))

    def test_the_writer_cannot_state_the_score_or_recommendation(self):
        _, problems = self.validate(draft(rationale="Strong match, score of 91, APPLY_FIRST."))
        self.assertTrue(any("computes those" in p for p in problems))

    def test_hard_rule_caps_are_applied_by_code_and_named_in_the_rationale(self):
        high = draft(factors={"A": 35, "B": 20, "C": 10, "D": 10, "E": 5, "F": 5})
        out, problems = self.validate(high, location_kind="outside")
        self.assertEqual((problems, out["match"]["score"]), ([], 49))
        self.assertEqual(out["factors"]["G"], 0)
        self.assertIn("Capped at 49", out["match"]["rationale"])
        mismatch = draft(factors=high["factors"], essential_mismatch={"quote": SENTENCE, "fact_ids": ["f1"]})
        out, problems = self.validate(mismatch)
        self.assertEqual((problems, out["match"]["score"]), ([], 59))
        self.assertIn("Capped at 59", out["match"]["rationale"])

    def test_factor_ranges_and_pay_are_enforced(self):
        self.assertTrue(self.validate(draft(factors={"A": 36, "B": 15, "C": 8, "D": 8, "E": 3, "F": 5}))[1])
        out, problems = self.validate(draft(factors={"A": 30, "B": 15, "C": 8, "D": 8, "E": 3, "F": 10}))     # pay not listed: the program sets F=5 whatever the writer wrote
        self.assertEqual((problems, out["factors"]["F"]), ([], 5))
        out, problems = self.validate(draft(factors={"A": 30, "B": 15, "C": 8, "D": 8, "E": 3}))              # and F may be left out
        self.assertEqual((problems, out["factors"]["F"]), ([], 5))
        ranged = self.validate(draft(factors={"A": 30, "B": 15, "C": 8, "D": 8, "E": 3, "F": 0}), compensation="$55,000 - $70,000")      # a range: the writer must pick inside it
        self.assertTrue(any("factor F" in p for p in ranged[1]))
        self.assertEqual(self.validate(draft(factors={"A": 30, "B": 15, "C": 8, "D": 8, "E": 3, "F": 7}), compensation="$55,000 - $70,000")[1], [])
        self.assertEqual(sc.pay_choices("$90,000 - $132,000", settings=self.settings), {10})                                                # $43 to $63 an hour, all at the top of the table
        self.assertEqual(sc.pay_choices("$55,000 - $70,000", settings=self.settings), {4, 7})                                                 # $26 to $34 an hour: a range allows what lies between
        self.assertEqual(sc.pay_choices("$22/hr", settings=self.settings), {0})
        self.assertEqual(sc.pay_choices("Not listed", settings=self.settings), {5})

    def test_claims_cite_numbered_posting_sentences_and_the_program_copies_the_exact_text(self):
        segments = sc.posting_segments(BODY)
        self.assertEqual(segments[0], SENTENCE)
        value = draft()
        value["claims"][1].pop("quote"); value["claims"][1]["src"] = 1                       # cited by number only
        out, problems = self.validate(value)
        self.assertEqual(problems, [])
        self.assertEqual(out["claims"][1]["quote"], SENTENCE)                                # copied by code, so it can never be a mis-typed quote
        value["claims"][1]["src"] = "S2"                                                     # the model may write the label
        self.assertEqual(self.validate(value)[1], [])
        for bad in (99, 0, [1, 2, 3, 4], "nope", True):
            value["claims"][1]["src"] = bad
            self.assertTrue(any("src must name" in p for p in self.validate(value)[1]), bad)
        value = draft(); value["claims"][2].pop("quote"); value["claims"][2]["src"] = [3]
        self.assertEqual(self.validate(value)[1], [])
        value = draft(); value["essential_mismatch"] = {"src": 1, "fact_ids": ["f1"]}
        self.assertEqual(self.validate(value)[0]["essential_mismatch"]["quote"], SENTENCE)

    def test_the_writer_prompt_numbers_every_posting_sentence_without_dropping_any(self):
        job = self.one()
        source = read_json(queue_file(self.root, job["job_id"]))
        prompt = bs.writer_prompt(self.root, source)
        from i_found_a_career.job_snapshot import snapshot_description
        segments = sc.posting_segments(snapshot_description(self.root, source))
        self.assertIn("NUMBERED", prompt)
        for i, text in enumerate(segments, 1):
            self.assertIn(f"[S{i}] {text}", prompt)
        self.assertNotIn("FULL JOB DESCRIPTION:\n", prompt)

    def test_a_valid_gap_in_the_writers_own_words_is_accepted(self):
        value = draft()
        value["claims"][1]["text"] = "Dashboard tooling the posting names is not something this profile shows."          # nothing like the posting's wording
        self.assertEqual(self.validate(value)[1], [])

    def test_an_invented_quote_is_rejected_by_code_but_topic_wording_is_left_to_the_auditor(self):
        value = draft()
        value["claims"][1].update(topic="Power BI certification", quote="Power BI certification and ten years of leadership")       # not in the posting
        self.assertTrue(any("copied exactly" in p for p in self.validate(value)[1]))
        value["claims"][1].update(topic="Mandarin", quote=SENTENCE)                       # quote exists; topic phrase is not in it: a hint, not a rejection
        draft_out, problems = self.validate(value)
        self.assertEqual(problems, [])
        self.assertFalse(draft_out["claims"][1]["topic_in_quote"])

    def test_phrase_presence_or_absence_is_a_hint_for_the_auditor_never_a_verdict(self):
        facts = sc.profile_facts(bs._profile_file(self.root, "verified_experience.json"))
        value = draft()
        value["claims"][1].update(text="Candidate has no SQL experience.", topic="SQL", quote=SENTENCE)          # contradicts the profile, but code does not decide
        out, problems = self.validate(value)
        self.assertEqual(problems, [])
        self.assertTrue(out["claims"][1]["profile_hits"])
        note = sc.audit_claims(out, facts)["gap:1"]["evidence"]
        self.assertIn("the profile text contains this phrase", note)
        self.assertIn("judge whether it shows the skill is held", note)
        value["claims"][1].update(text="No Kubernetes work is shown.", topic="Kubernetes", quote=SENTENCE)       # absent from the profile: still not proof
        out2, _ = self.validate(value)
        self.assertIn("NOT proof it is missing", sc.audit_claims(out2, facts)["gap:1"]["evidence"])

    def test_the_audit_is_what_rejects_a_negated_gap(self):
        job = self.one()
        value = draft(); value["claims"][1].update(text="Candidate has no SQL experience.", topic="SQL", quote=SENTENCE)
        verdicts = [{"id": "strength:1", "ok": True}, {"id": "gap:1", "ok": False, "why": "profile shows SQL"}, {"id": "risk:1", "ok": True}] \
            + [{"id": f"rationale:{i}", "ok": True} for i in range(1, 3)]
        client = FakeClient(writer=[json.dumps(value)], auditor=[json.dumps({"verdicts": verdicts})])
        out = self.run_it(client, job)
        self.assertEqual((out["scored"], out["unscored"]), (0, 1))
        reason = read_json(self.root / bs.PROVISIONAL_DIR / "_rejected" / f"{job['job_id']}.json")
        self.assertIn("profile shows SQL", json.dumps(reason))          # rejected by the audit's verdict, not for an incomplete audit

    def test_strengths_must_cite_real_fact_ids(self):
        value = draft()
        value["claims"][0]["fact_ids"] = ["nope"]
        self.assertTrue(any("must cite fact ids" in p for p in self.validate(value)[1]))
        value["claims"][0].pop("fact_ids")
        self.assertTrue(self.validate(value)[1])

    def test_location_formats(self):
        for text, ok in (("Onsite in Fairview, CA.", True), ("Onsite in Fairview, California.", True), ("Onsite in Fairview, CA 92626.", True),
                         ("Open to Remote, US candidates.", True), ("Onsite in Fairview, TX.", False), ("Onsite in Dallas, TX.", False)):
            value = draft(); value["claims"][2]["text"] = text
            self.assertEqual(self.validate(value)[1] == [], ok, text)

    def test_pay_risks_prohibited_terms_and_missing_pieces_are_rejected(self):
        value = draft(); value["claims"][2]["text"] = "Compensation of $90k is above target."
        self.assertTrue(any("pay" in p for p in self.validate(value)[1]))
        value = draft(); value["claims"][0]["text"] = "Strong Agile and Jira delivery."
        self.assertTrue(any("forbid" in p for p in self.validate(value)[1]))
        self.assertTrue(self.validate("not json")[1])
        self.assertTrue(self.validate(draft(claims=[]))[1])


class StageTests(Base):
    def test_a_good_job_becomes_provisional_with_every_claim_audited_and_nothing_else_changes(self):
        job = self.one(); path = queue_file(self.root, job["job_id"]); before = path.read_bytes()
        client = FakeClient()
        out = self.run_it(client, job)
        self.assertEqual((out["scored"], out["unscored"]), (1, 0))
        self.assertEqual(path.read_bytes(), before)
        record = bs.load_provisional(self.root, job["job_id"])
        self.assertEqual((record["status"], record["accepted"], record["match"]["score"], record["audit"]["claims_audited"]), ("provisional", False, 79, 5))
        audit_prompt = client.prompts[1]
        for needle in ("strength:1", "gap:1", "risk:1", "rationale:1", "missing topic: Power BI", "f1:"):
            self.assertIn(needle, audit_prompt)                                 # strengths, gaps, risks and rationale are ALL audited, with their evidence
        self.assertTrue(bs.scoring_required(read_json(path)))

    def test_an_objection_to_any_claim_kind_leaves_the_job_unscored(self):
        job = self.one()
        for kind_id in ("strength:1", "gap:1", "risk:1", "rationale:2"):
            ids = ["strength:1", "gap:1", "risk:1", "rationale:1", "rationale:2"]
            verdicts = [{"id": i, "ok": i != kind_id, **({} if i != kind_id else {"why": "not supported"})} for i in ids]
            tmp = FakeClient(auditor=[json.dumps({"verdicts": verdicts})])
            fresh = tempfile.TemporaryDirectory()
            try:
                self.root = Path(fresh.name); initialize(self.root); (self.root / "config").mkdir(exist_ok=True)
                shutil.copy(APP_ROOT / "config" / "pre_application_scoring_rubric.txt", self.root / "config" / "pre_application_scoring_rubric.txt")
                write_json_atomic(self.root / "00_profile" / "verified_experience.json", FACTS)
                write_json_atomic(self.root / "00_profile" / "prohibited_claims.json", {"rules": []})
                j = self.one()
                out = self.run_it(tmp, j)
                self.assertEqual(out["unscored"], 1, kind_id)
                self.assertIsNone(bs.load_provisional(self.root, j["job_id"]))
            finally:
                fresh.cleanup()

    def test_an_existing_quote_does_not_prove_support_the_auditor_decides(self):
        job = self.one()
        value = draft(); value["claims"][0].update(text="Led a 40-person engineering team at a large bank.", fact_ids=["f2"])     # real id, claim not what the fact says
        client = FakeClient(writer=[json.dumps(value)], auditor=[json.dumps({"verdicts": [{"id": "strength:1", "ok": False, "why": "fact does not say this"},
                                                                                           *[{"id": i, "ok": True} for i in ("gap:1", "risk:1", "rationale:1", "rationale:2")]]})])
        self.assertEqual(self.run_it(client, job)["unscored"], 1)

    def test_an_incomplete_audit_is_retried_once_then_refused(self):
        job = self.one()
        short = json.dumps({"verdicts": [{"id": "strength:1", "ok": True}]})
        client = FakeClient(auditor=[short, short])
        self.assertEqual(self.run_it(client, job)["unscored"], 1)
        self.assertEqual([c[0] for c in client.calls], ["build", "audit", "audit"])
        self.assertIn("no verdict for", bs.load_state(self.root)["jobs"][job["job_id"]]["reason"])
        job2 = self.one(url="https://boards.greenhouse.io/acme/jobs/2")
        client2 = FakeClient(auditor=[short, None]) if False else FakeClient(auditor=["nonsense", json.dumps({"verdicts": [{"id": i, "ok": True} for i in ("strength:1", "gap:1", "risk:1", "rationale:1", "rationale:2")]})])
        self.assertEqual(self.run_it(client2, job2)["scored"], 1)

    def test_two_diagnostics_in_the_same_instant_are_both_kept(self):
        with mock.patch.object(bs.time, "time", return_value=1000.0):
            bs.diagnostic(self.root, "j1", "writer_rejected", {"attempt": 1})
            bs.diagnostic(self.root, "j1", "writer_rejected", {"attempt": 2})
        self.assertEqual(sorted(read_json(f)["attempt"] for f in (self.root / bs.DIAGNOSTIC_DIR).glob("*.json")), [1, 2])

    def test_a_rejected_writer_answer_is_kept_as_diagnostic_only_and_never_a_score(self):
        job = self.one(); client = FakeClient(writer=["not json", "still not json"])
        self.assertEqual(self.run_it(client, job)["unscored"], 1)
        files = list((self.root / bs.DIAGNOSTIC_DIR).glob("*writer_rejected*.json"))
        self.assertEqual(len(files), 2)
        self.assertTrue(all(read_json(f)["diagnostic_only"] for f in files))
        self.assertIsNone(bs.load_provisional(self.root, job["job_id"]))
        self.assertIsNone(bs.load_checkpoint(self.root, job["job_id"]))

    def test_the_retry_is_told_the_specific_problems_and_can_succeed(self):
        job = self.one(); bad = draft(); bad["claims"][2]["text"] = "Onsite in Fairview, TX."
        client = FakeClient(writer=[json.dumps(bad), json.dumps(draft())])
        self.assertEqual(self.run_it(client, job)["scored"], 1)
        self.assertIn("'Fairview, TX' is not a place named", client.prompts[1])

    def test_prompts_must_fit_with_their_reserved_output_including_the_claims_in_the_audit(self):
        job = self.one(); client = FakeClient()
        small = {"ctx": {"build": 3000, "audit": 12288}, "models": CTX["models"], "source": "test"}
        out = self.run_it(client, job, context=small)
        self.assertEqual((out["unscored"], client.calls), (1, []))
        claims = sc.audit_claims(draft() | {"match": {}}, sc.profile_facts(FACTS))
        prompt = sc.audit_prompt(claims, FACTS, {}, {}, BODY)
        need = int(len(prompt) / bs.CHARS_PER_TOKEN) + bs.OUTPUT_RESERVE["audit"]
        tight = {"ctx": {"build": 16384, "audit": need - 400}, "models": CTX["models"], "source": "test"}
        client = FakeClient()
        out = self.run_it(client, job, context=tight)
        self.assertEqual([c[0] for c in client.calls], ["build"])             # the writer ran, the audit was refused before any call
        reason = bs.load_state(self.root)["jobs"][job["job_id"]]["reason"]
        self.assertIn("does not fit", reason); self.assertIn("nothing was truncated", reason)      # one claim plus its full evidence cannot fit: stop clearly

    def test_an_oversized_audit_is_split_into_claim_batches_with_full_evidence_and_exactly_one_verdict_per_claim(self):
        job = self.one()
        claims = sc.audit_claims(draft() | {"match": {}}, sc.profile_facts(FACTS))
        build = lambda subset: sc.audit_prompt(subset, FACTS, {}, {}, BODY)
        full = int(len(build(claims)) / bs.CHARS_PER_TOKEN) + bs.OUTPUT_RESERVE["audit"]
        one = max(int(len(build({k: v})) / bs.CHARS_PER_TOKEN) for k, v in claims.items()) + bs.OUTPUT_RESERVE["audit"]
        window = (full + one) // 2
        batches, why = bs.plan_audit_batches(claims, build, window)
        self.assertEqual(why, "")
        self.assertGreater(len(batches), 1)
        self.assertEqual(sorted(k for b in batches for k in b), sorted(claims))        # every claim in exactly one batch
        client = FakeClient()
        out = self.run_it(client, job, context={"ctx": {"build": 16384, "audit": window}, "models": CTX["models"], "source": "test"})
        self.assertEqual(out["scored"], 1)
        audits = [p for r, p in zip([c[0] for c in client.calls], client.prompts) if r == "audit"]
        self.assertEqual(len(audits), len(batches))
        for prompt in audits:                                                          # each batch carries the COMPLETE posting and facts
            self.assertIn(BODY.strip(), prompt); self.assertIn("APPROVED FACTS (complete)", prompt)
        record = bs.load_provisional(self.root, job["job_id"])
        self.assertEqual(record["audit"]["batches"], len(batches)); self.assertEqual(record["audit"]["claims_audited"], len(claims))

    def test_a_batched_audit_that_misses_or_contradicts_a_claim_leaves_the_job_unscored(self):
        job = self.one()
        claims = sc.audit_claims(draft() | {"match": {}}, sc.profile_facts(FACTS))
        build = lambda subset: sc.audit_prompt(subset, FACTS, {}, {}, BODY)
        full = int(len(build(claims)) / bs.CHARS_PER_TOKEN) + bs.OUTPUT_RESERVE["audit"]
        one = max(int(len(build({k: v})) / bs.CHARS_PER_TOKEN) for k, v in claims.items()) + bs.OUTPUT_RESERVE["audit"]
        ctx = {"ctx": {"build": 16384, "audit": (full + one) // 2}, "models": CTX["models"], "source": "test"}
        incomplete = FakeClient(auditor=[json.dumps({"verdicts": [{"id": "strength:1", "ok": True}]})])      # a batch answers with a verdict missing
        out = self.run_it(incomplete, job, context=ctx)
        self.assertEqual((out["scored"], out["unscored"]), (0, 1))
        self.assertIn("incomplete in batch", bs.load_state(self.root)["jobs"][job["job_id"]]["reason"])
        self.assertIsNone(bs.load_provisional(self.root, job["job_id"]))


class CheckpointTests(Base):
    def test_a_complete_validated_response_is_saved_before_the_audit_and_resume_skips_the_writer(self):
        job = self.one()
        stopped = FakeClient(auditor=[ModelUnavailable("free RAM fell")])
        out = self.run_it(stopped, job)
        self.assertEqual(out["status"], "stopped")
        ck = bs.load_checkpoint(self.root, job["job_id"])
        self.assertEqual((ck["state"], ck["writer"]["model"]), ("validated", "qwen-fake"))
        self.assertIn("claims", ck["draft"]); self.assertTrue(ck["response_text"])
        self.assertIsNone(bs.load_provisional(self.root, job["job_id"]))
        resumed = FakeClient()
        self.assertEqual(self.run_it(resumed, job)["scored"], 1)
        self.assertEqual([c[0] for c in resumed.calls], ["audit"])             # nothing that finished is repeated

    def test_a_stale_checkpoint_is_invalidated_explicitly_and_kept(self):
        job = self.one()
        self.run_it(FakeClient(auditor=[ModelUnavailable("stop")]), job)
        write_json_atomic(self.root / "00_profile" / "verified_experience.json", {**FACTS, "skills": ["SQL", "Excel", "VBA", "Python"]})      # the profile changed
        client = FakeClient()
        self.assertEqual(self.run_it(client, job)["scored"], 1)
        self.assertEqual(client.calls[0][0], "build")                           # rewritten, not reused
        kept = list((self.root / bs.CHECKPOINT_DIR / "_invalidated").glob("*.json"))
        self.assertEqual(len(kept), 1)
        self.assertIn("profile", read_json(kept[0])["invalidated_reason"])

    def test_a_changed_model_digest_under_the_same_name_invalidates_and_an_unresolvable_digest_stops(self):
        job = self.one()
        self.run_it(FakeClient(auditor=[ModelUnavailable("stop")]), job)
        ck = bs.load_checkpoint(self.root, job["job_id"])
        self.assertEqual(ck["fingerprint"]["writer_digest"], "sha256:qwen-fake")
        swapped = FakeClient(); swapped.digests = {"qwen-fake": "sha256:NEW-WEIGHTS"}          # same name, different model
        self.assertEqual(self.run_it(swapped, job)["scored"], 1)
        self.assertEqual(swapped.calls[0][0], "build")                                        # rewritten, not reused
        kept = list((self.root / bs.CHECKPOINT_DIR / "_invalidated").glob("*.json"))
        self.assertIn("writer_digest", read_json(kept[0])["invalidated_reason"])
        broken = FakeClient(); broken.digest_error = "Model 'qwen-fake' is not installed or has no digest; stopping."
        out = self.run_it(broken, self.one(url="https://boards.greenhouse.io/acme/jobs/2"))      # explicit stop, nothing called
        self.assertEqual(out["status"], "stopped"); self.assertIn("no digest", out["message"])
        self.assertEqual(broken.calls, [])

    def test_a_digest_that_changes_mid_run_stops_before_the_next_stage(self):
        job = self.one()
        client = FakeClient(); original = client.model_digests; state = {"n": 0}
        def drifting(names):
            state["n"] += 1
            return {n: ("sha256:x" if state["n"] < 3 else "sha256:CHANGED") for n in names}
        client.model_digests = drifting
        out = self.run_it(client, job)
        self.assertEqual(out["status"], "stopped"); self.assertIn("digest changed", out["message"])

    def test_every_version_component_invalidates(self):
        job = self.one(); source = read_json(queue_file(self.root, job["job_id"]))
        self.run_it(FakeClient(auditor=[ModelUnavailable("stop")]), job)
        ck = bs.load_checkpoint(self.root, job["job_id"])
        prompt = bs.writer_prompt(self.root, source)
        for key, other in (("writer_model", {**CTX, "models": {"build": "other", "audit": "llama-fake"}}), ("audit_model", {**CTX, "models": {"build": "qwen-fake", "audit": "other"}})):
            self.assertIn(key, bs.stale_reason(ck, bs.fingerprint(self.root, source, other, prompt)))
        self.assertIn("job", bs.stale_reason(ck, bs.fingerprint(self.root, {**source, "location": "Elsewhere"}, CTX, prompt)))
        self.assertIn("prompt", bs.stale_reason(ck, bs.fingerprint(self.root, source, CTX, prompt + " changed")))
        (self.root / "config" / "pre_application_scoring_rubric.txt").write_text("a different rubric", encoding="utf-8")
        self.assertIn("rubric", bs.stale_reason(ck, bs.fingerprint(self.root, source, CTX, prompt)))
        self.assertEqual(bs.stale_reason(ck, ck["fingerprint"]), "")


class CoordinationTests(Base):
    def test_unload_wait_is_bounded_cancellable_and_explicit(self):
        now = [0.0]
        clock, sleep = lambda: now[0], lambda s: now.__setitem__(0, now[0] + s)
        stuck = FakeClient(ps=["qwen3.5:4b"])
        with self.assertRaises(ModelUnavailable) as ctx:
            bs.wait_unloaded(stuck, seconds=5, clock=clock, sleep=sleep)
        self.assertIn("Still loaded after 5 s: qwen3.5:4b", str(ctx.exception))
        cancel = threading.Event(); cancel.set()
        with self.assertRaises(ModelUnavailable) as ctx:
            bs.wait_unloaded(stuck, seconds=60, cancel=cancel, clock=clock, sleep=sleep)
        self.assertIn("Cancelled", str(ctx.exception))
        gone = iter([["qwen3.5:4b"], ["qwen3.5:4b"], []])
        bs.wait_unloaded(FakeClient(ps=lambda: next(gone)), seconds=30, clock=clock, sleep=sleep)
        held = FakeClient(ps=["qwen-fake"]); held.allow_resident = frozenset({"qwen-fake"})
        bs.wait_unloaded(held, seconds=1, clock=clock, sleep=sleep)               # a model this run holds on purpose is not a reason to wait

    def test_a_stuck_model_stops_the_run_instead_of_continuing(self):
        job = self.one(); client = FakeClient(ps=["llama3.1:8b"])
        real = bs.wait_unloaded
        bs.wait_unloaded = lambda c, seconds=0.0, cancel=None, **k: real(c, seconds=0.0, cancel=cancel, clock=iter([0, 1, 2, 3]).__next__, sleep=lambda s: None)
        try:
            out = self.run_it(client, job)
        finally:
            bs.wait_unloaded = real
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(client.calls, [])

    def test_scoring_is_blocked_while_protected_work_runs_and_resumes_after(self):
        jobs = self.import_jobs(("Data Analyst", "Acme", "Riverton, CA", "https://boards.greenhouse.io/acme/jobs/1", None),
                                ("Data Analyst", "Acme", "Riverton, CA", "https://boards.greenhouse.io/acme/jobs/2", None))
        ids = [j["job_id"] for j in jobs]; client = FakeClient()
        out = bs.run(self.root, client, ids, require_approval=None, context=CTX, protected_check=lambda: ["26572 pythonw.exe"])
        self.assertEqual((out["status"], client.calls), ("stopped", []))
        self.assertIn("Protected work is running", out["message"])
        out = bs.run(self.root, client, ids, require_approval=None, context=CTX, protected_check=lambda: ["26572 pythonw.exe"] if len(client.calls) >= 2 else [])
        self.assertEqual(out["status"], "stopped")                                  # protected work appears after the first job's two calls
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(bs.run(self.root, client, ids, require_approval=None, context=CTX, protected_check=lambda: [])["scored"], 1)      # resumes: the first job is not repeated

    def test_if_protected_work_cannot_be_checked_scoring_stays_blocked(self):
        job = self.one(); client = FakeClient()

        def broken():
            raise ModelUnavailable("Cannot tell whether protected work is running; scoring stays blocked.")
        out = bs.run(self.root, client, [job["job_id"]], require_approval=None, context=CTX, protected_check=broken)
        self.assertEqual((out["status"], client.calls), ("stopped", []))

    def test_the_real_process_check_does_not_report_itself(self):
        found = bs.protected_processes()                      # runs the real read-only process listing
        self.assertFalse([f for f in found if "powershell" in f.lower()], found)

    def test_alternation_versus_grouped_order_and_scoped_residency(self):
        jobs = self.import_jobs(*[("Data Analyst", "Acme", "Riverton, CA", f"https://boards.greenhouse.io/acme/jobs/{i}", None) for i in range(3)])
        ids = [j["job_id"] for j in jobs]
        alt = FakeClient(); bs.run(self.root, alt, ids, require_approval=None, context=CTX, protected_check=lambda: [])
        self.assertEqual([c[0] for c in alt.calls], ["build", "audit"] * 3)
        for i in ids:                                                                  # reset for the second arm
            bs.provisional_path(self.root, i).unlink(); bs.checkpoint_path(self.root, i).unlink()
        (self.root / bs.STATE_PATH).unlink()
        grp = FakeClient(); bs.run(self.root, grp, ids, require_approval=None, context=CTX, protected_check=lambda: [], group_size=3, hold_models=True)
        self.assertEqual([c[0] for c in grp.calls], ["build"] * 3 + ["audit"] * 3)       # three separate Qwen requests, then three separate Llama audits
        self.assertEqual(len(grp.prompts), 6)
        self.assertTrue(all(c[2] == {"qwen-fake"} for c in grp.calls[:3]) and all(c[2] == {"llama-fake"} for c in grp.calls[3:]))
        self.assertEqual(grp.unloaded, ["qwen-fake", "llama-fake"])                    # exactly the models this run declared, at the switch and at the end
        self.assertEqual(grp.allow_resident, frozenset())

    def test_grouped_residency_runs_inside_one_session_per_group_and_is_refused_without_one(self):
        jobs = self.import_jobs(*[("Data Analyst", "Acme", "Riverton, CA", f"https://boards.greenhouse.io/acme/jobs/{i}", None) for i in range(4)])
        ids = [j["job_id"] for j in jobs]
        client = FakeClient()
        out = bs.run(self.root, client, ids, require_approval=None, context=CTX, protected_check=lambda: [], group_size=3, hold_models=True)
        self.assertEqual(out["scored"], 4)
        self.assertEqual([e[0] for e in client.events], ["open", "close", "open", "close"])          # one session per group, always closed
        self.assertEqual(client.events[0][1], ["llama-fake", "qwen-fake"])
        self.assertEqual(client.events[0][2], bs.SESSION_MAX_SECONDS)
        for i in ids:
            bs.provisional_path(self.root, i).unlink(); bs.checkpoint_path(self.root, i).unlink()
        (self.root / bs.STATE_PATH).unlink()
        plain = FakeClient(); del FakeClient.open_session
        try:
            refused = bs.run(self.root, plain, ids, require_approval=None, context=CTX, protected_check=lambda: [], group_size=3, hold_models=True)
        finally:
            FakeClient.open_session = _saved_open_session
        self.assertEqual((refused["status"], plain.calls), ("refused", []))

    def test_every_scoring_request_carries_the_low_temperature_and_the_effective_options_are_recorded(self):
        job = self.one(); client = FakeClient(writer=["not json", json.dumps(draft())])           # includes a retry
        self.assertEqual(self.run_it(client, job)["scored"], 1)
        self.assertGreaterEqual(len(client.temperatures), 3)
        self.assertEqual(set(client.temperatures), {bs.SCORING_TEMPERATURE})                  # first attempts, the retry and the audit all carry it
        record = bs.load_provisional(self.root, job["job_id"])
        for part in ("writer", "auditor"):
            options = record[part]["options"]
            self.assertEqual((options["temperature_requested"], options["presence_penalty_effective"], options["model_default_temperature"]), (0.2, 1.5, 1.0))
        self.assertEqual(bs.load_checkpoint(self.root, job["job_id"])["fingerprint"]["temperature"], 0.2)

    def test_production_alternation_never_opens_a_session(self):
        client = FakeClient(); self.run_it(client, self.one())
        self.assertEqual(client.events, [])

    def test_protected_work_is_checked_before_every_call_including_retries_and_audit_batches(self):
        job = self.one(); checks = []
        client = FakeClient(writer=["not json", json.dumps(draft())])                  # the first answer is rejected, so a retry happens
        def protected():
            checks.append(len(client.calls)); return []
        self.run_it(client, job, protected_check=protected)
        self.assertGreaterEqual(len([c for c in client.calls]), 3)
        self.assertTrue(set(range(len(client.calls))) <= set(checks))                  # a protected check preceded EVERY model request, not just each stage
        job2 = self.one(url="https://boards.greenhouse.io/acme/jobs/9")
        calls_seen = {"n": 0}
        stopper = FakeClient(writer=["not json", json.dumps(draft())])
        def starts_midway():
            return ["99 daily_warehouse_run.py"] if len(stopper.calls) >= 1 else []
        out = self.run_it(stopper, job2, protected_check=starts_midway)
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(len(stopper.calls), 1)                                        # the retry was NOT sent once protected work appeared
        self.assertIn("Protected work", out["message"])

    def test_the_session_deadline_stops_new_calls_and_an_unconfirmed_cancellation_is_reported(self):
        jobs = self.import_jobs(*[("Data Analyst", "Acme", "Riverton, CA", f"https://boards.greenhouse.io/acme/jobs/{i}", None) for i in range(2)])
        ids = [j["job_id"] for j in jobs]
        client = FakeClient()
        original = client.complete
        def expiring(role, prompt, **kw):
            result = original(role, prompt, **kw)
            if len(client.calls) == 1:
                client.session.cancelled.set()                                          # the deadline arrives after the first call
            return result
        client.complete = expiring
        client.session_report = {"confirmed": False, "message": "Cancellation could not be confirmed (test). The model lock is retained."}
        out = bs.run(self.root, client, ids, require_approval=None, context=CTX, protected_check=lambda: [], group_size=2, hold_models=True)
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(len(client.calls), 1)                                          # no new call after the deadline
        self.assertIn("could not be confirmed", out["message"])
        self.assertTrue(bs.checkpoint_path(self.root, ids[0]).is_file())               # the completed checkpoint is preserved

    def test_residency_is_cleared_even_when_the_run_stops(self):
        job = self.one(); client = FakeClient(auditor=[ModelUnavailable("RAM")])
        self.run_it(client, job, hold_models=True, group_size=2)
        self.assertEqual(client.allow_resident, frozenset())

    def test_a_client_only_unloads_a_model_it_declared_and_loaded_models_is_read_only(self):
        posted = []

        class Http:
            def get(self, url, timeout=0):
                class R:
                    def json(s): return {"models": [{"name": "qwen3.5:4b"}]}
                return R()

            def post(self, url, json=None, timeout=0):
                posted.append(json)
        client = DirectClient({"ollama_url": "http://127.0.0.1:11434"}, session=Http())
        self.assertEqual(client.loaded_models(), ["qwen3.5:4b"])
        with self.assertRaises(ModelUnavailable):
            client.unload_model("llama3.1:8b")
        client.allow_resident = frozenset({"qwen3.5:4b"})
        client.unload_model("qwen3.5:4b")
        self.assertEqual(posted, [{"model": "qwen3.5:4b", "keep_alive": 0}])


class GuardTests(Base):
    def test_no_run_without_the_approval_file(self):
        job = self.one(); client = FakeClient()
        self.assertEqual(bs.run(self.root, client, [job["job_id"]], context=CTX, protected_check=lambda: [])["status"], "refused")
        self.assertEqual(client.calls, [])
        write_json_atomic(self.root / bs.APPROVAL_PATH, {"scope": "pilot", "approved_by": "the owner"})
        self.assertEqual(bs.run(self.root, client, [job["job_id"]], context=CTX, protected_check=lambda: [])["scored"], 1)

    def test_a_different_model_answering_stops_the_run(self):
        job = self.one()
        out = self.run_it(FakeClient(writer_model="gpt-something"), job)
        self.assertEqual(out["status"], "stopped")
        self.assertIsNone(bs.load_provisional(self.root, job["job_id"]))

    def test_refused_while_the_local_search_or_another_scoring_run_holds_its_lock(self):
        job = self.one(); client = FakeClient()
        search_lock = ls.RunLock(self.root); self.assertTrue(search_lock.acquire())
        try:
            self.assertEqual(self.run_it(client, job)["status"], "refused")
        finally:
            search_lock.release()
        mine = bs.BatchLock(self.root); self.assertTrue(mine.acquire())
        try:
            self.assertEqual(self.run_it(client, job)["status"], "refused")
        finally:
            mine.release()
        self.assertEqual(client.calls, [])

    def test_attempts_are_capped_and_an_existing_score_is_never_replaced(self):
        job = self.one()
        for _ in range(3):
            self.run_it(FakeClient(writer=["bad"]), job)
        self.assertEqual(bs.load_state(self.root)["jobs"][job["job_id"]]["attempts"], bs.MAX_ATTEMPTS)
        other = self.one(url="https://boards.greenhouse.io/acme/jobs/9"); path = queue_file(self.root, other["job_id"])
        scored = read_json(path); scored["pre_application_match"] = {"score": 90, "recommendation": "APPLY_FIRST", "strengths": [], "gaps": [], "risks": [], "rationale": "x"}
        write_json_atomic(path, scored)
        client = FakeClient(); self.run_it(client, other)
        self.assertEqual((client.calls, read_json(path)["pre_application_match"]["score"]), ([], 90))

    def test_accepting_copies_through_the_validated_path_and_never_overwrites(self):
        job = self.one(); self.run_it(FakeClient(), job)
        bs.accept_provisional(self.root, job["job_id"])
        saved = read_json(queue_file(self.root, job["job_id"]))
        self.assertEqual((saved["pre_application_match"]["score"], saved["pre_application_match_source"]), (79, "local_model_provisional_accepted"))
        with self.assertRaises(ValueError):
            bs.accept_provisional(self.root, job["job_id"])


class PilotTests(Base):
    def setUp(self):
        super().setUp()
        specs = []
        for i in range(30):
            host = ["boards.greenhouse.io/a", "jobs.lever.co/b", "jobs.ashbyhq.com/c", "x.wd1.myworkdayjobs.com/en-US/S", "www.governmentjobs.com/careers/d", "www.roberthalf.com/us/en/job/e"][i % 6]
            where = ["Riverton, CA", "Remote - United States", "Houston, TX / Milton, CA", "Houston, TX / Dallas, TX", "New York, NY"][i % 5]
            specs.append((["Data Analyst", "Business Systems Analyst", "Reporting Analyst"][i % 3], f"Co{i}", where, f"https://{host}/job/{i}", BODY + f" unique {i}" * (i % 4)))
        self.import_jobs(*specs)

    def test_pilot_is_deterministic_at_most_12_and_has_a_reason_for_each_job(self):
        first, second = bs.select_pilot(self.root), bs.select_pilot(self.root)
        self.assertEqual([r["job_id"] for r in first], [r["job_id"] for r in second])
        self.assertLessEqual(len(first), 12)
        self.assertTrue(all(r["reason"] and r["slot"] for r in first))
        self.assertEqual(len({r["job_id"] for r in first}), len(first))
        self.assertTrue(any("milton" in r["location"].lower() for r in first))

    def test_plan_is_read_only_and_calls_no_model(self):
        before = sorted(str(p) for p in self.root.rglob("*") if p.is_file())
        plan = bs.plan(self.root)
        self.assertTrue(plan["pilot"] and all("writer_prompt_tokens_est" in r for r in plan["pilot"]))
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob("*") if p.is_file()))

    def test_location_only_orders_the_queue_it_never_excludes(self):
        queue = bs.candidates(self.root)
        self.assertEqual(len(queue), 30)
        self.assertEqual(bs.location_class(queue[0], root=self.root), "oc")
        self.assertEqual(bs.location_class(queue[-1], root=self.root), "outside")




if __name__ == "__main__":
    unittest.main()
