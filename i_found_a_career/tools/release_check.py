"""Release check: a clean install of the current code, then the whole workflow on the real server. Fictional data only.

    python tools/release_check.py            (downloads the packages into a temporary folder; touches nothing of yours)

Copies the code (never personal folders) to a new temporary folder, runs Install-I-Found-A-Career.ps1 there, starts the app with
its launcher on a free port and drives it over HTTP: onboarding, a scheduled shortlist with only a summary, the employer's full
posting and pay, scoring, documents, marking applied, then an update of the code and a restart. Exit code 0 means every step passed.
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
DUTIES = ("Responsibilities: build recurring SQL and Excel reports, reconcile data between systems, document causes of differences. "
          "Requirements: three years of reporting experience, strong SQL, clear written communication. ") * 4
PAY = "Pay Range: $64,300.00 - $85,700.00 Annually"


def check(condition, label: str) -> None:
    print(("PASS  " if condition else "FAIL  ") + label, flush=True)
    if not condition:
        raise SystemExit(1)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def employer_site() -> str:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Reporting Analyst",
                       "description": f"<p>{DUTIES}</p><p>{PAY}</p>"}
            body = f'<html><script type="application/ld+json">{json.dumps(posting)}</script><body>Reporting Analyst</body></html>'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}/jobs/900100"


def drive(root: Path) -> None:
    import requests
    from docx import Document

    python, port = sys.executable, free_port()
    base = f"http://127.0.0.1:{port}"
    web = requests.Session()
    web.headers["Origin"] = base

    def launch() -> dict:
        out = subprocess.run([python, "-m", "i_found_a_career.launcher", "ensure", "--root", str(root), "--port", str(port)],
                             cwd=root, capture_output=True, text=True, timeout=90).stdout
        return json.loads(out.strip().splitlines()[-1])

    def post(path: str, **kw):
        response = web.post(base + path, timeout=60, **kw)
        check(response.status_code == 200, f"{path} answered {response.status_code}")
        return response

    started = launch()
    check(started.get("status") == "started", "the installed app starts")
    try:
        check("onboarding" in web.get(base + "/", timeout=30).url, "a new installation opens onboarding")
        resume = root / "sample_resume.docx"
        document = Document()
        document.add_paragraph("Jordan Sample\nExperience\nReporting Analyst, Harbor Logistics, 2016 - 2020")
        document.save(resume)
        post("/onboarding/identity", data={"name": "Jordan Sample", "email": "jordan@example.invalid", "phone": "000-000-0000",
                                           "location": "Santa Ana, CA"})
        with open(resume, "rb") as handle:
            post("/onboarding/resume", files={"resume": ("resume.docx", handle)})
        post("/onboarding/preferences", data={"target_roles": "Reporting Analyst", "workplace": ["remote", "onsite"], "zip": "90210",
                                              "miles": "25", "confirm_area": "yes"})
        post("/onboarding/experience", data={"employer": "Harbor Logistics", "title": "Reporting Analyst", "dates": "2016 - 2020",
                                             "role_location": "Santa Ana, CA", "facts": "Built weekly SQL and Excel reports.",
                                             "skills": "SQL\nExcel"})
        post("/onboarding/review", data={"approved": "yes"})
        check((root / "00_profile" / "verified_experience.json").is_file(), "the approved profile is saved")
        profile = json.loads((root / "00_profile" / "verified_experience.json").read_text(encoding="utf-8"))
        role = profile["experience"][0]

        url = employer_site()
        incoming = root / "09_job_inbox" / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        (incoming / "2027-01-01_morning_shortlist.json").write_text(json.dumps({
            "schema_version": 1, "run_date": "2027-01-01", "generated_at": "2027-01-01T08:00:00-08:00",
            "producer": "chatgpt_morning_job_shortlist_google_drive",
            "jobs": [{"title": "Reporting Analyst", "company": "Example Services", "location": "Santa Ana, CA", "compensation": "Not listed",
                      "requisition": "EX-900100", "source_url": url, "description": "A short summary without pay."}]}), encoding="utf-8")
        done = subprocess.run([python, "-m", "i_found_a_career.inbox", "--root", str(root)], cwd=root, capture_output=True, text=True, timeout=120)
        check(done.returncode == 0, "the scheduled import runs")
        (record,) = (root / "03_job_queue" / "new").glob("*.json")
        job_id = record.stem
        page = web.get(f"{base}/jobs/{job_id}", timeout=30).text
        check("Reporting Analyst" in page and "$64,300-$85,700/year" in page, "the employer's pay is captured")
        check("Summary only." not in page and "reconcile data between systems" in page, "the employer's full posting is shown")

        score = {"score": 80, "recommendation": "APPLY", "strengths": ["SQL reporting"], "gaps": [], "risks": [], "rationale": "Direct match."}
        post(f"/jobs/{job_id}/score", data={"score_json": json.dumps(score)})
        check("80" in web.get(f"{base}/jobs/{job_id}", timeout=30).text, "the score is saved")

        post(f"/jobs/{job_id}/decision", data={"decision": "apply"})
        prompt = post(f"/jobs/{job_id}/prepare", data={"include_cover_letter": "on"}).text
        check("reconcile data between systems" in prompt and "64,300" in prompt, "the application request carries the posting and pay")
        result = {"match": score,
                  "resume": {"headline": "REPORTING ANALYST", "summary": "Analyst with reporting experience.", "competencies": ["SQL", "Excel"],
                             "roles": [{"experience_id": role["id"], "bullets": [{"text": "Built weekly SQL and Excel reports.",
                                                                                  "source_fact_ids": [role["facts"][0]["id"]]}]}]},
                  "interview_opening": "I build reliable reports.", "interview_points": ["Weekly reporting"],
                  "interview_questions": ["What is the reporting calendar?"], "follow_up_script": "Hello, I applied for the role.",
                  "cover_letter": "I am interested in the Reporting Analyst role."}
        post(f"/jobs/{job_id}/preparation-result", data={"result_json": json.dumps(result)})
        documents = [p.name for p in (root / "APPLIED").rglob("*.docx")]
        check(any("Resume" in n for n in documents) and any("Cover_Letter" in n for n in documents), "the résumé and cover letter are built")

        post(f"/jobs/{job_id}/mark-applied")
        check("applied" in web.get(base + "/section/applications", timeout=30).text, "the application is tracked as applied")

        with open(root / "i_found_a_career" / "__init__.py", "a", encoding="utf-8") as handle:
            handle.write("\n# an update\n")
        updated = launch()
        check(updated.get("status") == "started" and updated.get("pid") != started.get("pid"), "after an update the app restarts itself")
        started = updated
        check("applied" in web.get(base + "/section/applications", timeout=30).text, "records survive the update and restart")
    finally:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / "Stop-I-Found-A-Career.ps1")],
                       capture_output=True, timeout=60)


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[1] == "--drive":
        drive(Path(sys.argv[2]))
        return
    listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "."], cwd=SOURCE, capture_output=True, text=True,
                            check=True).stdout.split("\n")
    work = Path(tempfile.mkdtemp(prefix="ifac_release_"))
    root = work / "app"
    for name in filter(None, listed):
        if (SOURCE / name).is_file():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / name, root / name)
    try:
        installed = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / "Install-I-Found-A-Career.ps1")],
                                   capture_output=True, text=True, timeout=900)
        check(installed.returncode == 0, "a clean install succeeds" + ("" if installed.returncode == 0 else "\n" + installed.stdout[-2000:] + installed.stderr[-2000:]))
        code = subprocess.run([str(root / ".venv" / "Scripts" / "python.exe"), str(root / "tools" / "release_check.py"), "--drive", str(root)],
                              cwd=root, timeout=600).returncode
        if code:
            log = root / "runtime" / "career_server.log"
            print(log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.is_file() else "")
            raise SystemExit(code)
        print("RELEASE CHECK PASSED")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
