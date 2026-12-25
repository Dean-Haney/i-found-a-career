import json
import tempfile
import unittest
from pathlib import Path

from docx import Document

from i_found_a_career.models import TargetedResumePlan
from i_found_a_career.resume_writer import opening_phrase, write_targeted_resume

ROOT = Path(__file__).resolve().parents[1]
NEEDS_PRIVATE = unittest.skipUnless((ROOT / "00_profile" / "verified_experience.json").is_file(), "needs the installation's private approved profile and baseline résumé")


@NEEDS_PRIVATE
class ResumeFormatTests(unittest.TestCase):
    """VA VR&E counselor's format (2026-12-18): no rules, no bullet symbols, indented, bold opening word."""

    def test_generated_resume_format(self):
        profile = json.loads((ROOT / "00_profile" / "verified_experience.json").read_text(encoding="utf-8-sig"))
        plan = TargetedResumePlan(headline="Analyst", summary="Summary.", competencies=["SQL"], roles=[
            {"experience_id": item["id"], "bullets": [{"text": item["facts"][0]["text"], "source_fact_ids": [item["facts"][0]["id"]]}]}
            for item in profile["experience"]])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "resume.docx"
            write_targeted_resume(path, profile, plan)
            document = Document(path)
        self.assertNotIn("pBdr", document.element.xml)
        self.assertFalse([p for p in document.paragraphs if p.style.name == "List Bullet"])
        indented = [p for p in document.paragraphs if p.paragraph_format.left_indent]
        self.assertEqual(len(indented), len(profile["experience"]))
        for paragraph in indented:
            self.assertTrue(paragraph.runs[0].bold)
            self.assertFalse(paragraph.runs[1].bold)
        self.assertEqual(sorted(p.text for p in indented), sorted(item["facts"][0]["text"] for item in profile["experience"]))

    def test_opening_phrase(self):
        self.assertEqual(opening_phrase("Build and operate a pipeline."), "Build and operate")
        self.assertEqual(opening_phrase("Combined data from files and databases."), "Combined")
