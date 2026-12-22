"""Run with python3 -I -B path/to/test_replay.py."""
from datetime import date
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import unittest

HERE = Path(__file__).resolve().parent
spec = spec_from_file_location("deadline_demo", HERE / "replay.py")
demo = module_from_spec(spec)
spec.loader.exec_module(demo)


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.national = demo.national_evidence()

    def setUp(self):
        self.local = json.loads((HERE / "shanghai.json").read_text(encoding="utf-8"))
        self.when = date(2022, 10, 25)

    def result(self):
        return demo.replay(self.national, self.local, self.when)

    def test_two_sources_and_two_roles(self):
        r = self.result()
        self.assertEqual(r["status"], "after_local_date")
        self.assertEqual(r["national"]["deadline"], "2022-10-28")
        self.assertEqual(r["shanghai"]["applicant_date"], "2022-10-21")
        self.assertEqual(r["shanghai"]["recommender_date"], "2022-10-24")
        self.assertEqual(r["shanghai"]["refers_to"], r["national"]["doc_no"])

    def test_national_alone(self):
        self.local = None
        self.assertEqual(self.result()["status"], "insufficient_evidence")

    def test_national_quote_misattributed(self):
        self.local["excerpts"]["二（一）"] = self.national["quote"]
        self.assertEqual(self.result()["status"], "insufficient_evidence")

    def test_recommender_in_applicant_slot(self):
        self.local["excerpts"]["二（一）"] = self.local["excerpts"]["二（二）"]
        self.assertEqual(self.result()["status"], "insufficient_evidence")

    def test_unrelated_campaign(self):
        self.local["excerpts"]["引言"] = "关于另一年度活动"
        self.assertEqual(self.result()["status"], "insufficient_evidence")

    def test_swapped_url(self):
        self.local["source_url"] = self.national["source_url"]
        self.assertEqual(self.result()["status"], "insufficient_evidence")

    def test_query_date_changes_comparison(self):
        self.when = date(2022, 10, 20)
        self.assertEqual(self.result()["status"], "before_local_date")
        self.when = date(2022, 10, 21)
        self.assertEqual(self.result()["status"], "on_local_date")


if __name__ == "__main__":
    unittest.main()
