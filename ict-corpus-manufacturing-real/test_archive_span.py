"""Offline controls for opt-in raw-source alignment. Run: python3 -I -B this_file."""
import importlib.util
from pathlib import Path
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("archive_span", HERE / "archive_span.py")
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


def fixture(raw, block=None, offset=0, title="甲地办法"):
    row = dict(text=raw, title=title, pub="2026.01.02", url="https://www.gov.cn/test/a.htm")
    idx = a.view.make_index([row]); did, = idx
    c = dict(doc_id=did, chunk_id=did + "-0000", date="2026-01-02", title=title,
             text=block if block is not None else idx[did][0][2], char_offset=offset)
    return c, idx


class TestArchiveSpan(unittest.TestCase):
    def test_alignment_and_exact_quote_are_distinct(self):
        raw = "  😀甲  乙\u200b文。丙\n\n丁。 "
        c, i = fixture(raw)
        r = a.align(c, i, "文。丙")
        self.assertEqual(r["status"], "document_only_no_unique_raw_span")
        self.assertIsNone(r["raw_span"])
        self.assertEqual(r["clean_aligned_raw_span"], [2, 15]); lo, hi = r["clean_aligned_raw_span"]
        self.assertNotEqual(raw[lo:hi], c["text"])
        self.assertEqual(a.view.cleaner.clean_text(raw[lo:hi]), c["text"])
        self.assertEqual(r["quote_span"], [8, 11]); self.assertEqual(raw[8:11], "文。丙")
        self.assertIsNone(a.align(c, i, "甲 乙")["quote_span"])
        self.assertIsNone(a.align(c, i, "乙文")["quote_span"])

    def test_existing_exact_outputs_are_identical(self):
        c, i = fixture("甲。乙。")
        for q in (None, "乙。", "丁。", ""):
            self.assertEqual(a.align(c, i, q), a.view.resolve(c, i, q))

    def test_wrong_doc_offset_mismatch_or_collision(self):
        c, i = fixture("甲  乙丙。")
        for mod in (dict(char_offset=3), dict(doc_id="other"), dict(title="其他"), dict(chunk_id="other")):
            self.assertIsNone(a.align(dict(c, **mod), i, "乙丙").get("quote_span"))
        did = c["doc_id"]; i[did].append(i[did][0]); self.assertEqual(a.align(c, i, "乙丙")["status"], "ambiguous_document")

    def test_ambiguous_raw_or_clean_block(self):
        c, i = fixture("哈哈哈", "哈哈")
        self.assertEqual(a.align(c, i, "哈哈")["alignment_status"], "ambiguous_block")
        c, i = fixture("甲  乙甲  乙", "甲 乙")
        self.assertEqual(a.align(c, i, "甲")["alignment_status"], "ambiguous_block")

    def test_changed_nonspace_characters_elsewhere(self):
        c, i = fixture("甲 <p>前</p>文  乙丙。", "前 文 乙丙。", 2)
        r = a.align(c, i, "乙丙"); self.assertEqual(r["alignment_status"], "document_content_changed")
        self.assertIsNone(r["clean_aligned_raw_span"]); self.assertIsNone(r["quote_span"])

    def test_quote_only_raw_occurrence_is_elsewhere(self):
        c, i = fixture("甲  乙；甲 乙。", "甲 乙；")
        self.assertIsNone(a.align(c, i, "甲 乙")["quote_span"])

    def test_quote_must_be_unique_literal(self):
        c, i = fixture("甲一  甲一二")
        for q in ("甲一", "甲 一", "甲三", "", " ", " 甲"):
            self.assertIsNone(a.align(c, i, q)["quote_span"])

    def test_whitespace_edge_has_no_block_alignment_but_literal_quote_can_bind(self):
        c, i = fixture("甲   乙  丙丁。", " 乙 丙丁。", 1)
        r = a.align(c, i, "丙丁。")
        self.assertIsNone(r["clean_aligned_raw_span"]); self.assertEqual(r["alignment_status"], "whitespace_boundary")
        self.assertEqual(r["quote_span"], [7, 10])

    def test_quote_only_from_other_official_doc_fails(self):
        c, i = fixture("甲地  不收费用。")
        _, extra = fixture("乙地收取费用。", title="乙地办法")
        r = a.align(c, {**i, **extra}, "乙地收取费用。")
        self.assertIsNone(r["quote_span"])

    def test_empty_or_whitespace_only_inputs(self):
        c, i = fixture("甲\t\t乙", " ", 1)
        for q in (None, "", " ", "\t", "\u200b"):
            r = a.align(c, i, q)
            self.assertIsNone(r["clean_aligned_raw_span"])
            self.assertIsNone(r.get("quote_span"))
        self.assertEqual(a.align(dict(c,text=""), i, "乙")["status"], "document_only_clean_mismatch")

    def test_rank_must_be_real_material_character(self):
        for pos in (-1, 0, 2, 4):
            self.assertIsNone(a.raw_at_clean_position(pos, [1, 3], [2, 5]))
        self.assertIsNone(a.raw_at_clean_position(3, [1, 3], [2]))
        self.assertEqual(a.raw_at_clean_position(3, [1, 3], [2, 5]), 5)

    def test_overlapping_ambiguous_quote(self):
        c, i = fixture("前  缀哈哈哈中。")
        self.assertIsNone(a.align(c, i, "哈哈")["quote_span"])

    def test_frozen_policy_example(self):
        idx = a.view.make_index(a.view.rows(HERE / "docs.jsonl"))
        c = next(c for c in a.view.rows(HERE / "chunks.jsonl") if c["chunk_id"] == "e60f3d73d68d2781-0001")
        q = "申报主体应通过智能制造数据资源公共服务平台进行线上申报"
        r = a.align(c, idx, q); row = idx[c["doc_id"]][0][0]
        lo, hi = r["quote_span"]; self.assertEqual(row["text"][lo:hi], q)
        self.assertIsNone(a.align(c, idx, q.replace("线上", "线下"))["quote_span"])


if __name__ == "__main__":
    unittest.main()
