"""Offline controls for the CLI's filtered batch, including duplicate JSONL rows."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def row(name, confidence="medium", predicate="cites", *, marked=True):
    r = {"subject": "文", "predicate": predicate, "object": name,
         "confidence": confidence, "provenance": {"chunk_id": "shared", "evidence": "引用"}}
    if marked:
        r["review_status"] = "pending"
    return r


class BatchReviewScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.p = base / "in.jsonl"
        self.out = [base / (k + ".jsonl") for k in ("confirmed", "rejected", "defer")]
        self.rows = [
            row("甲" * 12), row("A", "low"), row("B", predicate="amends"),
            row("C", marked=False), row("C", marked=False), row("D", "low"),
        ]
        self.original = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.rows)
        self.p.write_text(self.original, encoding="utf-8")

    def review(self, *opts):
        cmd = [sys.executable, "-B", str(Path(__file__).with_name("review.py")),
               "--pending", str(self.p), "--confirmed", str(self.out[0]),
               "--rejected", str(self.out[1]), "--defer", str(self.out[2]),
               "--accept", "medium", "--reject", "low", *opts]
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(self.p.read_text(encoding="utf-8"), self.original)
        return result

    def outputs(self):
        return [[json.loads(s) for s in p.read_text(encoding="utf-8").splitlines()]
                for p in self.out]

    def test_predicate_confidence_sort_and_limit_choose_one_occurrence(self):
        result = self.review("--predicate", "cites", "--confidence", "medium",
                             "--sort", "suspicious", "--limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), [
            [dict(self.rows[3], review_status="confirmed")], [],
            self.rows[:3] + self.rows[4:],
        ])

    def test_sorting_a_limited_view_does_not_sort_the_remaining_input(self):
        result = self.review("--sort", "suspicious", "--limit", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), [
            [dict(self.rows[2], review_status="confirmed")],
            [dict(self.rows[1], review_status="rejected")], self.rows[:1] + self.rows[3:]
        ])

    def test_file_order_limit_keeps_both_unmarked_duplicates_in_remainder(self):
        result = self.review("--limit", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), [
            [dict(self.rows[0], review_status="confirmed")],
            [dict(self.rows[1], review_status="rejected")], self.rows[2:]
        ])

    def test_full_batch_matches_the_original_contract(self):
        result = self.review()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs(), [
            [dict(r, review_status="confirmed") for r in self.rows if r["confidence"] == "medium"],
            [dict(r, review_status="rejected") for r in self.rows if r["confidence"] == "low"], []
        ])

    def test_nonpositive_limit_fails_before_writing(self):
        for p in self.out:
            p.write_text("previous", encoding="utf-8")
        for n in ("0", "-1"):
            with self.subTest(limit=n):
                result = self.review("--limit", n)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--limit", result.stderr)
                self.assertTrue(all(p.read_text(encoding="utf-8") == "previous" for p in self.out))

    def test_empty_selection_preserves_previous_snapshots(self):
        self.out[2].write_text("previous", encoding="utf-8")
        result = self.review("--predicate", "unmatched")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.out[0].exists() or self.out[1].exists())
        self.assertEqual(self.out[2].read_text(encoding="utf-8"), "previous")
        self.assertIn("未写文件", result.stdout)


if __name__ == "__main__":
    unittest.main()
