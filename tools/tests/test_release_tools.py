"""Offline release-tool regressions. No index or model service is contacted."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from check_demo_result import REFUSALS, check

ROOT = Path(__file__).resolve().parents[2]
Q = "哪份通知规定了申请条件？"
END = "⚠ 证据不足：库内语料未覆盖该主题，不做推断（C4/C5 拦截）。"


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        self.log, self.result = self.work / "out.log", self.work / "result.json"

    def emit(self, *, ids=("chunk1",), query=Q, title="公开测试资料"):
        obj = {"query": query, "hops": [{"hop": 1, "hits": [{"chunk_id": x, "title": title} for x in ids]}]}
        self.result.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        self.log.write_text(f"出处标题可含拒答或证据不足\n已写入 {self.result}\n", encoding="utf-8")

    def verdict(self, expected, rc=0):
        return check(expected, Q, rc, self.log, self.result)[0]

    def test_one_good_source_allowed(self):
        self.emit()
        self.assertTrue(self.verdict("answer"))

    def test_wrong_verdict_positive(self):
        self.emit()
        self.assertFalse(self.verdict("refuse"))

    def test_wrong_verdict_refusal(self):
        self.log.write_text(END, encoding="utf-8")
        self.assertFalse(self.verdict("answer"))

    def test_expected_terminal_refusals(self):
        for text in REFUSALS:
            with self.subTest(text=text):
                self.log.write_text(f"问题：{Q}\n{text}\n", encoding="utf-8")
                self.assertTrue(self.verdict("refuse"))

    def test_failure_even_with_output(self):
        self.emit()
        self.assertFalse(self.verdict("answer", rc=1))
        self.log.write_text(END, encoding="utf-8")
        self.assertFalse(self.verdict("refuse", rc=2))

    def test_empty_or_partial_trace(self):
        for text in ("", "最高分 0.99", "标题：证据不足", "故障，abstain", END + "\nTraceback"):
            self.log.write_text(text, encoding="utf-8")
            self.assertFalse(self.verdict("refuse"))
            self.assertFalse(self.verdict("answer"))

    def test_empty_or_wrong_source(self):
        for ids, title in (((), "x"), ((" ",), "x"), (("chunk",), "")):
            self.emit(ids=ids, title=title)
            self.assertFalse(self.verdict("answer"))

    def test_stale_from_another_query(self):
        self.emit(query="另一道题")
        self.assertFalse(self.verdict("answer"))

    def test_conflicting_file_and_refusal(self):
        self.emit()
        self.log.write_text(END, encoding="utf-8")
        self.assertFalse(self.verdict("refuse"))

    def test_real_demo_renderer_contract_with_synthetic_local_hits(self):
        # Exercise run() including its actual output serializer, exit code, verdict
        # text and target-write message. Only retrieval and policy decisions are fixtures.
        spec = importlib.util.spec_from_file_location("ict_test_demo_cli", ROOT/"tools"/"cross-doc-demo.py")
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"ES_API_KEY":"not-used-by-offline-test", "HOME":str(self.work)}):
            spec.loader.exec_module(mod)
        args = SimpleNamespace(index="gov", query=Q, multi_query=False, hops=1, top_k=3, min_score=0.75,
                               strict=False, out=str(self.result))
        def synthetic(cid):
            return {"level":"国家", "date":"2026-01-01", "chunk_id":cid, "score":0.98,
                    "title":"一份公开测试资料", "grounded":True}
        hops = [{"hop":1, "query":Q, "hits":[synthetic("a"), synthetic("b")]}]
        with patch.object(mod,"chain",return_value=hops):
            for insufficient, expected in ((False, "answer"), (True, "refuse")):
                if self.result.exists():
                    self.result.unlink()
                stream = io.StringIO()
                with patch.object(mod,"evidence_insufficient",return_value=insufficient), contextlib.redirect_stdout(stream):
                    rc = mod.run(args)
                self.log.write_text(stream.getvalue(), encoding="utf-8")
                self.assertTrue(self.verdict(expected, rc=rc))
                self.assertFalse(self.verdict("answer" if expected=="refuse" else "refuse", rc=rc))

    def test_docx_default_read_only_and_never_clobbers(self):
        script = ROOT/"tools"/"build_docx.py"
        p = subprocess.run([sys.executable, str(script)], cwd=self.work, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(list(self.work.iterdir()), [])
        sentinel=self.work/"existing.docx"
        sentinel.write_bytes(b"unchanged")
        p=subprocess.run([sys.executable,str(script),"--out",str(sentinel)],capture_output=True)
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(sentinel.read_bytes(), b"unchanged")


if __name__ == "__main__":
    unittest.main()
