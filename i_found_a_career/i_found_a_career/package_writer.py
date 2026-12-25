from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .models import PreparationResult
from .resume_writer import write_combined_cover_letter_and_resume, write_cover_letter, write_targeted_resume
from .storage import application_folder_name, now_iso, read_json, write_json_atomic, slug


def _write(path: Path, text: str) -> None:
    path.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")


_WORD_PDF_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$word = $null; $doc = $null
try {
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $doc = $word.Documents.Open($env:IFAC_DOCX_IN, $false, $true)
    $doc.ExportAsFixedFormat($env:IFAC_PDF_OUT, 17)
} finally {
    if ($doc) { $doc.Close(0) }
    if ($word) { $word.Quit() }
}
"""


def _convert_docx_to_pdf_with_word(docx: Path, pdf: Path) -> str:
    """Convert with Microsoft Word for exact fidelity. Returns '' on success, else the error."""
    if os.name != "nt":
        return "PDF conversion uses Microsoft Word and is only available on Windows."
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    env = dict(os.environ, IFAC_DOCX_IN=str(docx), IFAC_PDF_OUT=str(pdf))
    try:
        completed = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _WORD_PDF_SCRIPT],
            env=env, capture_output=True, text=True, timeout=180, check=False,
        )
    except Exception as exc:
        return f"Word PDF conversion could not run: {exc}"
    if completed.returncode != 0 or not pdf.exists():
        return (completed.stderr or completed.stdout or "Word did not produce a PDF.").strip()[:500]
    return ""


def create_application_package(root: Path, job: dict, result: PreparationResult, include_cover_letter: bool = False, dest: Path | None = None) -> Path:
    folder = dest if dest is not None else root / "APPLIED" / application_folder_name(job)
    if folder.exists():
        raise FileExistsError(f"Application package already exists: {folder}")
    work_folder = folder.with_name(f".{folder.name}.building")
    if work_folder.exists():
        shutil.rmtree(work_folder)
    work_folder.mkdir(parents=True)

    profile = read_json(root / "00_profile" / "verified_experience.json")
    candidate_name = profile["identity"]["name"]
    candidate_slug = slug(candidate_name, 50)
    config = read_json(root / "config" / "agent_config.json")
    baseline = root / config["baseline_resume"]
    shutil.copy2(baseline, work_folder / f"baseline_resume_used{baseline.suffix.lower()}")
    _write(work_folder / "job_description.txt", job["description"])
    _write(work_folder / "source_url.txt", job.get("source_url") or "Not provided")
    write_json_atomic(work_folder / "job_metadata.json", job)
    snapshot_folder = root / "03_job_queue" / "records" / job["job_id"]
    snapshot_metadata = snapshot_folder / "source_snapshot_metadata.json"
    if snapshot_metadata.exists():
        shutil.copy2(snapshot_metadata, work_folder / "source_snapshot_metadata.json")
    scheduler_summary = snapshot_folder / "scheduler_summary.txt"
    if scheduler_summary.exists():
        shutil.copy2(scheduler_summary, work_folder / "scheduler_summary.txt")
    packet_path = snapshot_folder / "job_packet.json"
    packet = read_json(packet_path) if packet_path.exists() else {}
    if packet_path.exists():
        shutil.copy2(packet_path, work_folder / "job_packet.json")

    match = result.match
    _write(work_folder / "match_analysis.md", "\n".join([
        f"# Match Analysis - {job['title']} at {job['company']}", "",
        f"**Score:** {match.score}/100", f"**Recommendation:** {match.recommendation}", "",
        "## Why it fits", *[f"- {x}" for x in match.strengths], "",
        "## Gaps", *([f"- {x}" for x in match.gaps] or ["- None identified"]), "",
        "## Risks", *([f"- {x}" for x in match.risks] or ["- None identified"]), "",
        "## Rationale", match.rationale,
    ]))
    _write(work_folder / "interview_brief.md", "\n".join([
        f"# Interview Brief - {job['title']} at {job['company']}", "",
        "## Opening", result.interview_opening, "", "## Talking points",
        *[f"- {x}" for x in result.interview_points], "", "## Questions to ask",
        *[f"- {x}" for x in result.interview_questions], "", "## Follow-up call script",
        result.follow_up_script,
    ]))
    changes = []
    for role in result.resume.roles:
        for bullet in role.bullets:
            changes.append(f"- `{role.experience_id}` from {', '.join(bullet.source_fact_ids)}: {bullet.text}")
    _write(work_folder / "resume_changes.md", "# Resume Draft Audit\n\n" + "\n".join(changes))
    _write(work_folder / "application_answers.md", f"# Application Worksheet (blank)\n\nNo portal questions were supplied for this job and NO answers were generated. "
           f"Paste the portal's actual questions here and write {candidate_name}-approved answers from the verified profile before using any of them.")
    contact_lines = ["# Public Follow-up Contacts", ""]
    contacts = packet.get("contacts", [])
    if contacts:
        for contact in contacts:
            contact_lines.extend([
                f"## {contact.get('name') or contact.get('organization') or 'Public contact'}",
                f"- Type: {contact.get('contact_type', '')}",
                f"- Phone: {contact.get('phone') or 'Not found'}",
                f"- Email: {contact.get('email') or 'Not found'}",
                f"- Confidence: {contact.get('confidence', '')}",
                f"- Source: {contact.get('source_url', '')}",
                f"- Captured: {contact.get('captured_at', '')}", "",
            ])
    else:
        contact_lines.extend(["No verified public recruiter or hiring contact was found.", "",
                              "The application package remains usable; do not guess private contact information."])
    _write(work_folder / "recruiter_contact.md", "\n".join(contact_lines))
    _write(work_folder / "DRAFT_REQUIRES_HUMAN_REVIEW.txt", "Nothing in this folder has been submitted or sent. Review every claim before use.")

    resume_name = f"{candidate_slug}_Resume_{slug(job['company'], 35)}_{slug(job['title'], 35)}_DRAFT.docx"
    write_targeted_resume(work_folder / resume_name, profile, result.resume)
    combined_pdf = combined_pdf_error = ""
    if include_cover_letter:
        letter_name = f"{candidate_slug}_Cover_Letter_{slug(job['company'], 35)}_DRAFT.docx"
        write_cover_letter(work_folder / letter_name, profile, job, result.cover_letter)
        combined_stem = f"{candidate_slug}_Cover_Letter_and_Resume_{slug(job['company'], 35)}"
        combined_docx = work_folder / f"{combined_stem}.docx"
        write_combined_cover_letter_and_resume(combined_docx, profile, job, result.cover_letter, result.resume)
        combined_pdf_error = _convert_docx_to_pdf_with_word(combined_docx, work_folder / f"{combined_stem}.pdf")
        if not combined_pdf_error:
            combined_pdf = f"{combined_stem}.pdf"
    status = {
        "job_id": job["job_id"], "status": "prepared_draft", "prepared_at": now_iso(),
        "submitted": False, "contacted": False, "human_review_required": True
    }
    if include_cover_letter:
        status["combined_pdf"] = combined_pdf
        status["combined_pdf_error"] = combined_pdf_error
    write_json_atomic(work_folder / "application_status.json", status)
    write_json_atomic(work_folder / "preparation_result.json", result.model_dump())
    work_folder.rename(folder)
    return folder
