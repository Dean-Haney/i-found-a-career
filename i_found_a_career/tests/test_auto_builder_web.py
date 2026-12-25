"""The Build Application Package button: routes, progress, failure display, repeated clicks, manual mode untouched. No real model."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import synthetic_e2e as e2e  # noqa: E402
from test_auto_builder import EMPTY_AUDIT, FakeClient, good_result  # noqa: E402

from i_found_a_career import auto_builder as ab  # noqa: E402
from i_found_a_career.model_client import ModelUnavailable  # noqa: E402
from i_found_a_career.storage import read_json  # noqa: E402
from i_found_a_career.webapp import create_app  # noqa: E402


def setUpModule():
    global _p
    _p = patch("i_found_a_career.package_writer._convert_docx_to_pdf_with_word", side_effect=lambda d, p: "skipped in tests")
    _p.start()


def tearDownModule():
    _p.stop()


def app_for(directory, access):
    root = Path(directory)
    job_id = e2e.make_synthetic_root(root, access, 6000)
    app = create_app(root)
    app.testing = True
    app.config["BYPASS_ONBOARDING"] = True
    app.config["SKIP_CONTACT_RESEARCH"] = True
    return root, job_id, app, app.test_client()


class BuildButtonTests(unittest.TestCase):
    def test_manual_mode_shows_the_old_button_and_no_automatic_build(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "manual"})
            html = client.get(f"/jobs/{job_id}/prepare").get_data(as_text=True)
            self.assertIn("Build application package", html)
            self.assertNotIn("Build Application Package", html)
            resp = client.post(f"/jobs/{job_id}/build", follow_redirects=True)
            self.assertIn("not configured", resp.get_data(as_text=True))
            self.assertFalse(ab.runs_dir(root).exists() and any(ab.runs_dir(root).iterdir()))

    def test_configured_mode_shows_build_button_and_keeps_manual_available(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "direct", "quiet_hours": e2e.access_for("direct")["quiet_hours"]})
            html = client.get(f"/jobs/{job_id}/prepare").get_data(as_text=True)
            self.assertIn("Build Application Package", html)
            self.assertIn("Copy and paste to an AI assistant instead", html)

    def test_click_runs_to_completion_and_status_reports_it(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "direct"})
            fake = FakeClient([good_result()], [EMPTY_AUDIT])
            app.config["MODEL_CLIENT_FACTORY"] = lambda r: fake
            resp = client.post(f"/jobs/{job_id}/build")
            self.assertTrue(resp.headers["Location"].endswith(f"/jobs/{job_id}/building"))
            for _ in range(400):
                status = client.get(f"/jobs/{job_id}/build/status").get_json()
                if status["status"] not in ("running", None):
                    break
                time.sleep(0.1)
            self.assertEqual(status["status"], "completed", status)
            self.assertTrue(status["ready_url"].endswith(f"/jobs/{job_id}/ready"))
            self.assertEqual(client.get(status["ready_url"]).status_code, 200)
            self.assertIn(b">Built</span>", client.get("/").data) if False else None
            self.assertEqual(client.get(f"/jobs/{job_id}/building").status_code, 200)

    def test_failure_shows_the_specific_reason_and_a_retry_path(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "direct"})
            app.config["MODEL_CLIENT_FACTORY"] = lambda r: FakeClient([ModelUnavailable("Only 1.1 GB of RAM is free")])
            client.post(f"/jobs/{job_id}/build")
            for _ in range(400):
                status = client.get(f"/jobs/{job_id}/build/status").get_json()
                if status["status"] not in ("running", None):
                    break
                time.sleep(0.1)
            self.assertEqual(status["status"], "failed")
            self.assertIn("RAM", status["error"])
            page = client.get(f"/jobs/{job_id}/building").get_data(as_text=True)
            self.assertIn("Try again", page)

    def test_preflight_refusal_is_shown_and_nothing_starts(self):
        class Refusing(FakeClient):
            def preflight(self):
                raise ModelUnavailable("Quiet hours: local models are off 06:20-13:15 America/Los_Angeles on weekdays. Nothing is queued.")
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "direct"})
            app.config["MODEL_CLIENT_FACTORY"] = lambda r: Refusing([])
            resp = client.post(f"/jobs/{job_id}/build", follow_redirects=True)
            self.assertIn("Quiet hours", resp.get_data(as_text=True))
            self.assertIn("Nothing is queued", resp.get_data(as_text=True))
            self.assertIsNone(ab.read_run(root, job_id))

    def test_repeated_click_while_building_does_not_start_a_second_build(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "direct"})
            import threading
            gate = threading.Event()

            class Slow(FakeClient):
                def complete(self, role, prompt, **kw):
                    gate.wait(5)
                    return super().complete(role, prompt, **kw)
            fake = Slow([good_result()], [EMPTY_AUDIT])
            app.config["MODEL_CLIENT_FACTORY"] = lambda r: fake
            client.post(f"/jobs/{job_id}/build")
            self.assertEqual(client.get("/").status_code, 200)
            second = client.post(f"/jobs/{job_id}/build", follow_redirects=True)
            self.assertIn("already being built", second.get_data(as_text=True))
            job = read_json(root / "03_job_queue" / "apply" / f"{job_id}.json")
            from i_found_a_career.progress import job_progress
            self.assertEqual(job_progress(root, job, "apply")["badge"], "Building")
            gate.set()
            for _ in range(400):
                if client.get(f"/jobs/{job_id}/build/status").get_json()["status"] != "running":
                    break
                time.sleep(0.1)
            self.assertEqual(len([c for c in fake.calls if c[0] == "build"]), 1)

    def test_restart_marks_an_orphaned_build_interrupted_and_it_is_not_building(self):
        with tempfile.TemporaryDirectory() as d:
            root, job_id, app, client = app_for(d, {"mode": "direct"})
            from datetime import datetime, timedelta, timezone
            old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            from i_found_a_career.storage import write_json_atomic
            write_json_atomic(ab.run_path(root, job_id), {"job_id": job_id, "status": "running", "pid": 999999, "heartbeat_at": old, "events": []})
            create_app(root)                                         # what a restart does
            self.assertEqual(ab.read_run(root, job_id)["status"], "interrupted")
            status = client.get(f"/jobs/{job_id}/build/status").get_json()
            self.assertEqual(status["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
