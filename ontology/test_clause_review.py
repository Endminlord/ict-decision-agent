"""Run narrow amendment/repeal clause regressions through the normal ontology CLI."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
A, B, C = "示例设备运行细则", "示例设备检测细则", "示例设备维护细则"
R = "relation_cue_in_separate_clause"
CASES = [
    ("two_actions", f"依据《{A}》，修订《{B}》。", "amends", {A: R, B: None}),
    ("verb_after", f"依据《{A}》开展工作，对《{B}》进行了修订。", "amends", {A: R, B: None}),
    ("repeal_list", f"《{A}》、《{B}》、《{C}》同时废止。", "repeals", {A: None, B: None, C: None}),
    ("shared_post", f"《{A}》，《{B}》同时废止。", "repeals", {A: None, B: None}),
    ("single", f"本通知修订《{A}》。", "amends", {A: None}),
    ("title_verb", f"依据《示例修订管理办法》，修订《{B}》。", "amends", {"示例修订管理办法": R, B: None}),
]

def main():
    with tempfile.TemporaryDirectory() as folder:
        src, out = (Path(folder) / f for f in ("src.jsonl", "out.jsonl"))
        rows = [dict(doc_id=k, chunk_id=k+"-0000", char_offset=0, title=k, text=text)
                for k, text, *_ in CASES]
        src.write_text("".join(json.dumps(x, ensure_ascii=False)+"\n" for x in rows), encoding="utf-8")
        for domain in ("manufacturing", "governance"):
            subprocess.run([sys.executable, str(ROOT/"build.py"), "--src", str(src), "--out", str(out),
                            "--terms", str(ROOT/f"terms.{domain}.zh.json"), "--workers", "1"],
                           check=True, stdout=subprocess.DEVNULL)
            result = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
            for name, _, pred, expected in CASES:
                actual = {r["object"]:(r["review_status"], r.get("review_reason")) for r in result
                          if r["subject"] == name and r["predicate"] == pred}
                want = {k:("pending" if v else "auto", v) for k,v in expected.items()}
                if actual != want:
                    raise AssertionError((name, domain, actual, want))
    print(f"{len(CASES)} clause cases passed with both term sets.")

if __name__ == "__main__":
    main()
