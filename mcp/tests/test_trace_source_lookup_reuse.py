"""Single-read trace_source regression; real offline verifier, no ES/model calls."""
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "track2-mcp" / "src"))
from ict_track2_mcp.lookup import FastQuoteVerifier

SERVER = runpy.run_path(str(ROOT / "mcp" / "retrieval-mcp-server.py"))
TOOL = SERVER["retrieval_trace_source"]
TRACE = getattr(TOOL, "fn", TOOL)
TEXT = "材料归档人员按月份整理记录，并在对应目录中注明记录来源和保管位置。"


class TraceSourceLookupReuse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "chunks.jsonl"
        self.row = dict(chunk_id="A-0000", doc_id="A", char_offset=0, text=TEXT,
                        date="2024-01-01", title="材料归档", source="fixture")
        path.write_text(json.dumps(self.row, ensure_ascii=False) + "\n", encoding="utf-8")
        self.v = FastQuoteVerifier(str(path), warmup=False)
        self.addCleanup(self.v.close)
        replace = patch.dict(TRACE.__globals__, {"_get_verifier": lambda: self.v})
        replace.start()
        self.addCleanup(replace.stop)

    def test_same_call_only_and_full_verification(self):
        with patch.object(self.v, "lookup_dict", wraps=self.v.lookup_dict) as reads, \
             patch.object(self.v, "verify_quote", wraps=self.v.verify_quote) as global_checks, \
             patch.object(self.v, "verify_span", wraps=self.v.verify_span) as local_checks, \
             patch.object(SERVER["core"], "http_get_json", side_effect=AssertionError("unexpected ES")) as es:
            for _ in range(2):
                result = TRACE(self.row["chunk_id"])
                verdict = result["quote_verification"]
                self.assertEqual(result["content"], TEXT)
                self.assertTrue(verdict["source_bound"] and verdict["verified"], verdict)
                lo, hi = verdict["anchor_span"]
                self.assertEqual(TEXT[lo:hi], verdict["anchor"])
            self.assertEqual((reads.call_count, global_checks.call_count, local_checks.call_count), (2, 2, 2))
            es.assert_not_called()

    def test_bound_risk_is_still_enforced(self):
        with patch.object(self.v, "verify_span", return_value={
                "verified": False, "partial": True, "risk_flags": ["dropped_qualifier"]}), \
             patch.object(SERVER["core"], "http_get_json", side_effect=AssertionError("unexpected ES")) as es:
            verdict = TRACE(self.row["chunk_id"])["quote_verification"]
            self.assertTrue(verdict["source_bound"] and verdict["partial"])
            self.assertFalse(verdict["verified"])
            self.assertIn("dropped_qualifier", verdict["risk_flags"])
            es.assert_not_called()

    def test_es_fallback_still_looks_up_independent_block(self):
        src = dict(corpus_chunk_id="A-0000", doc_id="A", char_offset=0, content=TEXT,
                   title=self.row["title"], date=self.row["date"])
        with patch.object(self.v, "lookup_dict", wraps=self.v.lookup_dict) as reads, \
             patch.object(SERVER["core"], "http_get_json", return_value={"found": True, "_source": src}) as es:
            verdict = TRACE("opaque-es-id")["quote_verification"]
            self.assertTrue(verdict["source_bound"] and verdict["verified"], verdict)
            self.assertEqual([c.args[0] for c in reads.call_args_list], ["opaque-es-id", "A-0000"])
            es.assert_called_once()


if __name__ == "__main__":
    unittest.main()
