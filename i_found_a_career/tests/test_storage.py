import json
import tempfile
import unittest
from pathlib import Path

from i_found_a_career.storage import make_job_id, slug, write_json_atomic


class StorageTests(unittest.TestCase):
    def test_slug_is_windows_safe(self):
        self.assertEqual(slug("Senior BI Analyst / Tableau"), "Senior_BI_Analyst_Tableau")

    def test_job_id_is_stable(self):
        first = make_job_id("Acme", "Data Analyst", "123", "https://example.test/job/123")
        second = make_job_id("ACME", "Data Analyst", "123", "https://example.test/job/123")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 12)

    def test_atomic_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "record.json"
            write_json_atomic(path, {"status": "new"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"status": "new"})
            self.assertFalse(path.with_suffix(".json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
