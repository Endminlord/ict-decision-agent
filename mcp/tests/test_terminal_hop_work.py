"""离线核对终点处只省去下一跳规划，保留当前跳结果和所有检索调用。"""
import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SEARCH = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools" / "cross-doc-demo.py"))["cross_doc_search"]
G = SEARCH.__globals__
QUERY = "企业申报需要提交哪些材料"
TITLE = ("制造业高质量发展企业申报管理办法", "技术改造企业资助资金实施细则", "智能工厂企业认定管理办法")


def hit(h):
    return {"_id": f"chunk{h}", "_score": 0.95, "_source": {
        "content": f"申报材料依据《{TITLE[h]}》。", "title": f"文件{h}",
        "doc_id": f"doc{h}", "chunk_id": f"source{h}", "char_offset": 10 * h}}


class TerminalHopWorkTests(unittest.TestCase):
    def run_case(self, hops, rejected=False, no_refs=False):
        groups = [[hit(0), hit(0)], [hit(0), hit(1)], [hit(1), hit(2)]]
        if no_refs:
            groups[0][0]["_source"]["content"] = "本文件没有引述其他政策。"
        retrieve = Mock(side_effect=groups)
        extract = Mock(wraps=G["extract"])
        plan = Mock(wraps=G["_next_hop_query"])
        with patch.dict(G, {"hybrid_search": retrieve, "extract": extract, "_next_hop_query": plan,
                            "idf_lexical_coverage": lambda *a, **k: 1.0,
                            "keyword_grounded": lambda *a, **k: True,
                            "evidence_insufficient": lambda *a, **k: rejected}):
            result = SEARCH(QUERY, hops=hops, use_graph=False, use_rerank=False)
        queries = [c.args[0] for c in retrieve.call_args_list]
        return result, queries, extract.call_count, plan.call_count

    def test_terminal_hop_retains_all_rings_without_planning_an_unused_query(self):
        for hops in (1, 2, 3):
            with self.subTest(hops=hops):
                result, queries, extracts, plans = self.run_case(hops)
                self.assertEqual(queries, [QUERY, *TITLE[:hops-1]])
                self.assertEqual((extracts, plans), (hops-1, hops-1))
                self.assertEqual([(r["hop"], r["chunk_id"], r["corpus_chunk_id"], r["char_offset"])
                                  for r in result["rings"]],
                                 [(i+1, f"chunk{i}", f"source{i}", i*10) for i in range(hops)])

    def test_gate_still_stops_rejected_first_hop(self):
        result, queries, _, plans = self.run_case(3, rejected=True)
        self.assertTrue(result["insufficient"])
        self.assertEqual((queries, plans), ([QUERY], 0))

    def test_missing_reference_leaves_query_at_first_hop(self):
        result, queries, _, plans = self.run_case(3, no_refs=True)
        self.assertFalse(result["insufficient"])
        self.assertEqual((queries, plans), ([QUERY], 1))

    def test_single_ring_api_preserves_default_entity_result(self):
        with patch.dict(G, {"idf_lexical_coverage": lambda *a, **k: 0.5,
                            "keyword_grounded": lambda *a, **k: True}):
            ring, entities = G["_build_es_ring"](QUERY, hit(0), 1, "fixture")
            terminal, omitted = G["_build_es_ring"](QUERY, hit(0), 1, "fixture", collect_entities=False)
        self.assertIn(TITLE[0], entities["doc_names"])
        self.assertIsNone(omitted)
        self.assertEqual(terminal, ring)


if __name__ == "__main__":
    unittest.main()
