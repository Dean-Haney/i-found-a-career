from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt

from .models import TargetedResumePlan


def _set_font(run, name: str, size: float, bold: bool = False) -> None:
    run.font.name = name
    run._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), name)
    run._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), name)
    run.font.size = Pt(size)
    run.bold = bold


def _keep_with_next(paragraph) -> None:
    paragraph.paragraph_format.keep_with_next = True


def opening_phrase(text: str) -> str:
    """The opening action word of an accomplishment ("Build and operate" counts as one phrase)."""
    match = re.match(r"\s*[A-Za-z][\w/'-]*(?: and [a-z][\w-]*)?", text)
    return match.group(0) if match else ""


def _section_heading(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(5)
    p.paragraph_format.space_after = Pt(2)
    _keep_with_next(p)
    _set_font(p.add_run(text), "Arial", 11.5, True)


def _set_margins(section, vertical: float, horizontal: float) -> None:
    section.top_margin = Inches(vertical)
    section.bottom_margin = Inches(vertical)
    section.left_margin = Inches(horizontal)
    section.right_margin = Inches(horizontal)


def _mark_font_size(paragraph, size: float) -> None:
    """Size the paragraph mark so empty spacer lines keep their standalone height."""
    rpr = OxmlElement("w:rPr")
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(round(size * 2)))
    rpr.append(sz)
    paragraph._p.get_or_add_pPr().append(rpr)


def write_targeted_resume(path: Path, profile: dict, plan: TargetedResumePlan) -> None:
    doc = Document()
    _set_margins(doc.sections[0], 0.48, 0.58)
    _configure_resume_styles(doc)
    _add_resume_body(doc, profile, plan)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


def _configure_resume_styles(doc: Document) -> None:
    normal = doc.styles["Normal"]
    normal.font.name = "Arial"
    normal._element.rPr.rFonts.set(qn("w:ascii"), "Arial")
    normal._element.rPr.rFonts.set(qn("w:hAnsi"), "Arial")
    normal.font.size = Pt(9.25)
    normal.paragraph_format.space_after = Pt(0)


def _add_resume_body(doc: Document, profile: dict, plan: TargetedResumePlan) -> None:
    identity = profile["identity"]
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(1)
    _set_font(p.add_run(identity["name"].upper()), "Arial", 18, True)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(1)
    _set_font(p.add_run(plan.headline.upper()), "Arial", 11.5, True)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(4)
    _set_font(p.add_run(f"{identity['location']} | {identity['phone']} | {identity['email']}"), "Arial", 9.5)

    _section_heading(doc, "PROFESSIONAL SUMMARY")
    doc.add_paragraph(plan.summary)
    _section_heading(doc, "CORE COMPETENCIES")
    doc.add_paragraph(" | ".join(plan.competencies))
    _section_heading(doc, "PROFESSIONAL EXPERIENCE")

    plan_roles = {role.experience_id: role for role in plan.roles}
    for item in profile["experience"]:
        role = plan_roles.get(item["id"])
        if not role or not role.bullets:
            continue
        employer_line = item["employer"] + (f" | {item['location']}" if item["location"] else "")
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(3)
        _keep_with_next(p)
        _set_font(p.add_run(employer_line), "Arial", 9.5, True)
        p = doc.add_paragraph()
        _keep_with_next(p)
        _set_font(p.add_run(item["title"]), "Arial", 9.5, True)
        _set_font(p.add_run(f" | {item['dates']}"), "Arial", 9.5)
        for index, bullet in enumerate(role.bullets):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.24)
            p.paragraph_format.keep_together = True
            p.paragraph_format.keep_with_next = index < len(role.bullets) - 1
            lead = opening_phrase(bullet.text)
            if lead:
                _set_font(p.add_run(lead), "Arial", 9.25, True)
            _set_font(p.add_run(bullet.text[len(lead):]), "Arial", 9.25)

    _section_heading(doc, "EDUCATION")
    for education in profile["education"]:
        p = doc.add_paragraph()
        _set_font(p.add_run(education["degree"]), "Arial", 9.5, True)
        _set_font(p.add_run(f" | {education['school']}"), "Arial", 9.5)

    _section_heading(doc, "MILITARY SERVICE & COMMUNITY INVOLVEMENT")
    doc.add_paragraph(" | ".join(profile["service"]))


def write_cover_letter(path: Path, profile: dict, job: dict, body: str) -> None:
    doc = Document()
    _set_margins(doc.sections[0], 0.75, 0.85)
    normal = doc.styles["Normal"]
    normal.font.name = "Arial"
    normal._element.rPr.rFonts.set(qn("w:ascii"), "Arial")
    normal._element.rPr.rFonts.set(qn("w:hAnsi"), "Arial")
    normal.font.size = Pt(10.5)
    normal.paragraph_format.space_after = Pt(8)
    _add_cover_letter_body(doc, profile, job, body)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


def _add_cover_letter_body(doc: Document, profile: dict, job: dict, body: str) -> None:
    """Cover letter content with explicit formatting, independent of the document's Normal style."""
    def paragraph(text: str = "", size: float = 10.5, bold: bool = False):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(8)
        _mark_font_size(p, 10.5)
        if text:
            _set_font(p.add_run(text), "Arial", size, bold)
        return p

    identity = profile["identity"]
    paragraph(identity["name"], 16, True)
    paragraph(f"{identity['location']} | {identity['phone']} | {identity['email']}")
    paragraph()
    paragraph(f"Re: {job['title']} - {job['company']}")
    paragraph()
    for block in [part.strip() for part in body.split("\n\n") if part.strip()]:
        paragraph(block)


def write_combined_cover_letter_and_resume(path: Path, profile: dict, job: dict, body: str,
                                           plan: TargetedResumePlan) -> None:
    """Cover letter first, then a new-page section break, then the resume with its own margins."""
    doc = Document()
    _set_margins(doc.sections[0], 0.75, 0.85)
    _configure_resume_styles(doc)
    _add_cover_letter_body(doc, profile, job, body)
    _set_margins(doc.add_section(WD_SECTION.NEW_PAGE), 0.48, 0.58)
    _add_resume_body(doc, profile, plan)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
