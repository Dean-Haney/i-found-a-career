"""Two-stage posting capture: plain HTTP first, headless Chromium only for JavaScript pages,
manual paste only when a site blocks automation or rendering fails."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests

from i_found_a_career import fetcher
from i_found_a_career.fetcher import PostingFetchBlocked, fetch_posting, posting_description, read_description
from i_found_a_career.storage import read_json, write_json_atomic
from i_found_a_career.webapp import create_app

URL = "https://careers.example.test/jobs/42"
BODY = "Build SQL Server reports, Excel automation, and reconciliations for operations leaders.\n" * 12
STATIC = f"<html><head><title>Reporting Analyst - Example Co</title></head><body><h1>Reporting Analyst</h1><div>{BODY}</div></body></html>"
SHELL = '<html><head><title>Careers</title></head><body><div id="root"></div><noscript>Enable JavaScript</noscript><script src="/app.js"></script></body></html>'
RENDERED = ('<html><head><title>Reporting Analyst at Example Co</title><script type="application/ld+json">'
            + json.dumps({"@type": "JobPosting", "title": "Reporting Analyst", "hiringOrganization": {"name": "Example Co"},
                          "description": BODY}) + f'</script></head><body><div id="root">{BODY}</div></body></html>')
RENDERED_CLOSED = ('<html><head><title>Reporting Analyst at Example Co</title></head><body><div id="root">'
                   '<h1>Reporting Analyst</h1><p>No longer accepting applications</p></div></body></html>')
NO_RENDER = AssertionError("Chromium must not be launched")


class Response:
    def __init__(self, status=200, text="", reason="OK"):
        self.status_code, self.text, self.reason = status, text, reason

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)


def client_for(root):
    app = create_app(root)
    app.testing = True
    app.config["BYPASS_ONBOARDING"] = True
    app.config["SKIP_CONTACT_RESEARCH"] = True
    return app.test_client()


class StagedFetchTests(unittest.TestCase):
    def test_1_static_html_uses_http_only(self):
        with patch("requests.get", return_value=Response(200, STATIC)), \
             patch.object(fetcher, "render_posting_html", side_effect=NO_RENDER):
            page = fetch_posting(URL)
        self.assertEqual(page.method, "http")
        self.assertEqual(posting_description(page)[1], "http")

    def test_2_json_ld_uses_structured_extraction(self):
        html = RENDERED.replace('<div id="root">' + BODY, '<div id="root">Apply now')
        with patch("requests.get", return_value=Response(200, html)), \
             patch.object(fetcher, "render_posting_html", side_effect=NO_RENDER):
            description, method = posting_description(fetch_posting(URL))
        self.assertEqual(method, "json_ld")
        self.assertTrue(description.startswith("Build SQL Server reports"))

    def test_3_and_4_javascript_shell_is_rendered_into_full_description(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_for(root)
            with patch("requests.get", return_value=Response(200, SHELL)), \
                 patch.object(fetcher, "render_posting_html", return_value=RENDERED) as render:
                response = client.post("/jobs/new", data={"mode": "url", "source_url": URL})
            render.assert_called_once_with(URL)
            self.assertEqual(response.status_code, 302)
            job = read_json(next((root / "03_job_queue" / "new").glob("*.json")))
            self.assertEqual((job["title"], job["company"]), ("Reporting Analyst", "Example Co"))
            metadata = read_json(root / "03_job_queue" / "records" / job["job_id"] / "source_snapshot_metadata.json")
            self.assertEqual(metadata["capture_method"], "browser_rendered")
            from i_found_a_career.job_snapshot import description_is_complete
            self.assertTrue(description_is_complete(root, job))
            page = client.get(f"/jobs/{job['job_id']}").data.decode("utf-8")
            self.assertIn(">Get Score</a>", page)
            self.assertIn("captured via browser rendered", page)

    def test_5_rendered_closed_posting_triggers_post_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_for(root)
            with patch("requests.get", return_value=Response(200, SHELL)), \
                 patch.object(fetcher, "render_posting_html", return_value=RENDERED_CLOSED):
                response = client.post("/jobs/new", data={"mode": "url", "source_url": URL}, follow_redirects=True)
            self.assertIn(b"POST CLOSED detected: No longer accepting applications", response.data)
            job = read_json(next((root / "03_job_queue" / "new").glob("*.json")))
            page = client.get(f"/jobs/{job['job_id']}").data.decode("utf-8")
            self.assertIn("POST CLOSED.", page)
            self.assertNotIn(">Get Score</a>", page)

    def test_6_access_control_never_renders(self):
        for status, reason in ((401, "Unauthorized"), (403, "Forbidden"), (429, "Too Many Requests")):
            with patch("requests.get", return_value=Response(status, reason=reason)), \
                 patch.object(fetcher, "render_posting_html", side_effect=NO_RENDER):
                with self.assertRaises(PostingFetchBlocked) as caught:
                    fetch_posting(URL)
            self.assertIn(f"blocked automated reading of this posting (HTTP {status}", str(caught.exception))
        challenge = "<html><body><h1>Just a moment...</h1><p>Verify you are human</p></body></html>"
        with patch("requests.get", return_value=Response(200, challenge)), \
             patch.object(fetcher, "render_posting_html", side_effect=NO_RENDER):
            with self.assertRaises(PostingFetchBlocked) as caught:
                fetch_posting(URL)
        self.assertIn("human check or sign-in", str(caught.exception))

    def test_7_render_failure_falls_back_to_manual_with_link_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_for(root)
            timeout = PostingFetchBlocked("careers.example.test - the job description could not be captured "
                                          "(the page did not finish loading in time). Paste the job description instead; the link is kept.")
            with patch("requests.get", return_value=Response(200, SHELL)), \
                 patch.object(fetcher, "render_posting_html", side_effect=timeout):
                response = client.post("/jobs/new", data={"mode": "url", "source_url": URL})
            page = response.data.decode("utf-8")
            self.assertEqual(response.status_code, 400)
            self.assertIn("did not finish loading in time", page)
            self.assertIn(" open>", page)
            self.assertEqual(page.count(f'value="{URL}"'), 2)
            self.assertFalse(list((root / "03_job_queue" / "new").glob("*.json")))

    def test_8_manual_paste_never_fetches_or_renders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_for(root)
            with patch("requests.get", side_effect=AssertionError("must not fetch")), \
                 patch.object(fetcher, "render_posting_html", side_effect=NO_RENDER):
                response = client.post("/jobs/new", data={"mode": "manual", "title": "Reporting Analyst",
                                                          "company": "Example Co", "source_url": URL, "description": BODY})
            self.assertEqual(response.status_code, 302)
            job = read_json(next((root / "03_job_queue" / "new").glob("*.json")))
            metadata = read_json(root / "03_job_queue" / "records" / job["job_id"] / "source_snapshot_metadata.json")
            self.assertEqual(metadata["capture_method"], "manual")

    def test_9_load_from_posting_uses_the_same_fallback(self):
        from i_found_a_career.job_snapshot import capture_job_snapshot, read_snapshot_metadata
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_for(root)
            job = {"job_id": "summary00001", "created_at": "2026-09-24T17:00:00+00:00", "status": "new",
                   "title": "Reporting Analyst", "company": "Example Co", "source_url": URL,
                   "description": "Short shortlist summary."}
            write_json_atomic(root / "03_job_queue" / "new" / "summary00001.json", job)
            capture_job_snapshot(root, job, job["description"], "scheduler_summary")
            with patch("requests.get", return_value=Response(200, SHELL)), \
                 patch.object(fetcher, "render_posting_html", return_value=RENDERED) as render:
                response = client.post("/jobs/summary00001/description", data={"description_action": "fetch"},
                                       follow_redirects=True)
            render.assert_called_once()
            self.assertIn(b"Full job description saved", response.data)
            self.assertEqual(read_snapshot_metadata(root, "summary00001")["capture_method"], "browser_rendered")

    def test_rendered_page_without_company_keeps_description_in_manual_form(self):
        rendered = f"<html><head><title>Careers</title></head><body><div id='root'>{BODY}</div></body></html>"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_for(root)
            with patch("requests.get", return_value=Response(200, SHELL)), \
                 patch.object(fetcher, "render_posting_html", return_value=rendered):
                response = client.post("/jobs/new", data={"mode": "url", "source_url": URL})
            page = response.data.decode("utf-8")
            self.assertEqual(response.status_code, 400)
            self.assertIn("could not reliably identify the company", page)
            self.assertIn(" open>", page)
            self.assertIn("Build SQL Server reports, Excel automation", page.split("<textarea")[1])
            self.assertIn(f'value="{URL}"', page)

    def test_read_description_reports_capture_method(self):
        provenance = {}
        with patch("requests.get", return_value=Response(200, SHELL)), \
             patch.object(fetcher, "render_posting_html", return_value=RENDERED):
            text = read_description(None, URL, provenance)
        self.assertTrue(text.startswith("Build SQL Server reports"))
        self.assertEqual(provenance["capture_method"], "browser_rendered")


class FakeTimeout(Exception):
    pass


class FakeError(Exception):
    pass


class FakeBrowserStack:
    """Minimal stand-in for playwright.sync_api that records whether the browser closed."""

    def __init__(self, status=200, goto_error=None, html=RENDERED):
        self.status, self.goto_error, self.html = status, goto_error, html
        self.closed = self.stopped = False
        stack = self

        class Page:
            def goto(self, url, wait_until, timeout):
                if stack.goto_error:
                    raise stack.goto_error
                return type("Resp", (), {"status": stack.status})()

            def wait_for_load_state(self, state, timeout):
                raise FakeTimeout("never idle")

            def inner_text(self, selector):
                return "stable text"

            def content(self):
                return stack.html

        class Browser:
            def new_page(self):
                return Page()

            def close(self):
                stack.closed = True

        class Manager:
            chromium = type("Chromium", (), {"launch": staticmethod(lambda headless: Browser())})()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                stack.stopped = True
                return False

        self.loader = lambda: ((lambda: Manager()), FakeTimeout, FakeError)


class BrowserLifecycleTests(unittest.TestCase):
    def render(self, stack):
        with patch.object(fetcher, "_load_playwright", stack.loader), patch.object(fetcher.time, "sleep"):
            return fetcher.render_posting_html(URL)

    def test_10_browser_closes_on_success(self):
        stack = FakeBrowserStack()
        self.assertEqual(self.render(stack), RENDERED)
        self.assertTrue(stack.closed and stack.stopped)

    def test_10_browser_closes_on_timeout_and_error_and_access_control(self):
        for stack, expected in ((FakeBrowserStack(goto_error=FakeTimeout("slow")), "did not finish loading in time"),
                                (FakeBrowserStack(goto_error=FakeError("net::ERR")), "browser could not load the page"),
                                (FakeBrowserStack(status=403), "blocked automated reading of this posting (HTTP 403)")):
            with self.assertRaises(PostingFetchBlocked) as caught:
                self.render(stack)
            self.assertIn(expected, str(caught.exception))
            self.assertTrue(stack.closed and stack.stopped)

    def test_missing_playwright_falls_back_cleanly(self):
        def missing():
            raise ImportError("No module named playwright")
        with patch.object(fetcher, "_load_playwright", missing):
            with self.assertRaises(PostingFetchBlocked) as caught:
                fetcher.render_posting_html(URL)
        self.assertIn("browser rendering is not installed", str(caught.exception))


class RealChromiumTests(unittest.TestCase):
    """End-to-end proof against a local JavaScript page. Skipped when Chromium is not installed."""

    def test_real_javascript_page_is_captured(self):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                playwright.chromium.launch(headless=True).close()
        except Exception as exc:
            self.skipTest(f"Chromium not available: {exc}")
        page = ("<html><head><title>Careers</title></head><body><div id='root'></div><script>"
                "setTimeout(function(){document.getElementById('root').innerText = " + json.dumps(BODY) + ";}, 300);"
                "</script></body></html>").encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/jobs/42"
            provenance = {}
            text = read_description(None, url, provenance)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(provenance["capture_method"], "browser_rendered")
        self.assertIn("Build SQL Server reports, Excel automation", text)


if __name__ == "__main__":
    unittest.main()
