"""Offline return-shape checks: file counts, verifier coverage and ES status."""
import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SERVER = Path(__file__).resolve().parents[1] / "retrieval-mcp-server.py"
ENTRY = runpy.run_path(str(SERVER))["retrieval_corpus_stats"]
stats = getattr(ENTRY, "fn", ENTRY)


class CorpusStatsScopeTests(unittest.TestCase):
    def scoped_stats(self, files, verifier_chunks, include_services=False):
        verifier = Mock()
        verifier.stats.return_value = {"backend": "memory", "chunks": verifier_chunks}
        counts = lambda key, *_: files.get(key, (None, "missing"))
        no_remote = Mock(side_effect=OSError("offline fixture"))
        g = stats.__globals__
        with patch.dict(g, {"_get_corpus_file_count": counts, "_get_verifier": lambda: verifier}), \
             patch.object(g["core"], "http_get_json", no_remote), \
             patch.dict(g["os"].environ, {"GRAPH_BOOST": "off"}):
            result = stats(include_services=include_services)
        if not include_services:
            no_remote.assert_not_called()
        return result

    def test_missing_file_reports_only_verifier_coverage(self):
        result = self.scoped_stats({}, 7)
        self.assertEqual(result["stats_source"]["chunks"], "missing")
        self.assertEqual(result["total_chunks"], result["track2_verifier"]["chunks"])
        self.assertEqual(result["total_chunks"], 7)
        self.assertNotIn("indexed_docs", result)
        self.assertNotIn("cleaned_docs", result)

    def test_available_file_count_takes_precedence_including_zero(self):
        result = self.scoped_stats({"chunks": (0, "manifest")}, 7)
        self.assertEqual(result["total_chunks"], 0)
        self.assertEqual(result["stats_source"]["chunks"], "manifest")

    def test_failed_index_count_is_null_not_zero(self):
        result = self.scoped_stats({}, 0, include_services=True)
        self.assertIsNone(result["indexed_docs"])
        self.assertIn("es_error", result)
        self.assertNotIn("total_chunks", result)


if __name__ == "__main__":
    unittest.main()
