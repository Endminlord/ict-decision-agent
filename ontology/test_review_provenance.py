#!/usr/bin/env python3
"""Regression for the ontology CLI: preserve strict candidates, review incomplete excerpts."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parent
cases = [
    ("short", "根据《优化营商环境条例》，制定本通知。", True, "auto", None),
    ("missing", "根据《优化营商环境条例》，制定本通知。", False, "pending", "missing_source_id"),
    ("late_target", "根据"+"甲"*230+"《优化营商环境条例》。", True, "pending", "clipped_relation_evidence"),
    ("late_verb", "《优化营商环境条例》"+"甲"*230+"根据。", True, "pending", "clipped_relation_evidence"),
    ("partial_target", "根据"+"甲"*193+"《优化营商环境条例》。", True, "pending", "clipped_relation_evidence"),
]


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        src, out, pending = (tmp / f for f in ("chunks.jsonl", "out.jsonl", "pending.jsonl"))
        chunks = [
            dict(doc_id=name, title=name, text=text, char_offset=0,
                 **({"chunk_id": name+"-0000"} if has_id else {}))
            for name,text,has_id,_,_ in cases
        ]
        src.write_text("".join(json.dumps(c, ensure_ascii=False)+"\n" for c in chunks), encoding="utf-8")
        subprocess.run([sys.executable, str(root/"build.py"), "--src", str(src), "--out", str(out),
                        "--pending-out", str(pending), "--terms", str(root/"terms.governance.zh.json"),
                        "--workers", "1"], check=True, stdout=subprocess.DEVNULL)
        def selected(path):
            rows=(json.loads(x) for x in path.read_text(encoding="utf-8").splitlines())
            return {r["subject"]:(r["review_status"],r.get("review_reason")) for r in rows
                    if r["predicate"]=="cites" and r["object"]=="优化营商环境条例"}
        expected = {name:(status,reason) for name,_,_,status,reason in cases}
        assert selected(out) == expected, selected(out)
        assert selected(pending) == {k:v for k,v in expected.items() if v[0]=="pending"}
        print(f"{len(cases)} focused provenance cases passed.")

if __name__ == "__main__":
    main()
