import json
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from i_found_a_career import launcher


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def kill_tree(pid):
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.pids = []
        self.cleanups = []

    def tearDown(self):
        for pid in self.pids:
            kill_tree(pid)
        for fn in self.cleanups:
            fn()

    def serve_foreign_html(self, port):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"<html>some other app</html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.cleanups.append(server.server_close)
        self.cleanups.append(server.shutdown)
        return server

    def test_already_running_is_reported_without_spawning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ident = {"app": "i_found_a_career", "protocol": 1, "root_id": launcher.root_id(root), "pid": 4242}
            with patch.object(launcher, "probe_identity", return_value=ident), \
                 patch.object(launcher.subprocess, "Popen") as popen:
                code, result = launcher.ensure(root, 8766, timeout=2)
            self.assertEqual(code, 0)
            self.assertEqual(result["status"], "already_running")
            self.assertEqual(result["url"], "http://127.0.0.1:8766/")
            popen.assert_not_called()

    def test_identity_for_another_root_is_foreign(self):
        with tempfile.TemporaryDirectory() as directory:
            ident = {"app": "i_found_a_career", "protocol": 1, "root_id": "0" * 16, "pid": 1}
            with patch.object(launcher, "probe_identity", return_value=ident), \
                 patch.object(launcher, "port_owner", return_value={}), \
                 patch.object(launcher.subprocess, "Popen") as popen:
                code, result = launcher.ensure(Path(directory), 8766, timeout=2)
            self.assertEqual(code, 3)
            self.assertEqual(result["status"], "foreign_port")
            popen.assert_not_called()

    def test_foreign_html_on_the_port_is_refused_and_left_alone(self):
        port = free_port()
        self.serve_foreign_html(port)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(launcher, "port_owner", return_value={}), patch.object(launcher.subprocess, "Popen") as popen:
                code, result = launcher.ensure(Path(directory), port, timeout=3)
        self.assertEqual(code, 3)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "foreign_port")
        popen.assert_not_called()
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass  # the foreign server is still there

    def test_foreign_non_http_socket_is_refused(self):
        port = free_port()
        server = socket.socket()
        server.bind(("127.0.0.1", port))
        server.listen(5)
        self.cleanups.append(server.close)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(launcher, "port_owner", return_value={}), patch.object(launcher.subprocess, "Popen") as popen:
                code, result = launcher.ensure(Path(directory), port, timeout=3)
        self.assertEqual(code, 3)
        self.assertEqual(result["status"], "foreign_port")
        popen.assert_not_called()

    def test_spawn_failure_message(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(launcher.subprocess, "Popen", side_effect=OSError("boom")):
                code, result = launcher.ensure(Path(directory), free_port(), timeout=2)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Could not start the app: boom", result["detail"])
        self.assertIn("career_server.log", result["log"])

    def test_two_concurrent_ensure_calls_spawn_once(self):
        port = free_port()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher_dir = Path(directory)
            results = []

            def call():
                results.append(launcher.ensure(root, port, timeout=30))

            threads = [threading.Thread(target=call) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            try:
                self.assertEqual(len(results), 2)
                for code, result in results:
                    self.assertEqual(code, 0, result)
                    self.pids.append(result.get("pid"))
                self.assertEqual({r["status"] for _, r in results}, {"started", "already_running"})
                self.assertEqual(len({r["pid"] for _, r in results}), 1, "both calls must see the same single server")
            finally:
                for _, r in results:
                    kill_tree(r.get("pid"))

    def test_main_prints_one_json_line(self):
        with tempfile.TemporaryDirectory() as directory:
            ident = {"app": "i_found_a_career", "protocol": 1, "root_id": launcher.root_id(Path(directory)), "pid": 7}
            with patch.object(launcher, "probe_identity", return_value=ident):
                import io
                import contextlib
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    code = launcher.main(["ensure", "--root", directory, "--port", "8766"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(buffer.getvalue())["status"], "already_running")


if __name__ == "__main__":
    unittest.main()
