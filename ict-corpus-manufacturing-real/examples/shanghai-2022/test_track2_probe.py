"""Regression: adding or withholding the local source changes real Track2 topic search results."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from track2_probe import CN_ID, SH_ID, probe


class TopicSearchTest(unittest.TestCase):
    def test_augmented_corpus(self):
        r = probe(True)
        self.assertEqual(set(r["retrieved"]), {CN_ID, SH_ID})
        self.assertEqual(r["matched_by"], r["topic"])
        self.assertEqual(r["indexed_chunks"], 2110)
        self.assertTrue(all(r["evidence_checks"].values()))

    def test_existing_archive(self):
        r = probe(False)
        self.assertEqual(r["retrieved"], [CN_ID])
        self.assertEqual(r["indexed_chunks"], 2109)
        self.assertTrue(r["evidence_checks"]["national_deadline"])
        self.assertFalse(r["evidence_checks"]["local_deadline"])
        self.assertEqual(r["status"], "incomplete")

    def test_topic_absent(self):
        r = probe(True, "ΩΩΩΩ")
        self.assertEqual(r["retrieved"], [])
        self.assertFalse(any(r["evidence_checks"].values()))


if __name__ == "__main__":
    unittest.main()
