import json
import tempfile
import unittest
from pathlib import Path

from i_found_a_career.cli import initialize
from i_found_a_career.inbox import import_shortlist_file, process_inbox
from i_found_a_career.storage import read_json, write_json_atomic


class InboxTests(unittest.TestCase):
    def envelope(self, path, run_date="2026-09-05"):
        write_json_atomic(path, {"schema_version": 1, "run_date": run_date,
            "generated_at": run_date + "T09:30:00-07:00", "jobs": [{
                "title": "Data Analyst", "company": "Example", "source_url": "https://example.test/jobs/1?utm_source=x",
                "description": "SQL reporting", "match_reason": "Verified match"}]})

    def test_imports_and_archives_dated_shortlist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            path = root / "09_job_inbox/incoming/2026-09-05_morning_shortlist.json"; self.envelope(path)
            result = process_inbox(root)
            self.assertEqual(result["added"], 1)
            self.assertFalse(path.exists())
            self.assertTrue((root / "09_job_inbox/processed" / path.name).exists())
            record = next((root / "03_job_queue/records").iterdir())
            self.assertEqual((record / "job_description.txt").read_text(encoding="utf-8").strip(), "SQL reporting")
            metadata = read_json(record / "source_snapshot_metadata.json")
            self.assertTrue(metadata["immutable"])
            self.assertEqual(metadata["capture_source"], "scheduler_payload")

    def test_scheduled_task_producer_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            path = root / "09_job_inbox/incoming/scheduled.json"; self.envelope(path)
            data = read_json(path); data["producer"] = "chatgpt_desktop_scheduled_task"
            write_json_atomic(path, data)
            result = import_shortlist_file(root, path)
            job = read_json(next((root / "03_job_queue/new").glob("*.json")))
            self.assertEqual(result["producer"], "chatgpt_desktop_scheduled_task")
            self.assertEqual(result["jobs_received"], 1)
            self.assertEqual(job["discovered_by"], "chatgpt_desktop_scheduled_task")

    def test_legacy_envelope_remains_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            path = root / "09_job_inbox/incoming/legacy.json"; self.envelope(path)
            import_shortlist_file(root, path)
            job = read_json(next((root / "03_job_queue/new").glob("*.json")))
            self.assertEqual(job["discovered_by"], "chatgpt_desktop_scheduled_task")

    def test_empty_completed_search_is_distinct_from_missing_collector(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            path = root / "09_job_inbox/incoming/empty.json"
            write_json_atomic(path, {"schema_version": 1, "run_date": "2026-09-15",
                "generated_at": "2026-09-15T08:45:00-07:00",
                "producer": "chatgpt_desktop_scheduled_task", "jobs": []})
            result = process_inbox(root)
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["files_processed"], 1)
            self.assertEqual(result["jobs_received"], 0)
            self.assertIn("no qualifying jobs", result["message"].lower())

    def test_unfinished_temporary_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            temporary = root / "09_job_inbox/incoming/unfinished.json.tmp"
            temporary.write_text('{"schema_version": 1', encoding="utf-8")
            result = process_inbox(root)
            self.assertEqual(result["files_processed"], 0)
            self.assertEqual(result["files_rejected"], 0)
            self.assertTrue(temporary.exists())

    def test_malformed_final_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            malformed = root / "09_job_inbox/incoming/malformed.json"
            malformed.write_text('{"schema_version": 1', encoding="utf-8")
            result = process_inbox(root)
            self.assertEqual(result["status"], "partial_error")
            self.assertEqual(result["files_rejected"], 1)
            self.assertFalse(malformed.exists())
            self.assertTrue((root / "09_job_inbox/rejected/malformed.json").exists())
            self.assertTrue((root / "09_job_inbox/rejected/malformed.json.error.txt").exists())

    def test_second_sighting_does_not_rewrite_first_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            first = root / "09_job_inbox/incoming/first.json"; self.envelope(first, "2026-09-01")
            import_shortlist_file(root, first)
            record = next((root / "03_job_queue/records").iterdir())
            original = (record / "job_description.txt").read_text(encoding="utf-8")
            second = root / "09_job_inbox/incoming/second.json"
            self.envelope(second, "2026-09-02")
            data = read_json(second); data["jobs"][0]["description"] = "A changed online posting"
            write_json_atomic(second, data)
            result = import_shortlist_file(root, second)
            self.assertEqual(result["updated"], 1)
            self.assertEqual((record / "job_description.txt").read_text(encoding="utf-8"), original)

    def test_passed_job_reappears_after_21_days_and_never_stays_hidden(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); initialize(root)
            first = root / "09_job_inbox/incoming/first.json"; self.envelope(first, "2026-09-01")
            import_shortlist_file(root, first)
            source = next((root / "03_job_queue/new").glob("*.json")); job = read_json(source)
            job.update({"status": "passed", "reconsider_after": "2026-09-22"})
            passed = root / "03_job_queue/passed" / source.name; write_json_atomic(passed, job); source.unlink()
            early = root / "09_job_inbox/incoming/early.json"; self.envelope(early, "2026-09-21")
            self.assertEqual(import_shortlist_file(root, early)["reconsidered"], 0)
            later = root / "09_job_inbox/incoming/later.json"; self.envelope(later, "2026-09-22")
            self.assertEqual(import_shortlist_file(root, later)["reconsidered"], 1)
            reconsider = next((root / "03_job_queue/reconsider").glob("*.json")); job = read_json(reconsider)
            job["status"] = "never"; never = root / "03_job_queue/never" / reconsider.name; write_json_atomic(never, job); reconsider.unlink()
            again = root / "09_job_inbox/incoming/again.json"; self.envelope(again, "2026-10-30")
            self.assertEqual(import_shortlist_file(root, again)["ignored_never"], 1)
            self.assertTrue(never.exists())


if __name__ == "__main__": unittest.main()
