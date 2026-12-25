"""Real-browser check of the Build Application Package pages: Edge (headless) driven over the DevTools protocol against a SYNTHETIC app on a free
loopback port with a deliberately slow scripted model. No real model, no real job data. Needs Microsoft Edge (or set TCP_BROWSER) and `websockets`.

  python tools/browser_check.py            prints a JSON result; exit 0 only if every scenario passes
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))
import synthetic_e2e as e2e  # noqa: E402
from test_auto_builder import EMPTY_AUDIT, FakeClient, good_result  # noqa: E402
from i_found_a_career.model_client import ModelUnavailable  # noqa: E402
from i_found_a_career.webapp import create_app  # noqa: E402

BROWSERS = [os.environ.get("TCP_BROWSER", ""), r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Google\Chrome\Application\chrome.exe"]


class SlowClient(FakeClient):
    def complete(self, role, prompt, **kw):
        time.sleep(4)
        return super().complete(role, prompt, **kw)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Page:
    def __init__(self, ws):
        self.ws, self.n = ws, 0

    async def call(self, method, **params):
        self.n += 1
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == self.n:
                return msg.get("result", {})

    async def js(self, expr):
        r = await self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        return r.get("result", {}).get("value")

    async def wait_for(self, expr, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if await self.js(expr):
                return True
            await asyncio.sleep(0.4)
        return False


def main() -> int:
    exe = next((b for b in BROWSERS if b and Path(b).is_file()), None)
    if not exe:
        print(json.dumps({"ok": False, "error": "no Edge/Chrome found; set TCP_BROWSER"}))
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="browser_check_"))
    patcher = patch("i_found_a_career.package_writer._convert_docx_to_pdf_with_word", side_effect=lambda d, p: "skipped")
    patcher.start()
    server = proc = None
    try:
        root = tmp / "app"
        ok_job = e2e.make_synthetic_root(root, {"mode": "direct"}, 6000)
        app = create_app(root)
        app.config.update(BYPASS_ONBOARDING=True, SKIP_CONTACT_RESEARCH=True)
        clients = {"ok": SlowClient([good_result()], [EMPTY_AUDIT])}
        app.config["MODEL_CLIENT_FACTORY"] = lambda r: clients["cur"]
        clients["cur"] = clients["ok"]
        from werkzeug.serving import make_server
        port = free_port()
        server = make_server("127.0.0.1", port, app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        # failure scenario: a second synthetic job whose writer never returns valid output
        fail_root = tmp / "app_fail"
        fail_job = e2e.make_synthetic_root(fail_root, {"mode": "direct"}, 6000)
        fail_app = create_app(fail_root)
        fail_app.config.update(BYPASS_ONBOARDING=True, SKIP_CONTACT_RESEARCH=True,
                               MODEL_CLIENT_FACTORY=lambda r: FakeClient(["not json"] * 3))
        fport = free_port()
        fserver = make_server("127.0.0.1", fport, fail_app, threaded=True)
        threading.Thread(target=fserver.serve_forever, daemon=True).start()
        dbg = free_port()
        proc = subprocess.Popen([exe, "--headless=new", "--disable-gpu", f"--remote-debugging-port={dbg}", f"--user-data-dir={tmp / 'profile'}", "about:blank"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(60):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json", timeout=2))
                ws_url = next(t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page")
                break
            except Exception:
                time.sleep(0.5)
        if not ws_url:
            print(json.dumps({"ok": False, "error": "browser did not start"}))
            return 2
        # scenario A on the first app, scenario B on the second (separate origins, separate state)
        res_a = asyncio.run(_run(port, ws_url, ok_job, None))   # app 1: success path
        res_b = asyncio.run(_run(fport, ws_url, None, fail_job))
        out = {**res_a, **res_b}
        checks = [out.get("A_prepare_shows_button") == "Build Application Package", out.get("A_progress_page"), out.get("A_second_click_rejected"),
                  out.get("A_redirected_to_ready"), out.get("B_error_shown"), out.get("B_retry_visible") == "inline-block"]
        out["ok"] = all(bool(c) for c in checks)
        print(json.dumps(out, indent=1, ensure_ascii=False))
        return 0 if out["ok"] else 1
    finally:
        patcher.stop()
        if server:
            server.shutdown()
        if proc:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


async def _run(port, ws_url, ok_job, fail_job):
    out = {}
    import websockets
    base = f"http://127.0.0.1:{port}"
    async with websockets.connect(ws_url, max_size=None) as ws:
        p = Page(ws)
        await p.call("Page.enable")
        if ok_job:
            await p.call("Page.navigate", url=f"{base}/jobs/{ok_job}/prepare")
            await p.wait_for("document.readyState==='complete' && !!document.getElementById('build-button')", 20)
            out["A_prepare_shows_button"] = await p.js("document.getElementById('build-button').textContent.trim()")
            await p.js("document.getElementById('build-button').click()")
            out["A_progress_page"] = await p.wait_for("location.pathname.endsWith('/building') && !!document.getElementById('build-stage')", 20)
            await asyncio.sleep(2.5)
            out["A_stage_text_while_running"] = await p.js("document.getElementById('build-stage').textContent.trim()+' | '+document.getElementById('build-counts').textContent")
            out["A_second_click_rejected"] = await p.js(f"fetch('{base}/jobs/{ok_job}/build',{{method:'POST',redirect:'follow'}}).then(r=>r.text()).then(t=>/already being built/.test(t))")
            out["A_redirected_to_ready"] = await p.wait_for("location.pathname.endsWith('/ready')", 120)
            out["A_ready_text"] = (await p.js("document.body.innerText.slice(0,160)") or "").replace("\n", " ")
        if fail_job:
            await p.call("Page.navigate", url=f"{base}/jobs/{fail_job}/prepare")
            await p.wait_for("document.readyState==='complete' && !!document.getElementById('build-button')", 20)
            await p.js("document.getElementById('build-button').click()")
            out["B_error_shown"] = await p.wait_for("!!document.getElementById('build-error') && document.getElementById('build-error').style.display==='block'", 120)
            out["B_error_text"] = await p.js("(document.getElementById('build-error')||{}).textContent")
            out["B_retry_visible"] = await p.js("(document.getElementById('build-retry')||{style:{}}).style.display")
    return out


if __name__ == "__main__":
    sys.exit(main())
