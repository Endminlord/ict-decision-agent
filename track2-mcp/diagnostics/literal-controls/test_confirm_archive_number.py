import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
import confirm_archive_number as tool


class ArchiveNumbersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tool.ARCHIVE.open(encoding="utf-8") as source:
            cls.rows = [json.loads(line) for line in source if line.strip()]
        cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
        cls.controls = { (r["present"], r["absent"]) for r in cases["cases"] if r["id"].startswith("number") }
        cls.titles = {r["present"] for r in cases["cases"] if r["id"].startswith("title")}

    def test_preexisting_number_controls(self):
        self.assertEqual(len(self.controls), 5)
        for pos, neg in self.controls:
            with self.subTest(q=pos):
                r = tool.confirm(pos, self.rows)
                self.assertGreater(r["metadata_rows"], 0)
                if pos == "工信厅联企业函〔2022〕208号":
                    self.assertEqual(r["status"], "metadata_only")
                else:
                    self.assertTrue(r["sources"])
                self.assertEqual(tool.confirm(neg, self.rows)["status"], "not_in_archive_metadata")

    def test_titles_not_document_numbers(self):
        for q in self.titles:
            self.assertEqual(tool.confirm(q, self.rows)["status"], "unsupported_number_format")

    def test_duplicate_assignment_keeps_both_source_urls(self):
        r = tool.confirm("农办经〔2018〕3号", self.rows)
        self.assertEqual(r["status"], "multiple_source_rows")
        self.assertEqual(len({s["url"] for s in r["sources"]}), 2)

    def test_reference_only_never_becomes_an_issuance(self):
        q = "财税〔2018〕38号"
        row = {"pcode": q, "url": "https://www.gov.cn/abc", "title": "测试文件", "text": "测试文件\n本文件参照" + q + "执行。"}
        self.assertEqual(tool.confirm(q,[row])["status"], "metadata_only")
        row.update(pcode="财税〔2018〕39号", text=row["title"]+"\n"+q)
        self.assertEqual(tool.confirm(q,[row])["status"], "not_in_archive_metadata")

    def test_header_must_not_stop_in_middle_of_line(self):
        q = "财税〔2018〕38号"
        row = {"pcode":q, "url":"https://www.gov.cn/abc", "title":"测试文件"}
        prefix = "测试文件\n"
        row["text"] = prefix + " " * (4096 - len(prefix) - len(q)) + q + "只是引用"
        self.assertEqual(tool.confirm(q,[row])["status"], "metadata_only")

    def test_no_lossy_normalization_or_wrong_origin(self):
        q = "财税〔2018〕38号"
        row = {"pcode":q, "url":"https://example.org/abc", "title":"通知", "text":"通知\n"+q}
        self.assertEqual(tool.confirm(q,[row])["status"], "metadata_only")
        self.assertEqual(tool.confirm(q.replace("〔","[").replace("〕","]"), self.rows)["status"], "unsupported_number_format")
        self.assertEqual(tool.confirm("税〔2018〕38号", self.rows)["status"], "not_in_archive_metadata")

    def test_positive_spans_match_archived_text(self):
        for present, _absent in self.controls:
            for s in tool.confirm(present,self.rows)["sources"]:
                matching = [r for r in self.rows if (r["title"],r["url"]) == (s["title"],s["url"])]
                start,end = s["archive_span"]
                self.assertTrue(any(r["text"][start:end] == present for r in matching))


if __name__ == "__main__":
    unittest.main()
