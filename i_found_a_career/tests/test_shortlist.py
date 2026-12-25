import unittest

from i_found_a_career.shortlist_parser import parse_shortlist


class ShortlistParserTests(unittest.TestCase):
    def test_parses_two_labeled_jobs(self):
        jobs = parse_shortlist("""
Company: Kelly
Title: Lead BI Analyst
Location: Riverton
Pay: $98/hour
URL: https://example.test/kelly
Description: BI architecture and testing.

Company: CeDent
Title: Senior Data Analyst
Location: Remote
Rate: $40-$60/hour
Description: Data QA and SQL.
""")
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["title"], "Lead BI Analyst")
        self.assertEqual(jobs[0]["compensation"], "$98/hour")
        self.assertEqual(jobs[1]["company"], "CeDent")

