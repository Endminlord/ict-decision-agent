"""Offline regression for the public archive viewer. Run directly with python3 -I -B."""
import importlib.util
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("view", HERE / "source_view.py")
view = importlib.util.module_from_spec(spec)
spec.loader.exec_module(view)


def fixture(text="本市首批名单，仅适用于公开申报。", title="甲地办法", url="https://www.gov.cn/test/a.htm"):
    doc = dict(text=text, title=title, pub="2026.01.02", url=url)
    index = view.make_index([doc])
    doc_id = next(iter(index))
    chunk = dict(doc_id=doc_id, chunk_id=doc_id + "-0000", date="2026-01-02", title=title,
                 text=view.cleaner.clean_text(text), char_offset=0)
    return doc, chunk, index


class BoundSourceTests(unittest.TestCase):
    def test_distinct_raw_vs_clean_offsets(self):
        _, c, i = fixture("<p>甲地规定。</p>优惠到期。")
        c.update(text="优惠到期。", char_offset=view.cleaner.clean_text("<p>甲地规定。</p>优惠到期。").index("优惠到期。"))
        r = view.resolve(c, i, "到期")
        self.assertEqual(r["raw_span"], [12, 17])
        self.assertEqual(r["quote_span"], [14, 16])
        self.assertNotEqual(c["char_offset"], r["raw_span"][0])

    def test_other_document_not_used(self):
        a,ca,_ = fixture()
        b,cb,_ = fixture("另外一份通知原文", title="乙地办法", url="https://www.gov.cn/test/b.htm")
        r = view.resolve(cb, view.make_index([a,b]), ca["text"])
        self.assertEqual(r["source_url"], b["url"])
        self.assertIsNone(r["quote_span"])

    def test_document_collision(self):
        a,c,_ = fixture()
        r = view.resolve(c, view.make_index([a,dict(a,url="https://www.gov.cn/test/c.htm")]))
        self.assertEqual((r["status"], r["source_url"]), ("ambiguous_document", None))

    def test_metadata_mismatch(self):
        _,c,i = fixture()
        for change in (dict(date="2025-01-02"), dict(title="乙地办法"), dict(chunk_id="other-0000"), dict(doc_id="unknown")):
            self.assertIsNone(view.resolve({**c, **change},i)["source_url"])

    def test_coordinates_mismatch(self):
        doc,c,i = fixture()
        for offset in (1, -1, True, "0"):
            r = view.resolve(dict(c, char_offset=offset),i)
            self.assertEqual((r["source_url"],r["raw_span"]), (doc["url"],None))

    def test_repeated_overlapping_chunk_has_no_anchor(self):
        _,c,i = fixture("哈哈哈")
        self.assertIsNone(view.resolve(dict(c,text="哈哈"),i)["raw_span"])

    def test_repeated_quote_has_no_anchor(self):
        _,c,i = fixture("甲文甲文乙文")
        r = view.resolve(c,i,"甲文")
        self.assertEqual(r["status"], "exact_chunk")
        self.assertIsNone(r["quote_span"])

    def test_unsupported_catalog_origin(self):
        _,c,i = fixture(url="https://example.org/archive")
        self.assertIsNone(view.resolve(c,i)["source_url"])

    def test_archived_positive_and_negative(self):
        c = next(c for c in view.rows(HERE / "chunks.jsonl") if c["chunk_id"] == "e60f3d73d68d2781-0000")
        i = view.make_index(view.rows(HERE / "docs.jsonl"))
        q = "每个场景描述控制在3000字以内，可配图说明。"
        self.assertEqual(view.resolve(c,i,q)["quote_span"], [665,688])
        self.assertIsNone(view.resolve(c,i,q.replace("3000","5000"))["quote_span"])


if __name__ == "__main__":
    unittest.main()
