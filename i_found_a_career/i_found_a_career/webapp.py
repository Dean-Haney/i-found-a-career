from __future__ import annotations

import argparse
import os
import re
import subprocess
import shutil
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, abort, flash, g, redirect, render_template, request, send_from_directory, url_for

from .cli import initialize
from . import career_folder, enrich, geo, listing, package_queue, pay, scoring_queue, sections
from .inbox import NOT_THE_SCHEDULED_TASK
from .local_search import job_verdict
from .progress import ACTIVE_BADGES, job_progress, package_missing
from .onboarding import STEPS, build_experience, finish, lines, load_state, save_state, store_resume, suggest_profile
from .search_settings import settings_for, target_hourly
from .storage import QUEUE_STATES, application_folder_name, make_job_id, now_iso, pacific_date, queue_file, read_json, write_json_atomic


def _drive_inbox(root: Path) -> str:
    """The optional Drive mailbox: environment variable, then config/agent_config.json "google_drive_inbox", else none."""
    configured = os.environ.get("IFAC_GOOGLE_DRIVE_INBOX", "")
    config_path = root / "config" / "agent_config.json"
    if not configured and config_path.exists():
        try:
            configured = str(read_json(config_path).get("google_drive_inbox") or "")
        except Exception:
            configured = ""
    return configured


def _sync_google_drive_shortlist(root: Path) -> bool:
    code_root = Path(os.environ.get("IFAC_CODE_ROOT", str(root)))
    script = code_root / "Sync-Google-Drive-Shortlist.ps1"
    if os.name != "nt" or not script.exists():
        return False
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    completed = subprocess.run(
        [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
         "-ProjectRoot", str(root)],
        cwd=root, capture_output=True, text=True, timeout=60, check=False,
    )
    if completed.stdout:
        print(completed.stdout.rstrip(), flush=True)
    if completed.stderr:
        print(completed.stderr.rstrip(), flush=True)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "unknown error").strip()
        raise RuntimeError(f"Google Drive shortlist sync failed: {detail}")
    return bool(_drive_inbox(root))      # without a mailbox nothing was synced, so the page must not say Drive is connected


def _reconcile_today_drive_handoff(root: Path) -> dict:
    """Reconcile only today's Drive handoff against authoritative local queue state.

    Historical Drive handoffs are never used to resurrect missing local jobs.
    """
    from .inbox import canonical_url

    configured = _drive_inbox(root)
    today = pacific_date()
    status = {"handoff_date": today, "handoff_found": False, "handoff_jobs": 0,
              "represented": 0, "missing": 0, "requeued": False}
    if not configured:
        return status
    drive_inbox = Path(configured)
    sources = [drive_inbox / f"{today}_{run}_shortlist.json" for run in ("morning", "evening")]
    sources = [source for source in sources if source.exists()]
    if not sources:
        return status

    local_urls = {}      # canonical url -> how the app already holds it (for the new-versus-repeat report)
    for state in QUEUE_STATES:
        for path in (root / "03_job_queue" / state).glob("*.json"):
            try:
                record = read_json(path)
                value = record.get("source_url", "")
                if value:
                    held = state
                    if state == "apply":
                        from .progress import job_progress
                        held = "applied" if job_progress(root, record, state)["badge"] == "Applied" else "active"
                    elif state in ("new", "reconsider"):
                        held = "active"
                    local_urls[canonical_url(value)] = held
            except Exception:
                continue
    status["already_known"] = {}

    for source in sources:
        envelope = read_json(source)
        jobs = envelope.get("jobs", []) if isinstance(envelope, dict) else []
        status["handoff_found"] = True
        status["handoff_jobs"] += len(jobs)
        source_urls = []
        for job in jobs:
            value = job.get("source_url", "") if isinstance(job, dict) else ""
            if value:
                source_urls.append(canonical_url(value))
        missing_urls = [value for value in source_urls if value not in local_urls]
        status["represented"] += len(source_urls) - len(missing_urls)
        for value in source_urls:
            if value in local_urls:
                held = local_urls[value]
                status["already_known"][held] = status["already_known"].get(held, 0) + 1
        status["missing"] += len(missing_urls)

        if missing_urls:
            incoming = root / "09_job_inbox" / "incoming"
            incoming.mkdir(parents=True, exist_ok=True)
            destination = incoming / source.name
            if destination.exists():
                destination = incoming / f"{source.stem}__reconcile.json"
            shutil.copy2(source, destination)
            status["requeued"] = True
    return status


def _bring_explorer_to_front(folder: Path, timeout: float = 3.0) -> bool:
    """Bring the Explorer window showing ``folder`` to the foreground (Windows only).

    The Flask process runs in a background console, so Windows' foreground lock
    leaves windows it opens behind the browser. Attaching to the current
    foreground thread's input grants the right to activate the new window.
    Returns False when the window cannot be found or activated; the folder is
    still open in that case.
    """
    if os.name != "nt":
        return False
    import ctypes
    import time
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    wanted = {folder.name.lower(), str(folder).lower()}
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    # Explicit signatures keep 64-bit window handles intact.
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    for name in ("IsWindowVisible", "GetWindowTextLengthW", "IsIconic", "BringWindowToTop", "SetForegroundWindow"):
        getattr(user32, name).argtypes = [wintypes.HWND]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]

    def find_window() -> int:
        found: list[int] = []

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            class_name = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, class_name, 256)
            if class_name.value != "CabinetWClass":
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title, length + 1)
            if any(title.value.lower().startswith(name) for name in wanted):
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(enum_proc(callback), 0)
        return found[0] if found else 0

    deadline = time.monotonic() + timeout
    hwnd = find_window()
    while not hwnd and time.monotonic() < deadline:
        time.sleep(0.1)
        hwnd = find_window()
    if not hwnd:
        return False
    foreground = user32.GetForegroundWindow()
    foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
    current_thread = kernel32.GetCurrentThreadId()
    attached = bool(foreground_thread and foreground_thread != current_thread
                    and user32.AttachThreadInput(current_thread, foreground_thread, True))
    try:
        user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)  # SW_RESTORE / SW_SHOW
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(current_thread, foreground_thread, False)
    return user32.GetForegroundWindow() == hwnd


