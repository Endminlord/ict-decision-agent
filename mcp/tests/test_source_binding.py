"""Source binding at the MCP boundary. Offline fixtures, no live retrieval."""
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "track2-mcp" / "src"))
from ict_track2_mcp.lookup import FastQuoteVerifier
S = runpy.run_path(str(ROOT / "mcp" / "retrieval-mcp-server.py"))
verify = S["_verify_ring_with_track2"]
enrich = S["_enrich_graph_ring_content"]
QUOTE = "示范工厂申报材料的每个场景描述控制在三千字以内，可配图说明。"
OTHER = "档案室工作人员已将本年度运行记录按月整理并放入对应柜子。"


class SourceBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "tiny.jsonl"
        self.rows = [dict(chunk_id=f"{doc}-0000", doc_id=doc, char_offset=off,
                          text=body, date="2022-10-01", title=doc, source="public-test")
                     for doc, off, body in [("A", 10, QUOTE), ("B", 20, OTHER),
                                            ("C", 30, QUOTE), ("R", 40, OTHER+OTHER)]]
        path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in self.rows)+"\n", encoding="utf8")
        self.v = FastQuoteVerifier(str(path), warmup=False)
        self.addCleanup(self.v.close)

    def candidate(self, i, **overrides):
        r = self.rows[i]
        return dict(dict(chunk_id="es-row",corpus_chunk_id=r["chunk_id"],
                         doc_id=r["doc_id"], content=r["text"], char_offset=r["char_offset"],
                         date=r["date"], title=r["title"], via="hybrid"), **overrides)

    def result(self, i, **overrides):
        return verify(self.candidate(i, **overrides), self.v)["quote_verification"]

    def test_bound_positive_has_original_position(self):
        r=self.result(0)
        self.assertTrue(r["verified"]); self.assertTrue(r["source_bound"])
        lo,hi=r["anchor_span"]; self.assertEqual(QUOTE[lo:hi],r["anchor"])
        self.assertEqual((r["doc_id"],r["char_offset"]),("A",10))

    def test_global_hit_in_other_doc_is_not_bound(self):
        r=self.result(1,content=QUOTE)
        self.assertFalse(r["verified"]); self.assertFalse(r["source_bound"])
        self.assertIsNone(r["corpus_chunk_id"])

    def test_explicit_second_duplicate_resolves_its_own_block(self):
        with patch.object(self.v, "verify_quote", wraps=self.v.verify_quote) as spy:
            r=self.result(2)
        self.assertTrue(r["verified"]); self.assertEqual(r["doc_id"],"C")
        self.assertEqual(spy.call_count,1)

    def test_conflicting_doc_id_fails(self):
        self.assertEqual(self.result(0,doc_id="B")["reason"],"document_mismatch")

    def test_wrong_block_offset_fails(self):
        self.assertEqual(self.result(0,char_offset=11)["reason"],"offset_mismatch")

    def test_wrong_date_or_unavailable_edition_fails(self):
        self.assertEqual(self.result(0,date="2023-10-01")["reason"],"date_mismatch")
        self.assertEqual(self.result(0,version="v2")["reason"],"version_unconfirmed")

    def test_missing_source_never_guessed_from_anchor(self):
        r=self.result(0,corpus_chunk_id=None,doc_id=None,char_offset=None)
        self.assertEqual(r["reason"],"source_unconfirmed")
        self.assertIsNone(r["doc_id"])

    def test_unbound_es_cannot_pick_same_text_from_other_document(self):
        r=self.result(1,content=QUOTE,corpus_chunk_id=None)
        self.assertFalse(r["verified"])

    def test_unbound_es_can_use_consistent_full_text_doc_and_offset(self):
        # Check against the actual Track2 top hit instead of assuming presentation order.
        anchor=S["_quote_anchor"](QUOTE)
        first=self.v.verify_quote(anchor,max_hits=1)["hits"][0]
        i=0 if first["doc_id"]=="A" else 2
        self.assertTrue(self.result(i,corpus_chunk_id=None)["verified"])

    def test_repeated_lead_can_use_a_later_unique_sentence(self):
        unique = "本段另行说明本年度申报工作所需的支持材料和提交时间。"
        body = OTHER + OTHER + unique
        path = self._single_record(body)
        with FastQuoteVerifier(str(path), warmup=False) as verifier:
            ring = verify(self.candidate(1,content=body),verifier)
        q = ring["quote_verification"]
        self.assertTrue(q["verified"])
        self.assertEqual(q["anchor"],unique[:-1])
        self.assertEqual(q["anchor_span"][0],len(OTHER)*2)

    def check_trace_anchor(self, body, expected):
        tool = S["retrieval_trace_source"]
        trace = getattr(tool, "fn", tool)
        with FastQuoteVerifier(str(self._single_record(body)), warmup=False) as verifier:
            with (
                patch.dict(trace.__globals__, {"_get_verifier": lambda: verifier}),
                patch.object(S["core"], "http_get_json", side_effect=AssertionError("offline")) as http,
            ):
                result = trace("B-0000")
            http.assert_not_called()
        self.assertEqual(result["backend"], "track2_fast_lookup")
        q = result["quote_verification"]
        self.assertTrue(q["verified"])
        self.assertEqual((q["doc_id"], q["corpus_chunk_id"], q["char_offset"]), ("B", "B-0000", 20))
        self.assertEqual(q["anchor"], expected)
        start = body.index(expected)
        self.assertEqual(q["anchor_span"], [start, start + len(expected)])

    def test_trace_preserves_lowercase_n_inside_words(self):
        line = "Manufacturing quality checks are due by Friday."
        self.check_trace_anchor(line, line)

    def test_trace_selects_a_line_below_a_short_heading(self):
        line = "Please keep all public records for thirty days."
        for separator in ("\n", "\r\n", "\r", "\\", "。", "；", "“"):
            with self.subTest(separator=separator):
                self.check_trace_anchor("HEADER" + separator + line, line)

    def test_repeated_anchor_is_not_an_exact_location(self):
        self.assertEqual(self.result(3)["reason"],"anchor_location_unconfirmed")

    def test_enrich_must_not_replace_conflicting_graph_metadata(self):
        ring=self.candidate(0, via="graph",chunk_id="A-0000",doc_id="B",
                            content="",evidence=QUOTE,char_offset=4)
        enrich(ring,self.v)
        self.assertEqual(ring["content"],"")
        self.assertFalse(verify(ring,self.v)["quote_verification"]["verified"])

    def test_graph_trigger_is_not_block_offset(self):
        ring=self.candidate(0,via="graph",chunk_id="A-0000",content="",evidence=QUOTE,char_offset=4)
        enrich(ring,self.v)
        self.assertEqual((ring["graph_trigger_offset"],ring["char_offset"]),(4,10))
        self.assertTrue(verify(ring,self.v)["quote_verification"]["verified"])

    def test_failed_graph_evidence_not_silently_truncated_to_valid_prefix(self):
        ring=self.candidate(0,via="graph",chunk_id="A-0000",content="",evidence=QUOTE+"错误结尾",char_offset=4)
        self.assertFalse(verify(ring,self.v)["quote_verification"]["verified"])

    def test_explicit_graph_chunk_alias_conflict(self):
        r=self.result(0,via="graph",chunk_id="B-0000",evidence=QUOTE,char_offset=4)
        self.assertEqual(r["reason"],"chunk_mismatch")

    def test_track2_risk_verdict_preserved(self):
        report=dict(self.v.verify_quote(S["_quote_anchor"](QUOTE),max_hits=1),
                    verified=False,partial=True,risk_flags=["dropped_qualifier"])
        with patch.object(self.v,"verify_quote",return_value=report):
            r=self.result(0)
        self.assertTrue(r["source_bound"]); self.assertFalse(r["verified"])
        self.assertEqual(r["risk_flags"],["dropped_qualifier"])

    def test_missing_verifier_does_not_inherit_prior_verdict(self):
        ring=self.candidate(0); verify(ring,self.v)
        self.assertTrue(ring["quote_verification"]["verified"])
        r=verify(ring,None)["quote_verification"]
        self.assertFalse(r["available"]); self.assertFalse(r["verified"])

    def test_lookup_exception_is_degraded_not_verified(self):
        with patch.object(self.v,"lookup_dict",side_effect=RuntimeError("simulated")):
            r=self.result(0)
        self.assertFalse(r["verified"]);self.assertEqual(r["reason"],"verification_error")


    def es_ring(self, src, es_id="opaque-index-id"):
        core=S["core"]
        with patch.object(core,"idf_lexical_coverage",return_value=1), patch.object(core,"keyword_grounded",return_value=True):
            return core._build_es_ring("材料",{"_source":src,"_id":es_id,"_score":0.9},1,"fixture",200)[0]

    def test_actual_importer_shape_preserves_chunk_key(self):
        to_doc=runpy.run_path(str(ROOT/"tools"/"import-corpus.py"))["to_doc"]
        r=verify(self.es_ring(to_doc(self.rows[2])), self.v)
        self.assertTrue(r["quote_verification"]["verified"])
        self.assertEqual((r["chunk_id"],r["corpus_chunk_id"],r["doc_id"]),
                         ("opaque-index-id","C-0000","C"))

    def test_legacy_es_filename_full_text_unique_without_corpus_key(self):
        src=dict(path_or_url="B.txt",title="B",date="2022-10-01",content=OTHER)
        # R contains duplicates of this anchor; ambiguous top hits cannot identify the source.
        self.assertFalse(verify(self.es_ring(src),self.v)["quote_verification"]["verified"])
        unique="这条独立存档的办事条件只在此文件中出现并且可以逐字查验。"
        self.v=FastQuoteVerifier(str(self._single_record(unique)),warmup=False)
        self.addCleanup(self.v.close)
        r=verify(self.es_ring(dict(src,content=unique)),self.v)
        self.assertTrue(r["quote_verification"]["verified"])
        self.assertEqual(r["quote_verification"]["doc_id"],"B")

    def _single_record(self, body):
        p=Path(self.tmp.name)/"unique.jsonl"
        p.write_text(json.dumps(dict(self.rows[1],text=body),ensure_ascii=False)+"\n",encoding="utf8")
        return p

    def test_conflicting_top_level_and_metadata_identifiers_fail(self):
        src=dict(path_or_url="A.txt",title="A",date="2022-10-01",content=QUOTE,
                 corpus_chunk_id="A-0000",metadata={"chunk_id":"C-0000"})
        r=verify(self.es_ring(src),self.v)
        self.assertFalse(r["quote_verification"]["verified"])

    def test_wrong_filename_does_not_override_right_chunk(self):
        r=self.result(0,path_or_url="B.txt")
        self.assertEqual(r["reason"],"document_mismatch")

    def test_public_source_ingestion_to_mcp(self):
        import_record=runpy.run_path(str(ROOT/"tools"/"import-corpus.py"))["to_doc"]
        with (ROOT/"ict-corpus-manufacturing-real"/"chunks.jsonl").open(encoding="utf8") as f:
            row=next(r for line in f if (r:=json.loads(line)).get("chunk_id")=="e60f3d73d68d2781-0000")
        p=Path(self.tmp.name)/"public.jsonl"
        p.write_text(json.dumps(row,ensure_ascii=False)+"\n",encoding="utf8")
        with FastQuoteVerifier(str(p),warmup=False) as verifier:
            ring=verify(self.es_ring(import_record(row)),verifier)
        self.assertTrue(ring["quote_verification"]["verified"])
        self.assertEqual(ring["doc_id"],row["doc_id"])
        lo,hi=ring["quote_verification"]["anchor_span"]
        self.assertEqual(row["text"][lo:hi],ring["quote_verification"]["anchor"])


    def test_global_risk_aggregation_cannot_clear_bound_local_context(self):
        # A global pass must not mask an omitted restriction in the chosen file.
        anchor = "企业申报材料中的每项技术指标都应记录对应测量时间"
        text = "除特殊情况外，" + anchor + "。"
        path = self._single_record(text)
        with FastQuoteVerifier(str(path), warmup=False) as verifier:
            mocked = {"verified": True, "verbatim": True, "partial": False, "hit_count": 1,
                      "risk_flags": [], "hits": [{"chunk_id":"other", "doc_id":"other"}]}
            ring = self.candidate(1, via="graph", chunk_id="B-0000", evidence=anchor,
                                  char_offset=text.index(anchor),content=text)
            with patch.object(verifier, "verify_quote", return_value=mocked):
                q = verify(ring, verifier)["quote_verification"]
        self.assertTrue(q["source_bound"])
        self.assertFalse(q["verified"])
        self.assertIn("dropped_qualifier", q["risk_flags"])

    def test_invalid_bound_span_is_reported(self):
        with self.assertRaises(ValueError):
            self.v.verify_span("原文", 2, 4)

if __name__=="__main__":
    unittest.main()
