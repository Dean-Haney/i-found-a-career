import json
import tempfile
import unittest
from pathlib import Path

from i_found_a_career.cli import initialize
from i_found_a_career.job_packet import load_job_packet
from i_found_a_career.job_snapshot import capture_job_snapshot, ensure_legacy_snapshot


class JobPacketTests(unittest.TestCase):
    def test_snapshot_creates_normalized_packet(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initialize(root)
            job = {"job_id": "job1", "company": "Example", "title": "Analyst", "requisition": "R-7",
                   "source_url": "https://jobs.example.com/7", "location": "Remote", "compensation": "$30/hr",
                   "match_reason": "SQL experience", "created_at": "2026-09-06T00:00:00Z"}
            capture_job_snapshot(root, job, "Responsibilities\nBuild reports\nRequired Qualifications\nSQL", "scheduler_payload")
            packet = load_job_packet(root, job)
            self.assertEqual(packet["application"]["source_platform"], "jobs.example.com")
            self.assertEqual(packet["role"]["responsibilities"], ["Build reports"])
            self.assertEqual(packet["role"]["required_qualifications"], ["SQL"])
            self.assertEqual(packet["contact_status"], "not_researched")

    def test_existing_snapshot_is_upgraded_without_rewriting_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initialize(root)
            job = {"job_id": "legacy", "company": "Example", "title": "Analyst", "description": "Original"}
            record = root / "03_job_queue/records/legacy"
            record.mkdir(parents=True)
            (record / "job_description.txt").write_text("Original\n", encoding="utf-8")
            (record / "source_snapshot_metadata.json").write_text(json.dumps({"immutable": True}), encoding="utf-8")
            ensure_legacy_snapshot(root, job)
            self.assertTrue((record / "job_packet.json").exists())
            self.assertEqual((record / "job_description.txt").read_text(encoding="utf-8"), "Original\n")


if __name__ == "__main__":
    unittest.main()
