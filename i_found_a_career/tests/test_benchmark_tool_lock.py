"""The manual Career benchmark tool must take the shared local-model lock (it used to call Ollama directly)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import model_benchmark as mb  # noqa: E402
from i_found_a_career import resource_policy as rp  # noqa: E402


class BenchmarkToolLockTests(unittest.TestCase):
    def test_it_waits_for_and_refuses_beside_another_lock_holder_without_calling_ollama(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
            args = SimpleNamespace(lock_wait_s=0.3, min_free_ram_gb=0, read_timeout_s=5, wall_cap_s=5)
            with rp.model_lock(None, 1.0), patch.object(mb.requests, "post", side_effect=AssertionError("Ollama was called beside another holder")):
                result = mb.run_call("qwen3.5:4b", "hello", 2048, 64, None, args)
            self.assertFalse(result["ok"])
            self.assertIn("refused", result["error"])

    def test_it_runs_the_locked_body_when_the_lock_is_free_and_releases_it(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
            args = SimpleNamespace(lock_wait_s=0.3)
            with patch.object(mb, "_run_call_locked", return_value={"ok": True, "model": "m"}) as locked:
                self.assertTrue(mb.run_call("m", "p", 2048, 64, None, args)["ok"])
            locked.assert_called_once()
            with rp.model_lock(None, 0.3):                             # released: we can take it now
                pass


if __name__ == "__main__":
    unittest.main()
