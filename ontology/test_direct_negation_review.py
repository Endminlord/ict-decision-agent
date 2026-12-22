"""Check the narrow explicit-negation guard through the public CLI, offline."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
A, B = "示例设备运行细则", "示例设备检测细则"
REASON = "directly_negated_relation"

def main():
    cases = []
    for cue, predicate in (("依据", "cites"), ("修订", "amends"), ("废止", "repeals")):
        cases += [
            (f"本文件{cue}《{A}》。", predicate, {A: None}),
            (f"本文件明确不{cue}《{A}》。", predicate, {A: REASON}),
            (f"本文件{cue}《{A}》，但不{cue}《{B}》。", predicate, {A: None, B: REASON}),
            (f"本文件不{cue}《{A}》，但{cue}《{B}》。", predicate, {A: REASON, B: None}),
        ]
    cases += [
        (f"本文件不予废止《{A}》。", "repeals", {A: REASON}),
        (f"本文件没有修订《{A}》。", "amends", {A: REASON}),
        (f"《{A}》暂未废止。", "repeals", {A: REASON}),
        (f"本文件不得不修订《{A}》。", "amends", {A: None}),
        (f"本文件不再征求意见，现修订《{A}》。", "amends", {A: None}),
        ("本文件修订《示例不予废止细则》。", "amends", {"示例不予废止细则": None}),
    ]
    with tempfile.TemporaryDirectory() as folder:
        src, out = (Path(folder) / f for f in ("src.jsonl", "out.jsonl"))
        rows = [dict(doc_id=str(i), chunk_id=f"{i}-0000", title=f"文件{i}", char_offset=0, text=text)
                for i,(text, _, _) in enumerate(cases)]
        src.write_text("".join(json.dumps(x, ensure_ascii=False)+"\n" for x in rows), encoding="utf-8")
        for domain in ("manufacturing", "governance"):
            subprocess.run([sys.executable, str(ROOT/"build.py"), "--src", str(src), "--out", str(out),
                            "--terms", str(ROOT/f"terms.{domain}.zh.json"), "--workers", "1"],
                           check=True, stdout=subprocess.DEVNULL)
            result = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
            for i, (text, pred, expected) in enumerate(cases):
                actual = {r["object"]:(r["review_status"], r.get("review_reason")) for r in result
                          if r["subject"]==f"文件{i}" and r["predicate"]==pred}
                want = {k:("pending" if v else "auto", v) for k,v in expected.items()}
                if actual != want:
                    raise AssertionError((domain, text, actual, want))
    print(f"{len(cases)} explicit-negation cases passed with both term sets.")

if __name__ == "__main__":
    main()
