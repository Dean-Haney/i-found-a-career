"""The benchmark harness's own safety: scoped residency edits exactly one line and restores exactly it, a crash marker restores, evidence is moved not deleted,
and the Ollama log parser separates token time from non-token time. No model is called."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import scoring_benchmark as sb  # noqa: E402

class ResidencyTests(unittest.TestCase):
    def test_the_harness_edits_no_configuration_file(self):
        text = Path(sb.__file__).read_text(encoding="utf-8")
        for forbidden in ("write_text(text", "ScopedResidency", "restore_from_marker", "machine.json\").write"):
            self.assertNotIn(forbidden, text)
        self.assertIn("keep_alive_override", text)

    @unittest.skipUnless((Path(__file__).resolve().parents[3] / "config" / "machine.json").is_file(), "needs Thinking Cap HQ (standalone checkout)")
    def test_the_client_passes_the_override_only_in_that_calls_environment(self):
        from i_found_a_career.model_client import HqClient
        envs = []

        class Proc:
            def __init__(self, env): envs.append(env)
            def communicate(self, payload): return json.dumps({"ok": True, "text": "{}", "model": "m", "provider": "ollama"}) + "\n", ""
            def kill(self): pass
        shared = Path(__file__).resolve().parents[3] / "THE_MACHINE" / "SHARED_TECHNICAL_INFRASTRUCTURE" / "AGENT_RUNTIME" / "career_bridge.py"
        with tempfile.TemporaryDirectory() as t:
            client = HqClient(Path(t), {"hq": {"python": sys.executable, "bridge": str(shared), "machine_config": str(shared.parents[3] / "config" / "machine.json")}},
                              runner=lambda *a, **k: Proc(k["env"]), free_ram=lambda: 8.0)
            client.preflight = lambda: None
            client.complete("build", "x", job_id="j")
            client.keep_alive_override = "2m"
            client.complete("build", "x", job_id="j")
            client.keep_alive_override = None
            client.complete("build", "x", job_id="j")
        self.assertEqual(["CAREER_KEEP_ALIVE_OVERRIDE" in e for e in envs], [False, True, False])
        self.assertEqual(envs[1]["CAREER_KEEP_ALIVE_OVERRIDE"], "2m")


class LogParserTests(unittest.TestCase):
    def test_token_time_and_non_token_time_are_separated(self):
        lines = ["time=... msg=\"llama-server GPU discovery watchdog timed out\"", "time=... msg=\"unable to refresh free memory, using old values\"",
                 "common_memory_breakdown_print: |   - CUDA0 (RTX 3070 Ti Laptop GPU) |  8191 = 7113 + (3167 = 2515 + 562 + 90) + -2089 |",
                 "llama_context: n_ctx                 = 16384",
                 "slot print_timing: id  0 | task 0 | prompt eval time =    4477.19 ms /  5899 tokens (    0.76 ms per token,  1317.57 tokens per second)",
                 "slot print_timing: id  0 | task 0 |        eval time =   11272.99 ms /   469 tokens (   24.09 ms per token,    41.52 tokens per second)",
                 '[GIN] 2026/12/23 - 15:12:52 | 200 |   29.49s |       127.0.0.1 | POST     "/api/generate"',
                 '[GIN] 2026/12/23 - 15:12:55 | 200 |       0s |       127.0.0.1 | GET      "/api/ps"']
        (call,) = sb.parse_ollama_log(lines)
        self.assertEqual((call["prompt_tokens"], call["gen_tokens"], call["n_ctx"], call["timeouts"], call["stale_gpu_reads"], call["gpu_free_in_runner_mib"]), (5899, 469, 16384, 1, 1, 7113))
        self.assertAlmostEqual(call["non_token_s"], 29.49 - 4.477 - 11.273, places=2)


class ArchiveTests(unittest.TestCase):
    def test_evidence_is_moved_not_deleted(self):
        from i_found_a_career import batch_scoring as bs
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for sub in ("", "_rejected", "_checkpoints", "_diagnostics"):
                (root / bs.PROVISIONAL_DIR / sub).mkdir(parents=True, exist_ok=True)
            (root / bs.PROVISIONAL_DIR / "j1.json").write_text("{}", encoding="utf-8")
            (root / bs.PROVISIONAL_DIR / "_checkpoints" / "j1.json").write_text("{}", encoding="utf-8")
            (root / bs.PROVISIONAL_DIR / "j2.json").write_text("{}", encoding="utf-8")
            bs.save_state(root, {"schema_version": 1, "jobs": {"j1": {"state": "provisional"}, "j2": {"state": "provisional"}}})
            moved = sb.archive_jobs(root, ["j1"], root / "dest")
            self.assertEqual(len(moved), 2)
            self.assertTrue(all(Path(m).is_file() for m in moved))
            self.assertTrue((root / bs.PROVISIONAL_DIR / "j2.json").is_file())            # other jobs untouched
            self.assertEqual(list(bs.load_state(root)["jobs"]), ["j2"])
            self.assertIn("j1", json.loads((root / "dest" / "state_entries.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless((Path(__file__).resolve().parents[3] / "config" / "machine.json").is_file(), "needs Thinking Cap HQ (standalone checkout)")
class HqSessionTests(unittest.TestCase):
    """HqClient.open_session with the REAL shared lock module (lock file redirected to a temp folder) and a fake bridge process."""

    def make(self, tmp, runner):
        from i_found_a_career.model_client import HqClient
        shared = Path(__file__).resolve().parents[3] / "THE_MACHINE" / "SHARED_TECHNICAL_INFRASTRUCTURE" / "AGENT_RUNTIME" / "career_bridge.py"
        client = HqClient(Path(tmp), {"hq": {"python": sys.executable, "bridge": str(shared), "machine_config": str(shared.parents[3] / "config" / "machine.json")}},
                          runner=runner, free_ram=lambda: 8.0)
        client.preflight = lambda: None
        client.loaded_models = lambda: []
        client.unload_model = lambda name: None
        return client

    def test_calls_in_a_session_carry_the_token_only_while_it_is_open_and_one_at_a_time(self):
        import os
        from unittest.mock import patch
        envs = []

        class Proc:
            def __init__(self, env): envs.append(env)
            def communicate(self, payload): return json.dumps({"ok": True, "text": "{}", "model": "m", "provider": "ollama"}) + "\n", ""
            def kill(self): pass
        with tempfile.TemporaryDirectory() as t, patch.dict(os.environ, {"LOCALAPPDATA": t}):
            client = self.make(t, lambda *a, **k: Proc(k["env"]))
            client.complete("build", "x", job_id="j")
            with client.open_session(["qwen3.5:4b", "llama3.1:8b"]) as session:
                client.complete("build", "x", job_id="j")
                self.assertIsNotNone(client.session)
                client.session.admit()                                                          # a call is in flight...
                with self.assertRaises(Exception):
                    client.complete("build", "x", job_id="j")                                     # ...so a second call on the same session is refused
                client.session.call_finished()
            self.assertTrue(session.report["confirmed"])
            self.assertIsNone(client.session)
            client.complete("build", "x", job_id="j")
        flags = ["MODEL_LOCK_SESSION_TOKEN" in e for e in envs]
        self.assertEqual(flags, [False, True, False])

    def test_the_deadline_cancels_the_in_flight_call_and_stops_new_ones(self):
        import os
        import threading
        from unittest.mock import patch
        from i_found_a_career.model_client import ModelUnavailable
        killed = threading.Event()

        class Slow:
            def __init__(self, env): self.stop = threading.Event()
            def communicate(self, payload): self.stop.wait(30); return "", ""
            def kill(self): killed.set(); self.stop.set()
        with tempfile.TemporaryDirectory() as t, patch.dict(os.environ, {"LOCALAPPDATA": t}):
            client = self.make(t, lambda *a, **k: Slow(k["env"]))
            session = client.open_session(["qwen3.5:4b", "llama3.1:8b"], max_hold_seconds=1.0)
            with session:
                started = __import__("time").monotonic()
                with self.assertRaises(ModelUnavailable) as caught:
                    client.complete("build", "x", job_id="j")
                self.assertIn("deadline", str(caught.exception))
                self.assertTrue(killed.is_set())
                self.assertLess(__import__("time").monotonic() - started, 10)
                with self.assertRaises(ModelUnavailable):
                    client.complete("audit", "x", job_id="j")                                     # nothing new is admitted after the deadline
            self.assertTrue(session.report["confirmed"])                                            # the model was confirmed idle, so the lock was released


class TemperatureWireTests(unittest.TestCase):
    @unittest.skipUnless((Path(__file__).resolve().parents[3] / "config" / "machine.json").is_file(), "needs Thinking Cap HQ (standalone checkout)")
    def test_the_bridge_payload_carries_a_temperature_only_when_the_caller_asks(self):
        from i_found_a_career.model_client import HqClient
        payloads = []

        class Proc:
            def __init__(self, env): pass
            def communicate(self, payload):
                payloads.append(json.loads(payload)); return json.dumps({"ok": True, "text": "{}", "model": "m", "provider": "ollama"}) + "\n", ""
            def kill(self): pass
        shared = Path(__file__).resolve().parents[3] / "THE_MACHINE" / "SHARED_TECHNICAL_INFRASTRUCTURE" / "AGENT_RUNTIME" / "career_bridge.py"
        with tempfile.TemporaryDirectory() as t:
            client = HqClient(Path(t), {"hq": {"python": sys.executable, "bridge": str(shared), "machine_config": str(shared.parents[3] / "config" / "machine.json")}},
                              runner=lambda *a, **k: Proc(k["env"]), free_ram=lambda: 8.0)
            client.preflight = lambda: None
            client.complete("build", "x", job_id="j")                          # application building / ordinary use: no temperature
            client.complete("build", "x", job_id="j", temperature=0.2)         # scoring
            client.complete("audit", "x", job_id="j")
        self.assertNotIn("temperature", payloads[0]); self.assertNotIn("temperature", payloads[2])
        self.assertEqual(payloads[1]["temperature"], 0.2)