def create_app(root: Path) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.secret_key = os.environ.get("CAREER_APP_SECRET", "local-career-app")
    initialize(root)
    from .auto_builder import reconcile_runs
    reconcile_runs(root)    # a crash or restart must never leave a job stuck in Building
    listing.reconcile(root)     # one opening, one record

    def profile_ready() -> bool:
        profile_path = root / "00_profile" / "verified_experience.json"
        config_path = root / "config" / "agent_config.json"
        if not profile_path.exists() or not config_path.exists():
            return False
        try:
            profile = read_json(profile_path)
            # Profile/onboarding readiness is identity + verified experience only.
            # A baseline resume is an application asset and must never reset onboarding.
            read_json(config_path)
            return bool(profile.get("identity", {}).get("name") and profile.get("experience"))
        except (KeyError, ValueError, OSError):
            return False

    @app.before_request
    def local_origin_check():
        """Stage 1 security: loopback Host only; state-changing requests must be same-origin."""
        port = request.environ.get("SERVER_PORT", "")
        hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
        if port == "80":  # browsers (and the Flask test client) omit the default port
            hosts += ["127.0.0.1", "localhost"]
        if request.host not in hosts:
            return "Forbidden: unexpected Host header.", 403
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            allowed_origins = tuple(f"http://{h}" for h in hosts)
            origin = request.headers.get("Origin")
            referer = request.headers.get("Referer")
            fetch_site = request.headers.get("Sec-Fetch-Site")
            if origin is not None:
                if origin not in allowed_origins:
                    return "Forbidden: cross-site request.", 403
            elif referer is not None:
                if not any(referer == o or referer.startswith(o + "/") for o in allowed_origins):
                    return "Forbidden: cross-site request.", 403
            elif fetch_site is not None:
                if fetch_site.lower() not in ("same-origin", "none"):
                    return "Forbidden: cross-site request.", 403
        return None

    from .launcher import code_version
    running_code = code_version()          # the code this process loaded, not whatever is on disk later

    @app.get("/_identity")
    def identity():
        import hashlib
        root_id = hashlib.sha256(str(root.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        return {"app": "i_found_a_career", "protocol": 1, "root_id": root_id, "pid": os.getpid(), "code": running_code}

    @app.post("/_shutdown")
    def shutdown():
        """The launcher asks an outdated server to close so the installed version can start. Refused while work is running."""
        from .auto_builder import any_live_run
        from .local_search import read_status
        if any_live_run(root) or read_status(root).get("active"):
            return {"ok": False, "detail": "Busy: a search or a package build is running."}, 409
        if app.config.get("LOCAL_SEARCH"):          # only the real server process ever exits
            threading.Timer(0.5, os._exit, args=(0,)).start()
        return {"ok": True}

    @app.before_request
    def first_run_gate():
        if app.config.get("BYPASS_ONBOARDING"):
            return None
        allowed = {"onboarding", "onboarding_step", "static", "identity", "shutdown"}
        if request.endpoint not in allowed and not profile_ready():
            return redirect(url_for("onboarding"))

    @app.get("/onboarding")
    def onboarding():
        if profile_ready():
            return redirect(url_for("dashboard"))
        state = load_state(root)
        step = state.get("step", "identity")
        if step not in STEPS:
            step = "identity"
        return redirect(url_for("onboarding_step", step=step))

    @app.route("/onboarding/<step>", methods=["GET", "POST"])
    def onboarding_step(step: str):
        if step not in STEPS:
            abort(404)
        if profile_ready():
            return redirect(url_for("dashboard"))
        state = load_state(root)
        if request.method == "POST":
            try:
                if step == "identity":
                    name = request.form.get("name", "").strip()
                    if not name:
                        raise ValueError("Your name is required.")
                    state["identity"] = {
                        "name": name,
                        "email": request.form.get("email", "").strip(),
                        "phone": request.form.get("phone", "").strip(),
                        "location": request.form.get("location", "").strip(),
                    }
                    next_step = "resume"
                elif step == "resume":
                    uploaded = request.files.get("resume")
                    if uploaded and uploaded.filename:
                        baseline, extracted = store_resume(root, uploaded)
                        state["baseline_resume"] = baseline
                        state["resume_text_path"] = extracted
                        state["resume_filename"] = uploaded.filename
                    if not state.get("baseline_resume"):
                        raise ValueError("Choose a DOCX or PDF resume before continuing.")
                    next_step = "preferences"
                elif step == "preferences":
                    target_roles = lines(request.form.get("target_roles", ""))
                    if not target_roles:
                        raise ValueError("Add at least one kind of job you want.")
                    workplace = request.form.getlist("workplace")
                    area, problem = geo.check_area({**request.form.to_dict(), "include_remote": "remote" in workplace})
                    if problem:
                        raise ValueError(problem)
                    if not workplace:
                        raise ValueError("Choose at least one of Remote, Hybrid or Onsite.")
                    if request.form.get("confirm_area") != "yes":
                        raise ValueError("Tick the box to confirm this is where you want to search.")
                    state["preferences"] = {
                        "target_roles": target_roles,
                        "workplace": workplace,
                        "search_area": area,
                        "minimum_pay": request.form.get("minimum_pay", "").strip(),
                        "schedule": request.form.get("schedule", "").strip(),
                        "notes": request.form.get("notes", "").strip(),
                        "exclude_titles": lines(request.form.get("exclude_titles", "")),
                    }
                    next_step = "experience"
                elif step == "experience":
                    state["experience"] = build_experience(request.form)
                    state["skills"] = lines(request.form.get("skills", ""))
                    degrees = request.form.getlist("degree")
                    schools = request.form.getlist("school")
                    state["education"] = [
                        {"degree": degree.strip(), "school": schools[index].strip() if index < len(schools) else ""}
                        for index, degree in enumerate(degrees) if degree.strip()
                    ]
                    state["service"] = lines(request.form.get("service", ""))
                    next_step = "review"
                else:
                    if request.form.get("approved") != "yes":
                        raise ValueError("Confirm that the profile is factual before finishing.")
                    finish(root, state)
                    flash("Your factual career profile is approved and ready.", "success")
                    return redirect(url_for("dashboard"))
                state["step"] = next_step
                save_state(root, state)
                return redirect(url_for("onboarding_step", step=next_step))
            except Exception as exc:
                flash(str(exc), "error")

        resume_text = ""
        if state.get("resume_text_path"):
            path = root / state["resume_text_path"]
            if path.exists():
                resume_text = path.read_text(encoding="utf-8")
        suggested_zip = ""
        if step == "preferences":       # a suggestion to confirm, never a saved search area
            found_zip = re.search(r"\b[A-Z]{2}\.?\s+(\d{5})\b", resume_text[:1500])
            suggested_zip = found_zip.group(1) if found_zip else ""
        suggested = False
        if step == "experience" and request.method == "GET" and "experience" not in state:
            # Shown in the form only. Nothing is stored until the user submits it.
            found = suggest_profile(resume_text)
            suggested = any(found.values())
            state = {**state, **{k: v for k, v in found.items() if v}}
        return render_template(
            f"onboarding_{step}.html", state=state, step=step, suggested=suggested, suggested_zip=suggested_zip,
            step_number=STEPS.index(step) + 1, step_count=len(STEPS), resume_text=resume_text,
        )

    def jobs_by_state() -> dict[str, list[dict]]:
        grouped = {state: [] for state in QUEUE_STATES}
        for state in QUEUE_STATES:
            for path in sorted((root / "03_job_queue" / state).glob("*.json")):
                job = read_json(path)
                # Event dates are persisted facts, never filesystem modification times.
                job["found_event_at"] = job.get("first_seen") or job.get("created_at", "")
                job["workspace_event_at"] = ""
                progress = job_progress(root, job, state)
                job["badge"] = progress["badge"]
                job["package_missing"] = progress["package_missing"]
                if state == "apply":
                    app_status = progress["status"]
                    job["workspace_state"] = progress["workspace_state"]
                    if progress["workspace_state"] == "applied":
                        job["workspace_event_at"] = app_status.get("submitted_at", "")
                    elif progress["workspace_state"] == "ready":
                        job["workspace_event_at"] = app_status.get("prepared_at", "")
                elif state == "saved":
                    job["workspace_event_at"] = job.get("decision_at", "")
                elif state == "passed":
                    job["workspace_event_at"] = job.get("passed_at") or job.get("decision_at", "")
                elif state == "reconsider":
                    job["workspace_event_at"] = job.get("reconsidered_at", "")
                from .deadline import evaluate as evaluate_availability
                job["availability_view"] = evaluate_availability(job.get("availability"))     # re-evaluated at display time, never stored
                job["found_event_date"] = pacific_date(job.get("found_event_at"))
                job["workspace_event_date"] = pacific_date(job.get("workspace_event_at"))
                grouped[state].append(job)
            # Jobs in Motion is discovery chronology: newest FOUND first.
            grouped[state].sort(
                key=lambda job: (job.get("found_event_at", ""), job.get("job_id", "")),
                reverse=True,
            )
        return grouped

    def shortlisted(grouped: dict[str, list[dict]]) -> tuple[list[dict], list[dict]]:
        """(confirmed, needs review) out of New, Viewed, Building, Built and a returning Reconsider, newest FOUND first (found date,
        then job_id). Only confirmed geography is in the shortlist; unclear jobs are listed for review; work already started always stays."""
        jobs = [job for state in ("reconsider", "new", "apply") for job in grouped[state] if job["badge"] in ACTIVE_BADGES]
        jobs = sorted(jobs, key=lambda job: (job.get("found_event_at", ""), job.get("job_id", "")), reverse=True)
        confirmed, review = [], []
        for job in jobs:
            if under_floor(job):
                continue
            verdict, reason = area_verdict(job)
            if verdict == "ok" or job["badge"] not in ("New", "Viewed", "Reconsider"):
                confirmed.append(job)
            elif verdict == "uncertain":
                job["area_check"] = reason
                review.append(job)
        return confirmed, review

    def is_unscored_find(job: dict) -> bool:
        """Found by the app's own search (or a direct pull) and not yet scored: listed apart from the scored shortlist."""
        return (job["badge"] in ("New", "Viewed", "Reconsider") and job.get("discovered_by") in NOT_THE_SCHEDULED_TASK
                and not job.get("pre_application_match"))

    def active_jobs(grouped: dict[str, list[dict]]) -> list[dict]:
        """The confirmed shortlist. Dashboard, shortlist and review navigation all use this, so a job never moves because its
        progress changed."""
        return [job for job in shortlisted(grouped)[0] if not is_unscored_find(job)]

    def area_settings():
        """The confirmed search area's settings, or None when none is confirmed (then the lists are not filtered)."""
        if not hasattr(g, "_area_settings"):
            g._area_settings = settings_for(root) if geo.saved(root) else None
        return g._area_settings

    def area_verdict(job: dict) -> tuple[str, str]:
        settings = area_settings()
        if settings is None:
            return "ok", ""
        seen = g.setdefault("verdicts", {})          # a page asks twice (list and counts); a record does not change within one request
        if job["job_id"] not in seen:
            seen[job["job_id"]] = job_verdict(job, settings)
        return seen[job["job_id"]]

    def pay_floor() -> float | None:
        """The yearly minimum, only when the person switched "strict minimum" on."""
        if not hasattr(g, "_pay_floor"):
            path = root / "00_profile" / "work_preferences.json"
            preferences = read_json(path) if path.is_file() else {}
            hourly = target_hourly({"minimum_pay": preferences.get("minimum_pay")}) if preferences.get("strict_minimum_pay") else None
            g._pay_floor = hourly * 2080 if hourly else None
        return g._pay_floor

    def under_floor(job: dict) -> bool:
        return (pay_floor() is not None and job["badge"] in ("New", "Viewed", "Reconsider")     # started and saved work always shows
                and pay.below_minimum(job.get("compensation"), pay_floor()))

    @app.context_processor
    def repair_status():
        def repair_summary():
            try:
                return {"pay": enrich.summary(root), "waiting": len(scoring_queue.waiting_ids(root))}
            except Exception:
                return None
        return {"repair_summary": repair_summary}

    def preference_form() -> dict:
        """The Settings page's values: the confirmed area, the workplace choices, and the résumé's ZIP only as a suggestion."""
        path = root / "00_profile" / "work_preferences.json"
        preferences = read_json(path) if path.is_file() else {}
        area = geo.saved(root)
        workplace = [str(w).lower() for w in preferences.get("preferred_workplace") or preferences.get("workplace") or []]
        if area and "include_remote" in area and "search_area" not in preferences:
            workplace = [w for w in workplace if w != "remote"] + (["remote"] if area["include_remote"] else [])
        return {"area": area, "workplace": workplace}

    @app.route("/settings", methods=["GET", "POST"])
    def settings_page():
        form = preference_form()
        status = 200
        if request.method == "POST":
            workplace = request.form.getlist("workplace")
            area, problem = geo.check_area({**request.form.to_dict(), "include_remote": "remote" in workplace})
            if not problem and not workplace:
                problem = "Choose at least one of Remote, Hybrid or Onsite."
            if not problem and request.form.get("confirm_area") != "yes":
                problem = "Tick the box to confirm this is where you want to search."
            if not problem:
                geo.save(root, area, workplace)
                from .feedback import write as write_feedback
                write_feedback(root)
                flash("Saved. It applies to your lists now and to your next search.", "success")
                return redirect(url_for("settings_page"))
            flash(problem, "error")
            status = 400
            typed = request.form.to_dict()
            typed["include_areas"] = [line for line in typed.get("include_areas", "").splitlines() if line.strip()]
            typed["other_countries"] = [c for c in typed.get("other_countries", "").split(",") if c.strip()]
            form = {"area": typed, "workplace": workplace}
        hidden, notes = 0, ()
        if geo.saved(root):
            grouped = jobs_by_state()
            hidden = sum(1 for s in ("new", "reconsider") for job in grouped[s] if area_verdict(job)[0] == "out")
            notes = area_settings().coverage_notes
        path = root / "00_profile" / "work_preferences.json"
        preferences = read_json(path) if path.is_file() else {}
        below = 0
        if pay_floor() is not None:
            grouped = jobs_by_state()
            below = sum(1 for s in ("new", "reconsider") for job in grouped[s] if under_floor(job))
        return render_template("settings.html", hidden=hidden, notes=notes, below=below, minimum_pay=preferences.get("minimum_pay", ""),
                               strict=bool(preferences.get("strict_minimum_pay")), **form), status

    @app.post("/settings/pay")
    def pay_settings():
        minimum = request.form.get("minimum_pay", "").strip()
        strict = request.form.get("strict_minimum_pay") == "yes"
        if strict and not target_hourly({"minimum_pay": minimum}):
            flash("Enter a minimum, such as $70,000 a year or $34/hour, to use a strict minimum.", "error")
            return redirect(url_for("settings_page"))
        path = root / "00_profile" / "work_preferences.json"
        preferences = read_json(path) if path.is_file() else {}
        write_json_atomic(root / "00_profile" / "versions" / f"work_preferences.before_pay_{re.sub(r'[^0-9]', '', now_iso())[:20]}.json", preferences)
        preferences.update(minimum_pay=minimum, strict_minimum_pay=strict)
        write_json_atomic(path, preferences)
        flash("Saved.", "success")
        return redirect(url_for("settings_page"))

    def canonical_counts(grouped: dict[str, list[dict]]) -> dict[str, int]:
        """The ONE definition of the dashboard counts. The dashboard, /api/summary and the Universe's Career Services page all use it."""
        active = active_jobs(grouped)
        counts = {name: sum(1 for job in active if job["badge"] == name) for name in ("New", "Viewed", "Building", "Built", "Reconsider")}
        counts["Active"] = len(active)
        counts["Saved"] = len(grouped["saved"])
        applied = [job for job in grouped["apply"] if job["badge"] == "Applied"]
        counts["Applied"] = len(applied)
        # Pacific calendar day of the recorded Mark Applied time (never a build or file time). The APPLIED folder identifies one
        # application, so two queue records sharing it count once. No recorded time: in the total, not in today.
        today = pacific_date()
        counts["AppliedToday"] = len({application_folder_name(job) for job in applied
                                      if pacific_date(job.get("workspace_event_at") or job.get("applied_at") or "") == today})
        return counts

    def next_active_job() -> dict | None:
        jobs = active_jobs(jobs_by_state())
        return jobs[0] if jobs else None

    def following_active_ids(job_id: str) -> list[str] | None:
        """Ids of the jobs after job_id in the shared active order (the one list the dashboard, shortlist and review all use).
        Call BEFORE the job's record changes. None means the job is not in the active list (for example a Saved job)."""
        ids = [job["job_id"] for job in active_jobs(jobs_by_state())]
        return ids[ids.index(job_id) + 1:] if job_id in ids else None

    def continue_after(following: list[str] | None):
        """Open the first job from `following` that is STILL eligible (rechecked now, after the current record moved).
        No wrap-around: past the end of the list, return to the dashboard with a message. `following` None -> the old behaviour
        (newest eligible job), because there is no position to continue from.
        Limitation: the order is global because no filtered list view exists today; a future filtered view must pass its own
        ordering in here instead of using the shared one."""
        if following is None:
            return redirect(url_for("review_next"))
        eligible = {job["job_id"] for job in active_jobs(jobs_by_state())}
        for job_id in following:
            if job_id in eligible:
                return redirect(url_for("review_job", job_id=job_id))
        flash("End of the list: there are no more active jobs after this one.", "success")
        return redirect(url_for("dashboard"))

    def search_panel_context():
        """The one source of the Sync button's page data (status, last import, scheduled-search report, local search); the landing page and the Overview both use it."""
        status_path = root / "07_agent_logs" / "latest_inbox_import.json"
        collection = read_json(status_path) if status_path.exists() else None
        from .inbox import search_profile_warning
        from .feedback import STATUS_PATH as FEEDBACK_STATUS, consumption_status
        from .inbox import SEARCH_REPORT
        search_report = read_json(root / SEARCH_REPORT) if (root / SEARCH_REPORT).exists() else None
        feedback_status = read_json(root / FEEDBACK_STATUS) if (root / FEEDBACK_STATUS).exists() else None
        discovery = {"report": search_report, "feedback_file": feedback_status,
                     "consumption": (search_report or {}).get("feedback") or consumption_status(root, None)}
        from .local_search import ledger as local_search_ledger
        return dict(collection=collection, discovery=discovery, local_search=local_search_ledger(root),
                    local_search_enabled=bool(app.config.get("LOCAL_SEARCH")), profile_warning=search_profile_warning(root))

    @app.context_processor
    def search_ui():
        def search_panel():
            """One read of the search data per request, for the nav control and the running panel; a failure hides the control, never the page."""
            if not hasattr(g, "_search_panel"):
                try:
                    g._search_panel = search_panel_context()
                except Exception:
                    g._search_panel = None
            return g._search_panel
        return {"search_panel": search_panel}

    @app.get("/")
    def dashboard():
        """The landing page (browser and Thinking Cap both open "/"): Today's Job Shortlist with the shared search panel."""
        return section("shortlist")

    @app.get("/overview")
    def overview():
        grouped = jobs_by_state()
        applied_root = root / "APPLIED"
        applied_root.mkdir(parents=True, exist_ok=True)
        prepared = [p for p in applied_root.iterdir() if p.is_dir() and not p.name.startswith(".")]
        active = active_jobs(grouped)
        counts = canonical_counts(grouped)
        packages_complete = sum(1 for p in prepared if not package_missing(p))
        profile_path = root / "00_profile" / "verified_experience.json"
        profile = read_json(profile_path) if profile_path.exists() else {"identity": {"name": "Friend"}}
        first_name = profile.get("identity", {}).get("name", "Friend").split()[0]
        return render_template("dashboard.html", grouped=grouped, prepared=prepared, active=active, counts=counts, packages_complete=packages_complete,
                               first_name=first_name, archived=grouped["archived"])

    @app.get("/api/local-search/status")
    def api_local_search():
        """Live state of the button's local search plus the per-source ledger (read-only)."""
        from flask import jsonify
        from .local_search import ledger as local_search_ledger
        return jsonify(local_search_ledger(root))

    @app.get("/api/summary")
    def api_summary():
        """Read-only canonical counts for other windows (the Universe). `root` lets the reader confirm it is looking at the same dataset."""
        from flask import jsonify
        counts = canonical_counts(jobs_by_state())
        status_path = root / "07_agent_logs" / "latest_inbox_import.json"
        last = read_json(status_path) if status_path.exists() else {}
        return jsonify({"root": str(root.resolve()), "generated_at": now_iso(), "counts": counts,
                        "last_refresh": last.get("finished_at", ""), "last_refresh_message": last.get("message", "")})

    @app.after_request
    def keep_feedback_current(response):
        """Every successful user action (a decision, Prepare, Mark Applied, a refresh) refreshes the already-seen list for the morning search.
        It rewrites the shared file only when the content changed, and can never fail the request."""
        try:
            if request.method == "POST" and response.status_code < 400:
                from .feedback import write as write_feedback
                write_feedback(root)
        except Exception:
            pass
        return response

    from .local_search import local_stamp
    app.add_template_filter(local_stamp, "localstamp")

    @app.context_processor
    def section_nav():
        return {"sections": sections.SECTIONS}

    @app.get("/section/<name>")
    def section(name: str):
        titles = dict(sections.SECTIONS)
        if name not in titles:
            abort(404)
        context = {"name": name, "title": titles[name]}
        if name in ("shortlist", "saved"):
            grouped = jobs_by_state()
            jobs, review = shortlisted(grouped) if name == "shortlist" else (grouped["saved"], [])
            context["unscored_jobs"] = [job for job in jobs if name == "shortlist" and is_unscored_find(job)]
            listings = listing.Listings(root)
            for job in jobs:
                job["listing"] = listings.of(job)
            rest = [job for job in jobs if job not in context["unscored_jobs"]]
            context["unscored_jobs"] = listing.collapse(context["unscored_jobs"])
            context["groups"] = sections.by_date(listing.collapse(rest))
            context["review_jobs"] = review
            career_folder.write(root)
            context["waiting_ids"] = scoring_queue.waiting_ids(root)
            context["area_confirmed"] = bool(geo.saved(root))
            context["is_government"] = sections.is_government
            if name == "shortlist":
                context["counts"] = canonical_counts(grouped)
            context["added_label"] = sections.added_label
        else:
            items = sections.packages(root)
            if name == "follow-ups":
                items = sorted((i for i in items if i["submitted"]), key=lambda i: i["submitted_date"])
            elif name == "interviews":
                items = [i for i in items if i["has_brief"]]
                items.sort(key=lambda i: not i["submitted"])
            context["items"] = items
            baseline = root / "01_baseline_resume"
            context["baselines"] = sorted(f.name for f in baseline.glob("*.docx") if not f.name.startswith("~$")) if baseline.is_dir() else []
        return render_template("section.html", **context)

    @app.get("/documents/baseline/<filename>")
    def baseline_file(filename: str):
        return send_from_directory(root / "01_baseline_resume", filename, as_attachment=True)

    @app.get("/documents/package/<folder>/<filename>")
    def package_file(folder: str, filename: str):
        if folder not in {i["folder"] for i in sections.packages(root)}:
            abort(404)
        return send_from_directory(root / "APPLIED" / folder, filename, as_attachment=True)

    @app.post("/refresh-jobs")
    def refresh_jobs():
        if app.config.get("LOCAL_SEARCH"):
            try:        # the local source search runs in the background (one at a time) while the Drive sync, import and deadline check proceed
                from .local_search import start_in_background
                started = start_in_background(root)
                flash(started["message"], "success" if started["started"] else "info")      # a refused second click is a neutral notice, not an error
            except Exception as exc:
                flash(f"The local search could not start: {type(exc).__name__}. The rest of the refresh continues.", "error")
        try:
            drive_sync_attempted = _sync_google_drive_shortlist(root)
            reconciliation = _reconcile_today_drive_handoff(root) if drive_sync_attempted else None
            from .inbox import process_inbox
            result = process_inbox(root)
            if result.get("status") == "busy":
                flash(result["message"], "error")
                return redirect(url_for("dashboard"))
            if reconciliation:
                result["drive_reconciliation"] = reconciliation
            if result.get("files_processed", 0) == 0 and result.get("files_rejected", 0) == 0:
                result["status"] = "waiting"
                if drive_sync_attempted and reconciliation and not reconciliation["handoff_found"]:
                    result["message"] = f"Google Drive is connected. No {reconciliation['handoff_date']} morning or evening shortlist handoff exists yet."
                elif drive_sync_attempted and reconciliation and reconciliation["handoff_jobs"] == 0:
                    result["message"] = f"{reconciliation['handoff_date']} handoff found - 0 jobs in source file - nothing available to import."
                elif drive_sync_attempted and reconciliation:
                    known = reconciliation.get("already_known", {})
                    repeats = sum(known.values())
                    detail = ", ".join(f"{count} {name}" for name, count in sorted(known.items()))
                    result["message"] = (
                        f"{reconciliation['handoff_date']} handoff verified: {reconciliation['handoff_jobs']} job(s) in the file, "
                        f"all represented in I FOUND A CAREER. Not new: {repeats} already known"
                        + (f" ({detail})" if detail else "") + "."
                    )
                elif drive_sync_attempted:
                    result["message"] = "Google Drive is connected. No new shortlist file is waiting yet."
                else:
                    result["message"] = "No incoming shortlist file is available. The Google Drive bridge is not installed here."
                write_json_atomic(root / "07_agent_logs" / "latest_inbox_import.json", result)
                flash(result["message"], "success")
            elif result.get("status") == "success":
                if result.get("message"):
                    flash(result["message"], "success")
                else:
                    flash(
                        f"Refresh complete: {result['added']} new, {result['updated']} seen again, "
                        f"{result['reconsidered']} reconsider, {result['files_rejected']} rejected.",
                        "success",
                    )
            else:
                result.setdefault("message", f"{result.get('files_rejected', 0)} incoming file(s) were rejected.")
                write_json_atomic(root / "07_agent_logs" / "latest_inbox_import.json", result)
                flash(f"Refresh needs attention: {result['message']}", "error")
        except Exception as exc:
            result = {
                "status": "error", "message": str(exc), "finished_at": now_iso(),
                "files_processed": 0, "files_rejected": 0, "added": 0, "updated": 0,
                "reconsidered": 0, "ignored_never": 0,
            }
            write_json_atomic(root / "07_agent_logs" / "latest_inbox_import.json", result)
            flash(f"Refresh failed: {exc}", "error")
        try:        # deadline evidence: stored text first (cheap), then a few employer pages (rate limited, cached 24 h). Never changes a job's status.
            from .deadline import recheck_jobs, scan_stored_jobs
            scanned = scan_stored_jobs(root)
            rechecked = recheck_jobs(root)
            flash(f"Deadline check: {scanned.get('scanned', 0)} stored postings read, {rechecked.get('checked', 0)} employer pages fetched "
                  f"({rechecked.get('updated', 0)} updated, {rechecked.get('errors', 0)} could not be read).", "success")
        except Exception as exc:
            flash(f"Deadline check did not finish: {type(exc).__name__}. Nothing was changed by it.", "error")
        try:
            from .feedback import STATUS_PATH as feedback_status_path
            feedback = read_json(root / feedback_status_path) if (root / feedback_status_path).exists() else {}
            if feedback.get("error"):
                flash(f"Already-seen list NOT written: {feedback['error']}", "error")
        except Exception:
            pass
        return redirect(url_for("dashboard"))

    @app.route("/jobs/new", methods=["GET", "POST"])
    def new_job():
        if request.method == "GET":
            return render_template("new_job.html")
        try:
            # Backward compatible: existing callers/tests that post title/company/description without a mode are manual intake.
            # The browser UI explicitly posts mode=url for the new URL-first workflow.
            mode = request.form.get("mode", "").strip()
            if not mode:
                mode = "manual" if (request.form.get("title") or request.form.get("company") or request.form.get("description")) else "url"
            if mode == "manual":
                title = request.form.get("title", "").strip()
                company = request.form.get("company", "").strip()
                url = request.form.get("source_url", "").strip()
                pasted = request.form.get("description", "").strip()
                for label, value in (("Job title", title), ("Company", company)):
                    if not value:
                        raise ValueError(f"{label} is required.")
                    if value.lower().startswith(("http://", "https://")):
                        raise ValueError(f"{label} cannot be a URL. Paste the posting link into Job posting URL.")
                if url and not url.lower().startswith(("http://", "https://")):
                    raise ValueError("Job posting URL must begin with http:// or https://.")
                if not pasted and not url:
                    raise ValueError("Paste the job description or provide the job posting URL.")
                if pasted:
                    description, capture_source, capture_method = pasted, "pasted_description", "manual"
                else:
                    from .fetcher import read_description
                    provenance = {}
                    description, capture_source = read_description(None, url, provenance), "source_url_fetch"
                    capture_method = provenance.get("capture_method", "")
                requisition = request.form.get("requisition", "").strip()
                location = request.form.get("location", "").strip()
                compensation = request.form.get("compensation", "").strip()
                if not compensation:
                    compensation = pay.read_pay(description)["compensation"]
            else:
                from bs4 import BeautifulSoup
                from .inbox import canonical_url
                url = request.form.get("source_url", "").strip()
                if not url.lower().startswith(("http://", "https://")):
                    raise ValueError("Paste the complete job posting link beginning with http:// or https://.")
                url = canonical_url(url)
                for state in QUEUE_STATES:
                    for existing_path in (root / "03_job_queue" / state).glob("*.json"):
                        existing = read_json(existing_path)
                        if canonical_url(existing.get("source_url", "")) == url:
                            flash("That job is already being tracked.", "success")
                            return redirect(url_for("review_job", job_id=existing["job_id"]))
                from .fetcher import fetch_posting, job_posting_jsonld, posting_description
                # Stage 1 HTTP, Stage 2 headless render for JavaScript pages; blocked sites raise PostingFetchBlocked.
                page = fetch_posting(url, {"User-Agent":"Mozilla/5.0 (compatible; IFoundACareer/1.0; personal-use)"})
                soup = BeautifulSoup(page.html, "html.parser")
                title = company = location = compensation = requisition = ""
                base_salary = None
                valid_through = ""
                posting = job_posting_jsonld(page.html)
                if posting:
                    title=BeautifulSoup(str(posting.get("title","")),"html.parser").get_text(" ",strip=True)
                    org=posting.get("hiringOrganization") or {}
                    company=BeautifulSoup(str(org.get("name","")),"html.parser").get_text(" ",strip=True) if isinstance(org,dict) else ""
                    loc=posting.get("jobLocation")
                    if isinstance(loc,list): loc=loc[0] if loc else {}
                    if isinstance(loc,dict):
                        addr=loc.get("address") or {}
                        if isinstance(addr,dict): location=", ".join(str(addr.get(k,"")).strip() for k in ("addressLocality","addressRegion") if str(addr.get(k,"")).strip())
                    ident=posting.get("identifier")
                    requisition=str(ident.get("value","")).strip() if isinstance(ident,dict) else ""
                    base_salary=posting.get("baseSalary")
                    valid_through=str(posting.get("validThrough") or "")
                # Structured JobPosting text when complete, otherwise the fetched or rendered page text.
                description, capture_method = posting_description(page)
                if not title:
                    og=soup.find("meta",property="og:title")
                    page_title=(og.get("content","") if og else "") or (soup.title.get_text(" ",strip=True) if soup.title else "")
                    title=page_title.strip()
                    if " at " in title:
                        title, company = [x.strip() for x in title.split(" at ",1)]
                    elif " - " in title:
                        title=title.split(" - ",1)[0].strip()
                if not title or title.lower().startswith(("http://","https://")) or not company:
                    missing = "job title" if not title or title.lower().startswith(("http://","https://")) else "company"
                    needs_manual = ValueError(f"I read the posting but could not reliably identify the {missing}. "
                                              "Complete the form below; the captured description was kept.")
                    needs_manual.prefill = {"title": "" if missing == "job title" else title, "company": company,
                                            "location": location, "requisition": requisition, "description": description}
                    raise needs_manual
                from .fetcher import extract_compensation
                compensation = (extract_compensation(base_salary=base_salary) if base_salary else "") or pay.read_pay(description)["compensation"]
                capture_source="source_url_import"
            from .fetcher import closed_posting_indicator, deadline_passed
            closed_indicator = closed_posting_indicator(description)
            if not closed_indicator and mode != "manual":
                closed_indicator = deadline_passed(valid_through, pacific_date())
            job_id=make_job_id(company,title,requisition,url or description[:500])
            if queue_file(root,job_id): raise ValueError("This job is already in the queue.")
            today=datetime.now(timezone.utc).date().isoformat()
            job={"job_id":job_id,"created_at":now_iso(),"status":"new","title":title,"company":company,
                 "requisition":requisition,"location":location,"compensation":compensation,"source_url":url,
                 "description":description,"first_seen":today,"last_seen":today,"times_seen":1,
                 "listing_status":"seen_online","discovered_by":"manual_url_import" if mode!="manual" else "manual_entry"}
            if closed_indicator:
                job["closed_indicator"]=closed_indicator
                job["closed_detected_at"]=now_iso()
            from .deadline import attach as attach_availability
            attach_availability(job,description,valid_through if mode!="manual" else "")
            write_json_atomic(root/"03_job_queue"/"new"/f"{job_id}.json",job)
            from .job_snapshot import capture_job_snapshot
            capture_job_snapshot(root,job,description,capture_source,capture_method=capture_method)
            if closed_indicator:
                flash(f"POST CLOSED detected: {closed_indicator}","error")
            else:
                flash("Job imported. Review it before preparing an application.","success")
            return redirect(url_for("review_job",job_id=job_id))
        except Exception as exc:
            from .fetcher import PostingFetchBlocked
            flash(str(exc),"error")
            prefill = getattr(exc, "prefill", {})
            manual_open = bool(prefill) or isinstance(exc, PostingFetchBlocked) or request.form.get("mode") == "manual"
            form = {**request.form.to_dict(), **prefill}
            return render_template("new_job.html", form=form, manual_open=manual_open),400

    @app.get("/handoff")
    def handoff():
        """Accept one job selected from the existing ChatGPT Morning Job Shortlist."""
        try:
            title = request.args.get("title", "").strip()
            company = request.args.get("company", "").strip()
            source_url = request.args.get("source_url", "").strip()
            if not title or not company or not source_url:
                raise ValueError("The shortlist handoff requires title, company, and source_url.")
            if not source_url.lower().startswith(("http://", "https://")):
                raise ValueError("The job posting URL must begin with http:// or https://.")

            from .inbox import canonical_url
            wanted = canonical_url(source_url)
            for state in QUEUE_STATES:
                for path in (root / "03_job_queue" / state).glob("*.json"):
                    existing = read_json(path)
                    if canonical_url(existing.get("source_url", "")) == wanted:
                        today = pacific_date()
                        existing["last_seen"] = today
                        existing["times_seen"] = int(existing.get("times_seen", 1)) + 1
                        target = path
                        if state == "passed" and today >= existing.get("reconsider_after", "9999-12-31")[:10]:
                            existing["status"] = "reconsider"
                            existing["reconsidered_at"] = now_iso()
                            target = root / "03_job_queue" / "reconsider" / path.name
                        write_json_atomic(target, existing)
                        from .job_packet import sync_sighting_audit
                        sync_sighting_audit(root, existing)
                        if target != path:
                            path.unlink()
                        flash(f"Already tracked as {existing['status'].upper()}; sighting history updated.", "success")
                        return redirect(url_for("review_job", job_id=existing["job_id"]))

            summary = request.args.get("summary", "").strip()
            requisition = request.args.get("requisition", "").strip()
            job_id = make_job_id(company, title, requisition, wanted)
            today = pacific_date()
            job = {
                "job_id": job_id, "created_at": now_iso(), "status": "new",
                "title": title, "company": company, "requisition": requisition,
                "location": request.args.get("location", "").strip(),
                "compensation": request.args.get("compensation", "").strip(),
                "source_url": wanted,
                "description": summary or "Shortlisted outside the app. Full posting text was not included in the handoff.",
                "match_reason": request.args.get("match_reason", "").strip(),
                "first_seen": today, "last_seen": today, "times_seen": 1,
                "listing_status": "seen_online", "discovered_by": "chatgpt_morning_shortlist_handoff",
            }
            description = job["description"]
            capture_source = "scheduler_summary"
            fetch_error = ""
            try:
                from .fetcher import read_description
                provenance = {}
                description = read_description(None, wanted, provenance)
                capture_source = "source_url_fetch"
            except Exception as exc:
                fetch_error = str(exc)
            job["description"] = description
            pay.fill(job, description)
            from .fetcher import closed_posting_indicator
            if closed_indicator := closed_posting_indicator(description):
                job["closed_indicator"] = closed_indicator
                job["closed_detected_at"] = now_iso()
            from .deadline import attach as attach_availability
            attach_availability(job, description)
            write_json_atomic(root / "03_job_queue" / "new" / f"{job_id}.json", job)
            from .job_snapshot import capture_job_snapshot
            capture_job_snapshot(root, job, description, capture_source,
                                 scheduler_summary=summary, fetch_error=fetch_error,
                                 capture_method=provenance.get("capture_method", "") if capture_source == "source_url_fetch" else "")
            flash("Job received from Morning Job Shortlist.", "success")
            return redirect(url_for("review_job", job_id=job_id))
        except Exception as exc:
            flash(str(exc), "error")
            return redirect(url_for("dashboard"))

    @app.route("/shortlist/import", methods=["GET", "POST"])
    def import_shortlist():
        if request.method == "GET":
            return render_template("import_shortlist.html")
        from .shortlist_parser import parse_shortlist
        jobs = parse_shortlist(request.form.get("shortlist", ""))
        if not jobs:
            flash("No jobs were recognized. Use Company: and Title: for each job.", "error")
            return render_template("import_shortlist.html"), 400
        added = duplicate = 0
        for item in jobs:
            description = item.get("description") or "Description not provided. Open the saved posting before deciding."
            job_id = make_job_id(item["company"], item["title"], item.get("requisition", ""), item.get("source_url") or description[:500])
            if queue_file(root, job_id):
                duplicate += 1
                continue
            job = {"job_id": job_id, "created_at": now_iso(), "status": "new", **item, "description": description}
            pay.fill(job, description)
            write_json_atomic(root / "03_job_queue" / "new" / f"{job_id}.json", job)
            from .job_snapshot import capture_job_snapshot
            capture_job_snapshot(root, job, description, "scheduler_payload")
            added += 1
        flash(f"Imported {added} jobs" + (f"; skipped {duplicate} duplicates." if duplicate else "."), "success")
        return redirect(url_for("review_next" if added else "dashboard"))

    @app.get("/review")
    def review_next():
        job = next_active_job()
        if job:
            return redirect(url_for("review_job", job_id=job["job_id"]))
        flash("There are no active opportunities waiting for review.", "success")
        return redirect(url_for("dashboard"))

    @app.get("/jobs/<job_id>")
    def review_job(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        job = read_json(source)
        if source.parent.name == "merged" and job.get("merged_into"):
            return redirect(url_for("review_job", job_id=job["merged_into"]))
        if not job.get("viewed_at") and source.parent.name in {"new", "reconsider", "apply", "saved"}:
            job["viewed_at"] = now_iso()    # New -> Viewed, once; nothing else about the job changes
            write_json_atomic(source, job)
        from .job_snapshot import description_is_complete, ensure_legacy_snapshot, read_snapshot_metadata, snapshot_description
        ensure_legacy_snapshot(root, job)
        job["description"] = snapshot_description(root, job)
        from .job_snapshot import score_is_stale
        job["score_stale"] = score_is_stale(root, job)
        progress = job_progress(root, job, source.parent.name)
        job["badge"] = progress["badge"]
        job["has_package"] = progress["has_package"]
        job["package_missing"] = progress["package_missing"]
        job["workspace_state"] = progress["workspace_state"] if progress["workspace_state"] in {"applied", "ready"} else job.get("status", "")
        from .deadline import evaluate as evaluate_availability
        job["availability_view"] = evaluate_availability(job.get("availability"))
        from .job_snapshot import posting_closed_reason
        closed_reason = "" if job["workspace_state"] in {"ready", "applied"} else posting_closed_reason(root, job)
        can_fetch = (bool(app.config.get("LOCAL_SEARCH")) and str(job.get("discovered_by", "")).startswith("chatgpt") and str(job.get("source_url", "")).startswith("http"))
        return render_template("review.html", can_fetch=can_fetch, job=job, listing=listing.Listings(root).of(job),
                               snapshot=read_snapshot_metadata(root, job_id),
                               description_complete=description_is_complete(root, job),
                               closed_reason=closed_reason)

    @app.post("/jobs/<job_id>/archive")
    def archive_job(job_id: str):
        """Take a job off every list. Nothing is removed; restore puts it back where it was."""
        source = queue_file(root, job_id)
        if not source or source.parent.name == "archived":
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        job = read_json(source)
        if job_progress(root, job, source.parent.name)["workspace_state"] == "applied":
            flash("Applied jobs stay in your application history and are not archived.", "error")
            return redirect(url_for("review_job", job_id=job_id))
        job.update(archived_from=source.parent.name, archived_status=job.get("status", ""), archived_at=now_iso(), status="archived")
        write_json_atomic(root / "03_job_queue" / "archived" / source.name, job)
        source.unlink()
        flash(f"Archived: {job.get('title', '')}. Restore it from the Overview page.", "success")
        return redirect(url_for("overview"))

    @app.post("/jobs/<job_id>/restore")
    def restore_job(job_id: str):
        source = queue_file(root, job_id)
        if not source or source.parent.name != "archived":
            flash("That job is not archived.", "error")
            return redirect(url_for("overview"))
        job = read_json(source)
        state = job.pop("archived_from", "new")
        job["status"] = job.pop("archived_status", "") or state
        job.pop("archived_at", None)
        write_json_atomic(root / "03_job_queue" / (state if state in QUEUE_STATES else "new") / source.name, job)
        source.unlink()
        flash(f"Restored: {job.get('title', '')}.", "success")
        return redirect(url_for("review_job", job_id=job_id))

    @app.post("/jobs/<job_id>/description")
    def enrich_description(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        job = read_json(source)
        try:
            action = request.form.get("description_action", "paste")
            if action == "fetch":
                from .fetcher import read_description
                provenance = {}
                description = read_description(None, job.get("source_url"), provenance)
                capture_source = "source_url_retry"
                capture_method = provenance.get("capture_method", "")
            else:
                description = request.form.get("full_description", "")
                capture_source = "pasted_full_description"
                capture_method = "manual"
            from .fetcher import closed_posting_indicator
            if closed_indicator := closed_posting_indicator(description):
                job["closed_indicator"] = closed_indicator
                job["closed_detected_at"] = now_iso()
                write_json_atomic(source, job)
                flash(f"POST CLOSED detected: {closed_indicator}. The description was not saved.", "error")
                return redirect(url_for("review_job", job_id=job_id))
            from .job_snapshot import enrich_job_snapshot
            enrich_job_snapshot(root, job, description, capture_source, capture_method=capture_method)
            job["description"] = description.strip()
            job["description_enriched_at"] = now_iso()
            write_json_atomic(source, job)
            flash("Full job description saved. Package building is now available.", "success")
        except Exception as exc:
            flash(str(exc), "error")
        return redirect(url_for("review_job", job_id=job_id))

    @app.post("/jobs/<job_id>/decision")
    def decision(job_id: str):
        choice = request.form["decision"]
        if choice not in {"apply", "saved", "passed", "never", "closed"}:
            flash("Invalid decision.", "error")
            return redirect(url_for("review_job", job_id=job_id))
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        job = read_json(source)
        if choice == "apply":
            from .job_snapshot import description_is_complete, posting_closed_reason
            if closed := posting_closed_reason(root, job):
                flash(f"POST CLOSED - application preparation is blocked. {closed}", "error")
                return redirect(url_for("review_job", job_id=job_id))
            if not description_is_complete(root, job) and app.config.get("LOCAL_SEARCH"):
                try:                                    # fetch the employer's posting and pay now; pasting is the fallback
                    from .local_search import Http
                    enrich.full_postings(root, Http(), only=job_id)
                    job = read_json(source)
                except Exception:
                    pass
            if not description_is_complete(root, job):
                reason = listing.Listings(root).of(job)["reason"]
                flash(f"Add the full job description before choosing Apply. {reason}".strip(), "error")
                return redirect(url_for("review_job", job_id=job_id))
        if not (choice == "apply" and job.get("status") == "apply" and job.get("decision_at")):
            job["decision_at"] = now_iso()    # the package folder name is built from this; never change it for a job already in preparation
        job["status"] = choice
        if choice == "passed":
            job["passed_at"] = now_iso()
            job["pass_count"] = int(job.get("pass_count", 0)) + 1
            job["reconsider_after"] = (datetime.now(timezone.utc) + timedelta(days=21)).date().isoformat()
        elif choice == "never":
            job["never_at"] = now_iso()
        elif choice == "closed":
            job["closed_at"] = now_iso()
            job["closure_reason"] = "posting_unavailable"
            job["listing_status"] = "closed"
        following = following_active_ids(job_id)    # successor is decided BEFORE this record moves
        target = root / "03_job_queue" / choice / source.name
        write_json_atomic(target, job)
        if target != source:
            source.unlink()
        if choice == "apply":
            folder = root / "APPLIED" / application_folder_name(job)
            if (folder / "preparation_result.json").exists():
                return redirect(url_for("application_ready", job_id=job_id))
            if not app.config.get("SKIP_CONTACT_RESEARCH"):
                try:
                    from .contact_research import research_job_contacts
                    packet = research_job_contacts(root, job)
                    if packet.get("contact_status") == "found":
                        flash("Verified public follow-up contact information was added to this job packet.", "success")
                    elif packet.get("contact_status") == "research_incomplete":
                        flash("Some public contact sources were unavailable; preparation can continue normally.", "error")
                except Exception as exc:
                    flash(f"Contact research could not finish; preparation can continue: {exc}", "error")
            return redirect(url_for("prepare_options", job_id=job_id))
        if choice == "closed":
            flash(f"{job['title']} marked JOB CLOSED.", "success")
        else:
            flash(f"{job['title']} marked {choice.upper()}.", "success")
        return continue_after(following)

    @app.route("/jobs/<job_id>/prepare", methods=["GET", "POST"])
    def prepare_options(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        if app.config.get("LOCAL_SEARCH"):          # the real server only: get this employer's posting before building from it
            try:
                from .local_search import Http
                enrich.full_postings(root, Http(), only=job_id)
            except Exception:
                pass                                    # the page then says it has only the summary
        job = read_json(source)
        from .job_packet import load_job_packet
        packet = load_job_packet(root, job)
        from .job_snapshot import description_is_complete, read_snapshot_metadata
        metadata = read_snapshot_metadata(root, job_id) or {}
        summary_only = str(job.get("discovered_by", "")).startswith("chatgpt") and not metadata.get("enriched_at")
        description_complete = description_is_complete(root, job)
        summary_only = not description_complete
        if request.method == "GET":
            folder = root / "APPLIED" / application_folder_name(job)
            if package_queue.status_of(root, job_id).get("status") == "waiting":
                package_queue.sync(root)
            if (folder / "preparation_result.json").exists():
                return redirect(url_for("application_ready", job_id=job_id))
            return render_template("prepare.html", job=job, packet=packet, summary_only=summary_only,
                                   description_complete=description_complete, auto_mode=_auto_mode(),
                                   inbox_ready=package_queue.inbox_ready(root), sent=package_queue.status_of(root, job_id))
        try:
            from .preparation_queue import request_preparation
            request_preparation(root, job, True)
            return redirect(url_for("gpt_handoff", job_id=job_id))
        except Exception as exc:
            flash(str(exc), "error")
            return render_template("prepare.html", job=job, packet=packet,
                                   description_complete=description_complete, auto_mode=_auto_mode()), 400

    @app.post("/jobs/<job_id>/send-package")
    def send_package(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        try:
            package_queue.send(root, read_json(source))
            flash("Sent to your Google Drive inbox. The package is built when the answer arrives. Nothing was submitted.", "success")
        except Exception as exc:
            flash(str(exc), "error")
        return redirect(url_for("prepare_options", job_id=job_id))

    def _auto_mode() -> str:
        from .model_client import load_access
        mode = load_access(root).get("mode", "manual")
        return mode if mode in ("direct", "hq") else ""

    def _open_built_folder(folder: Path) -> None:
        if app.config.get("SKIP_OPEN_FOLDER") or app.testing or os.name != "nt":
            return
        os.startfile(folder)
        _bring_explorer_to_front(folder)

    @app.post("/jobs/<job_id>/build")
    def build_application_package(job_id: str):
        """One click: model writes, hard checks gate, auditor checks, existing builder assembles. Manual handoff stays at /prepare."""
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        from .model_client import ModelUnavailable, make_client
        from .auto_builder import start_build
        try:
            from .auto_builder import any_live_run
            live = any_live_run(root)
            if live:      # check first: our own running model would otherwise be reported as "another program is using a model"
                flash("This job is already being built." if live.get("job_id") == job_id else
                      f"Another package is being built right now ({live.get('title')}, {live.get('company')}). One build runs at a time; "
                      "try again when it finishes. Nothing is queued.", "error")
                return redirect(url_for("build_progress", job_id=live["job_id"]))
            client = app.config.get("MODEL_CLIENT_FACTORY", make_client)(root)
            client.preflight()
            start_build(root, job_id, client, include_cover_letter=True, on_done=_open_built_folder)
        except ModelUnavailable as exc:
            flash(str(exc), "error")
            if "already being built" in str(exc):
                return redirect(url_for("build_progress", job_id=job_id))
            return redirect(url_for("prepare_options", job_id=job_id))
        except Exception as exc:
            flash(f"The build could not start: {exc}", "error")
            return redirect(url_for("prepare_options", job_id=job_id))
        return redirect(url_for("build_progress", job_id=job_id))

    @app.get("/jobs/<job_id>/building")
    def build_progress(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            return redirect(url_for("dashboard"))
        from .auto_builder import read_run, reconcile_runs
        reconcile_runs(root)
        return render_template("building.html", job=read_json(source), run=read_run(root, job_id) or {})

    @app.get("/jobs/<job_id>/build/status")
    def build_status(job_id: str):
        from .auto_builder import read_run, reconcile_runs
        reconcile_runs(root)
        run = read_run(root, job_id) or {}
        keys = ("status", "stage", "detail", "writes", "audits", "error", "started_at", "ended_at")
        return {k: run.get(k) for k in keys} | {"ready_url": url_for("application_ready", job_id=job_id) if run.get("status") == "completed" else ""}

    @app.route("/jobs/<job_id>/score", methods=["GET", "POST"])
    def score_job(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        job = read_json(source)
        from .pre_application_scoring import save_pre_application_match, scoring_prompt
        if request.method == "POST":
            try:
                save_pre_application_match(root, job_id, request.form.get("score_json", ""))
                flash("Pre-application score saved.", "success")
                return redirect(url_for("review_job", job_id=job_id))
            except Exception as exc:
                flash(str(exc), "error")
        try:
            prompt = scoring_prompt(root, job)
        except Exception as exc:
            if request.method == "GET":
                flash(str(exc), "error")
            return redirect(url_for("review_job", job_id=job_id))
        return render_template("score_handoff.html", job=job, prompt=prompt), (400 if request.method == "POST" else 200)

    @app.get("/jobs/<job_id>/gpt-handoff")
    def gpt_handoff(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        from .job_snapshot import posting_closed_reason
        if closed := posting_closed_reason(root, read_json(source)):
            flash(f"POST CLOSED - application handoff is blocked. {closed}", "error")
            return redirect(url_for("review_job", job_id=job_id))
        from .preparation_queue import preparation_prompt
        try:
            prompt = preparation_prompt(root, job_id)
        except Exception as exc:
            flash(str(exc), "error")
            return redirect(url_for("prepare_options", job_id=job_id))
        return render_template("gpt_handoff.html", job=read_json(source), prompt=prompt)

    @app.get("/jobs/<job_id>/pending")
    def preparation_pending(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            return redirect(url_for("dashboard"))
        from .preparation_queue import finalize_result
        try:
            if finalize_result(root, job_id):
                flash("Application package prepared. Nothing was submitted.", "success")
                return redirect(url_for("application_ready", job_id=job_id))
        except Exception as exc:
            flash(f"Preparation result needs attention: {exc}", "error")
        request_path = root / "10_agent_tasks" / "preparation_requests" / f"{job_id}.json"
        if not request_path.exists():
            flash("Build the application package to add a fresh preparation request.", "error")
            return redirect(url_for("prepare_options", job_id=job_id))
        return redirect(url_for("gpt_handoff", job_id=job_id))

    @app.post("/jobs/<job_id>/preparation-result")
    def preparation_result(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        try:
            uploaded = request.files.get("result_file")
            if uploaded and uploaded.filename:
                if not uploaded.filename.lower().endswith(".json"):
                    raise ValueError("The uploaded preparation result must be a JSON file.")
                raw_bytes = uploaded.read(2 * 1024 * 1024 + 1)
                if len(raw_bytes) > 2 * 1024 * 1024:
                    raise ValueError("The preparation result exceeds the 2 MB limit.")
                raw = raw_bytes.decode("utf-8-sig")
            else:
                raw = request.form.get("result_json", "")
            from .preparation_queue import submit_preparation_result
            submit_preparation_result(root, job_id, raw)
            flash("Application package prepared. Nothing was submitted.", "success")
            return redirect(url_for("application_ready", job_id=job_id))
        except Exception as exc:
            flash(str(exc), "error")
            from .preparation_queue import preparation_prompt
            return render_template("gpt_handoff.html", job=read_json(source),
                                   prompt=preparation_prompt(root, job_id)), 400

    @app.post("/jobs/<job_id>/rebuild")
    def rebuild_package(job_id: str):
        """Set an unsent package aside (kept, never deleted) so it can be built again from the current posting."""
        source = queue_file(root, job_id)
        if not source:
            return redirect(url_for("dashboard"))
        folder = root / "APPLIED" / application_folder_name(read_json(source))
        status_file = folder / "application_status.json"
        if status_file.exists() and read_json(status_file).get("submitted"):
            flash("This application is recorded as applied, so its documents stay as they were sent.", "error")
            return redirect(url_for("application_ready", job_id=job_id))
        if folder.exists():
            kept = root / "04_applications" / "previous" / f"{folder.name}_{now_iso().replace(':', '-')}"
            kept.parent.mkdir(parents=True, exist_ok=True)
            folder.rename(kept)
            flash(f"The old documents are kept in {kept}.", "success")
        else:
            kept = root / "04_applications" / "previous" / f"{folder.name}_{now_iso().replace(':', '-')}"
        package_queue.cancel(root, job_id)
        for relative in (f"preparation_requests/{job_id}.json", f"preparation_requests/{job_id}.prompt.txt",
                         f"preparation_results/{job_id}.json"):
            pending = root / "10_agent_tasks" / relative
            if pending.exists():
                archived = kept / "agent_tasks" / relative
                archived.parent.mkdir(parents=True, exist_ok=True)
                pending.rename(archived)
        return redirect(url_for("prepare_options", job_id=job_id))

    @app.get("/jobs/<job_id>/ready")
    def application_ready(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            return redirect(url_for("dashboard"))
        job = read_json(source)
        folder = root / "APPLIED" / application_folder_name(job)
        result_path = folder / "preparation_result.json"
        if not result_path.exists():
            status_file = folder / "application_status.json"
            if status_file.exists() and read_json(status_file).get("submitted"):
                flash("This application is recorded as applied. No package was built here.", "success")
                return redirect(url_for("review_job", job_id=job_id))
            flash("Prepare the application package first.", "error")
            return redirect(url_for("prepare_options", job_id=job_id))
        files = sorted(p.name for p in folder.iterdir() if p.is_file() and p.suffix.lower() in {".docx", ".pdf", ".md", ".txt"})
        status_path = folder / "application_status.json"
        application_status = read_json(status_path) if status_path.exists() else {}
        metadata_path = folder / "job_metadata.json"
        job["package_stale"] = False
        if metadata_path.exists() and not application_status.get("submitted"):
            from .job_snapshot import snapshot_description
            job["package_stale"] = (read_json(metadata_path).get("description", "").strip()
                                    != snapshot_description(root, job).strip())
        return render_template("ready.html", job=job, folder=folder, result=read_json(result_path), files=files,
                               application_status=application_status)

    @app.get("/jobs/<job_id>/files/<path:filename>")
    def application_file(job_id: str, filename: str):
        source = queue_file(root, job_id)
        if not source:
            abort(404)
        folder = root / "APPLIED" / application_folder_name(read_json(source))
        return send_from_directory(folder, filename, as_attachment=True)

    @app.get("/jobs/<job_id>/posting")
    def open_posting(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            return redirect(url_for("dashboard"))
        posting = read_json(source).get("source_url")
        if not posting:
            flash("No source URL was saved for this job.", "error")
            return redirect(url_for("review_job", job_id=job_id))
        return redirect(posting)

    @app.post("/jobs/<job_id>/open-folder")
    def open_folder(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        folder = root / "APPLIED" / application_folder_name(read_json(source))
        if not folder.exists():
            flash("Prepare the application package first.", "error")
        elif os.name == "nt":
            os.startfile(folder)
            _bring_explorer_to_front(folder)
            flash("Application folder opened in File Explorer.", "success")
        else:
            flash(str(folder), "success")
        return redirect(url_for("application_ready", job_id=job_id))

    @app.post("/jobs/<job_id>/mark-applied")
    def mark_applied(job_id: str):
        source = queue_file(root, job_id)
        if not source:
            flash("Job not found.", "error")
            return redirect(url_for("dashboard"))
        job = read_json(source)
        queue = source.parent.name
        if queue not in {"new", "reconsider", "saved", "apply"}:
            flash("Only an open job can be marked applied.", "error")
            return redirect(url_for("review_job", job_id=job_id))
        following = following_active_ids(job_id)    # successor is decided BEFORE this record moves
        try:
            if queue != "apply":
                # Applied directly on the employer site, no local package: file it under "apply" (the internal queue that holds
                # prepared and applied jobs). decision_at is set first because the APPLIED folder name is built from it.
                job["status"] = "apply"
                job["decision_at"] = now_iso()
                write_json_atomic(root / "03_job_queue" / "apply" / source.name, job)
                source.unlink()
            folder = root / "APPLIED" / application_folder_name(job)
            status_path = folder / "application_status.json"
            if status_path.exists():
                status = read_json(status_path)
            else:
                folder.mkdir(parents=True, exist_ok=True)
                write_json_atomic(folder / "job_metadata.json", job)
                status = {"job_id": job["job_id"], "package_built": False, "contacted": False}
            if not status.get("submitted"):
                status["submitted_at"] = now_iso()
            status.update({"submitted": True, "status": "applied"})
            write_json_atomic(status_path, status)
        except Exception as exc:
            flash(f"Could not mark APPLIED: {exc}", "error")
            built = (root / "APPLIED" / application_folder_name(job) / "preparation_result.json").exists()
            return redirect(url_for("application_ready" if built else "review_job", job_id=job_id))
        flash(f"Marked APPLIED: {job['title']} at {job['company']}. Your manual submission is recorded.", "success")
        return continue_after(following)

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    app = create_app(root)
    app.config["LOCAL_SEARCH"] = True      # only the real server starts the local search; tests and imports of create_app never do
    url = f"http://127.0.0.1:{args.port}"
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
