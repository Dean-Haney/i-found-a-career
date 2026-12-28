"""Prompt rules layering, byte-identical prompts for this installation, and a fresh-install check."""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from i_found_a_career.job_packet import packet_path
from i_found_a_career.preparation_queue import _build_prompt
from i_found_a_career.prompt_rules import BLOCK_NAMES, PromptRulesError, default_rules, load_prompt_rules
from i_found_a_career.setup_defaults import install_defaults, missing_for_first_run
from i_found_a_career.storage import read_json

ROOT = Path(__file__).resolve().parents[1]
GOLDENS = ROOT / "99_private_goldens"
PERSONAL_TOKENS = ("Thinking Cap",)


def rules_text(prompt: str) -> str:
    return prompt.split("\nCANONICAL JOB PACKET:")[0]


class DefaultRulesTests(unittest.TestCase):
    def test_every_block_has_a_generic_default_without_personal_content(self):
        rules = default_rules()
        self.assertEqual(set(rules.blocks), set(BLOCK_NAMES))
        self.assertEqual(rules.source, "default")
        prompt = rules_text(_build_prompt({}, {}, {}, True))
        for token in PERSONAL_TOKENS:
            self.assertNotIn(token, prompt, token)
        for token in ():
            self.assertNotIn(token, json.dumps(rules.blocks))

    def test_shipped_default_files_contain_no_personal_content(self):
        for relative in ("config/defaults/prompt_rules.default.json", "config/defaults/prohibited_claims.default.json",
                         "config/defaults/pre_application_scoring_rubric.default.txt",
                         "config/examples/agent_config.example.json", "config/examples/work_preferences.example.json",
                         "config/examples/verified_experience.example.json", "i_found_a_career/prompt_rules.py",
                         "i_found_a_career/setup_defaults.py"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            for token in PERSONAL_TOKENS + ("owner",):
                # whole words only: the published copy of this test has names redacted to "owner", which must not match "ownership"
                self.assertIsNone(re.search(r"(?<![A-Za-z])" + re.escape(token) + r"(?![A-Za-z])", text), f"{relative}: {token}")

    def test_prompt_builder_source_has_no_personal_text(self):
        source = (ROOT / "i_found_a_career" / "preparation_queue.py").read_text(encoding="utf-8")
        for token in ("Thinking Cap",):
            self.assertNotIn(token, source, token)


class LocalLayerTests(unittest.TestCase):
    def make_root(self, local=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        if local is not None:
            (root / "config").mkdir()
            (root / "config" / "personal_prompt_rules.json").write_text(json.dumps(local), encoding="utf-8")
        return root

    def test_no_local_file_uses_defaults(self):
        self.assertEqual(load_prompt_rules(self.make_root()).source, "default")

    def test_local_block_replaces_only_that_block_and_null_omits(self):
        root = self.make_root({"blocks": {"cover_evidence": "EVIDENCE: LOCAL TEXT", "cover_wording": None}})
        rules = load_prompt_rules(root)
        self.assertEqual(rules.source, "local")
        prompt = _build_prompt({}, {}, {}, True, rules)
        self.assertIn("EVIDENCE: LOCAL TEXT", prompt)
        self.assertNotIn("\nWORDING:", prompt)
        self.assertIn(default_rules().blocks["job_language"], prompt)

    def test_malformed_local_file_is_an_error_never_a_silent_default(self):
        for bad in ({"blocks": {"nonsense": "x"}}, {"blocks": {"cover_evidence": "two\nlines"}}, {"blocks": []}, {"x": 1}):
            with self.assertRaises(PromptRulesError):
                load_prompt_rules(self.make_root(bad))
        root = self.make_root()
        (root / "config").mkdir()
        (root / "config" / "personal_prompt_rules.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(PromptRulesError):
            load_prompt_rules(root)

    def test_cover_blocks_absent_when_no_cover_letter_requested(self):
        prompt = _build_prompt({}, {}, {}, False, default_rules())
        self.assertNotIn("COVER LETTER FOUNDATION", prompt)
        self.assertNotIn("FINAL REVIEW:", prompt)


@unittest.skipUnless((GOLDENS / "manifest.json").exists(), "private golden prompts not present on this machine")
class GoldenPromptTests(unittest.TestCase):
    def test_local_rules_reproduce_captured_prompts_byte_for_byte(self):
        manifest = json.loads((GOLDENS / "manifest.json").read_text(encoding="utf-8"))
        profile = read_json(ROOT / "00_profile" / "verified_experience.json")
        captured = GOLDENS / "work_preferences.as_captured.json"      # the input the prompts were captured with
        prefs = read_json(captured if captured.exists() else ROOT / "00_profile" / "work_preferences.json")
        rules = load_prompt_rules(ROOT)
        self.assertEqual(rules.source, "local")
        self.assertGreaterEqual(len(manifest), 20)
        for name, meta in manifest.items():
            job_id, cover = name.split("_cover")
            packet_file = packet_path(ROOT, job_id)
            if not packet_file.exists():
                continue
            text = _build_prompt(read_json(packet_file), profile, prefs, cover.startswith("1"), rules)
            self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(), meta["sha256"], name)


class FreshInstallTests(unittest.TestCase):
    def test_install_defaults_creates_missing_files_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = install_defaults(root)
            self.assertTrue(all(line.startswith("created") for line in first), first)
            for relative in ("config/agent_config.json", "config/pre_application_scoring_rubric.txt", "00_profile/prohibited_claims.json"):
                self.assertTrue((root / relative).exists(), relative)
            (root / "config" / "pre_application_scoring_rubric.txt").write_text("MINE", encoding="utf-8")
            second = install_defaults(root)
            self.assertTrue(all(line.startswith("kept existing") for line in second), second)
            self.assertEqual((root / "config" / "pre_application_scoring_rubric.txt").read_text(encoding="utf-8"), "MINE")
            self.assertEqual(missing_for_first_run(root), ["00_profile/verified_experience.json", "00_profile/work_preferences.json"])
            self.assertFalse((root / "00_profile" / "verified_experience.json").exists())

    def test_fresh_root_builds_a_prompt_from_examples_with_default_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_defaults(root)
            profile = json.loads((ROOT / "config/examples/verified_experience.example.json").read_text(encoding="utf-8"))
            prefs = json.loads((ROOT / "config/examples/work_preferences.example.json").read_text(encoding="utf-8"))
            rules = load_prompt_rules(root)
            self.assertEqual(rules.source, "default")
            prompt = _build_prompt({"job_id": "x"}, profile, prefs, True, rules)
            self.assertIn("Jordan Sample", prompt)
            for token in PERSONAL_TOKENS:
                self.assertNotIn(token, prompt, token)

    def test_cli_install_defaults_runs_on_a_fresh_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run([sys.executable, "-m", "i_found_a_career.cli", "--root", tmp, "install-defaults"],
                                  cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("STILL NEEDED: 00_profile/verified_experience.json", done.stdout)


if __name__ == "__main__":
    unittest.main()
