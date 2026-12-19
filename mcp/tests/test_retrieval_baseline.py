"""离线验证回归契约、逐题配对和阶段降级。"""
import copy
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))
import retrieval_baseline as baseline

gate = runpy.run_path(str(TOOLS / "gate-wilcoxon.py"))
checks = runpy.run_path(str(TOOLS / "verify-retrieval.py"))
engine = runpy.run_path(str(TOOLS / "cross-doc-demo.py"))
search = engine["cross_doc_search"]


class FrozenTests(unittest.TestCase):
    def test_frozen_sizes_and_incidents(self):
        fixture = baseline.load_fixture()
        self.assertEqual({k: len(v) for k, v in fixture["layers"].items()},
                         dict(R=25, M=25, X=25, C=25, G=25, H=100, N=10))
        rows = fixture["bindings"]
        self.assertEqual(len(rows), 201)
        self.assertEqual(len({r["es"] for r in rows}), 196)
        self.assertEqual(sum(r["chunk"] != r["old_chunk"] for r in rows), 78)
        self.assertEqual(sum(r["chunk"] != r["old_chunk"] and r["old_verified"] for r in rows), 76)
        self.assertEqual(len(fixture["history"]), 8)

    def test_cannot_truncate_or_drop_one_row(self):
        cases = [{"q": "甲" * 40 + c} for c in "乙丙"]
        with self.assertRaises(ValueError):
            baseline.stamp_rows({"rows": [], "n": 2}, cases, "M")
        with self.assertRaises(ValueError):
            baseline.stamp_rows({"rows": [{"q": c["q"][:40]} for c in cases], "n": 2}, cases, "M")

    def test_pairing_only_all_identical_cases_and_versions(self):
        cases = baseline.load_fixture()["layers"]["R"]
        result = {"rows": [{"q": x["title"], "hit": True} for x in cases], "n": len(cases)}
        baseline.stamp_rows(result, cases, "R")
        cfg = {"entry": "core", "options": {"graph": True}, "fixture": baseline.FIXTURE_SHA,
               "retrieval": "hybrid", "index": "test", "sources": {
                   "es": {"test": {"uuid": "1", "seq": {"0": 1}, "count": 2}}, "embed": "m"}}
        report = {"R": result, "config": cfg, "valid": True}
        with tempfile.TemporaryDirectory() as base:
            a, b = Path(base) / "a", Path(base) / "b"
            a.write_text(json.dumps(report))

            def pair(change):
                obj = copy.deepcopy(report)
                change(obj)
                b.write_text(json.dumps(obj))
                return gate["_pairs_from_reports"](a, b, "R")

            self.assertEqual(len(pair(lambda d: d["R"]["rows"].reverse())), 25)
            for change in (
                lambda d: d["R"]["rows"].pop(),
                lambda d: d["R"]["rows"][1].update(d["R"]["rows"][0]),
                lambda d: d["R"]["rows"][0].update(q="错题"),
                lambda d: d["R"]["rows"][0].pop("hit"),
                lambda d: d["R"]["rows"][0].update(case_sha256="x"),
                lambda d: d["R"]["rows"][0].update(error="timeout"),
                lambda d: d["config"]["options"].update(graph=False),
                lambda d: d["config"]["sources"]["es"]["test"]["seq"].update({"0": 2}),
                lambda d: d.pop("valid"),
            ):
                with self.assertRaises(SystemExit):
                    pair(change)

    def test_verification_risk_loss_is_failure(self):
        case = dict(chunk="doc-0001", offset=12, risks=["dropped_qualifier"],
                    sha256=baseline.sha256(b"text"), old_verified=False)
        coords = dict(doc_id="doc", corpus_chunk_id="doc-0001", char_offset=12)
        ring = dict(path_or_url="doc.txt", content="text", **coords, quote_verification={
            **coords, "available": True, "hit_count": 2, "verified": True})
        self.assertEqual(checks["compare_binding"](case, ring), ["lost_risk", "unsafe_promotion"])


class ExecutionTests(unittest.TestCase):
    def test_partial_rerank_and_incomplete_graph_visible(self):
        graph = SimpleNamespace(DEFAULT_SOURCES=["a", "b"], _get_store=lambda: {
            "ok": True, "stats": {"sources_loaded": 1, "bad_lines": 0}},
            augment_rings=lambda q, rings, **kw: rings)
        batches = iter((False, True))
        rr = SimpleNamespace(score_rings=lambda rings, q: (rings, next(batches)))
        hits = iter(("a", "b"))
        def hybrid(*args, **kwargs):
            return [{"_id": next(hits), "_score": 0.9, "_source": {"content": "企业规范管理办法"}}]
        with patch.dict(search.__globals__, {"_get_graph_mod": lambda: graph,
                         "_get_rerank_mod": lambda: rr, "hybrid_search": hybrid,
                         "_next_hop_query": lambda *args: "下一跳", "evidence_insufficient": lambda *a, **k: False}):
            result = search("企业规范", use_graph=True, use_rerank=True)
        self.assertTrue(result["rerank_active"])
        trace = result["execution"]
        self.assertEqual(trace["rerank_batches"], [False, True])
        self.assertEqual(trace["status"], "degraded")
        self.assertEqual(set(trace["issues"]), {"graph_incomplete", "rerank_unavailable"})

    def test_error_timing_is_local_to_each_request(self):
        first = engine["SearchTrace"]()
        with self.assertRaises(TimeoutError):
            first.call("embed", lambda: (_ for _ in ()).throw(TimeoutError()))
        self.assertIn("embed", first.stage_ms)
        self.assertEqual(first.failed_stage, "embed")
        self.assertFalse(engine["SearchTrace"]().stage_ms)

    def test_es_empty_result_does_not_pass(self):
        fn = runpy.run_path(str(TOOLS / "eval-retrieval.py"))["eval_grounding"]
        stub = SimpleNamespace(knn=lambda *args: [], embed=lambda x: [])
        with patch.dict(fn.__globals__, {"sample_docs": lambda *a: [{"title": "x"}], "core": stub}):
            d = fn(1)
        self.assertFalse(d["valid"])
        self.assertEqual(d["failed_queries"], 1)
        self.assertIsNone(d["grounding_rate"])


if __name__ == "__main__":
    unittest.main()
