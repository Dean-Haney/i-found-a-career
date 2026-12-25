import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from i_found_a_career import usajobs
from tests import search_fixture
from i_found_a_career.inbox import SEARCH_PROFILE_STATUS, process_inbox

ITEM = {"MatchedObjectDescriptor": {   # synthetic record in the documented response shape
    "PositionTitle": "Program Analyst", "OrganizationName": "Test Agency", "PositionURI": "https://www.usajobs.gov/GetJob/ViewDetails/1",
    "QualificationSummary": "Analyze data.", "PositionRemuneration": [{"MinimumRange": "80000", "MaximumRange": "90000", "Description": "Per Year"}]}}


def fixture_settings():
    with tempfile.TemporaryDirectory() as folder:
        return search_fixture.install(Path(folder))


class UsaJobsTests(unittest.TestCase):
    def test_search_dedups_and_imports_without_touching_profile_status(self):
        def opener(request, timeout):
            self.assertEqual(request.get_header("Authorization-key"), "k")
            return io.BytesIO(json.dumps({"SearchResult": {"SearchResultItems": [ITEM]}}).encode())

        with mock.patch.dict(os.environ, {"USAJOBS_API_KEY": "k", "USAJOBS_EMAIL": "test@example.com"}):
            jobs = usajobs.search(opener=opener, settings=fixture_settings())
        self.assertEqual(len(jobs), 1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            usajobs.write_inbox_file(root, jobs)
            result = process_inbox(root)
            self.assertEqual((result["added"], result["files_rejected"]), (1, 0))
            self.assertFalse((root / SEARCH_PROFILE_STATUS).exists())

    def test_without_key_nothing_is_requested(self):
        with mock.patch.dict(os.environ, {"USAJOBS_API_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "USAJOBS_API_KEY"):
                usajobs.search(opener=lambda *a, **k: self.fail("requested"), settings=fixture_settings())


if __name__ == "__main__":
    unittest.main()
