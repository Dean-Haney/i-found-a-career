"""The server must start with a hidden console. DETACHED_PROCESS makes Windows ignore CREATE_NO_WINDOW, so the venv's child
interpreter opens a Windows Terminal window (error 0x800700e8, 2026-12-13)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from i_found_a_career import launcher


@unittest.skipUnless(os.name == "nt", "Windows process flags")
class NoWindow(unittest.TestCase):
    def test_start_flags(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(launcher, "probe_identity", return_value=None), \
                patch.object(launcher, "_port_listening", return_value=False), \
                patch.object(launcher.subprocess, "Popen", side_effect=OSError("not started")) as popen:
            code, result = launcher.ensure(Path(directory), 8766, timeout=1)
        flags = popen.call_args.kwargs["creationflags"]
        self.assertTrue(flags & subprocess.CREATE_NO_WINDOW)
        self.assertFalse(flags & subprocess.DETACHED_PROCESS)
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
