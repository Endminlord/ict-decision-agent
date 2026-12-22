#!/usr/bin/env python3
"""Exercise the actual reasoning CLI: unresolved relations cannot create a direct or indirect path."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent


def main():
    def edge(source, target, status=None, **extra):
        rec = {"subject": source, "object": target, "predicate": "cites", "confidence": "high",
               "provenance": {"chunk_id": "fixture-" + source + target, "evidence": source + target}}
        if status is not None:
            rec["review_status"] = status
        return dict(rec, **extra)

    legacy = edge("B", "C")
    rows = [edge("A", "B", "auto"), legacy,
            edge("C", "D", "confirmed", review_reason="previous_candidate_reviewed"),
            edge("D", "E", "pending"), edge("C", "F", "rejected"),
            edge("A", "G", "unknown"), dict(edge("G", "H"), review_status=None)]
    with TemporaryDirectory() as d:
        tmp = Path(d)
        src, report, chains = (tmp / f for f in ["edges.jsonl", "report.json", "chains.jsonl"])
        buf = "".join(json.dumps(r) + "\n" for r in rows)
        src.write_text(buf, encoding="utf-8")
        for flags in ([], ["--conf-min", "high"]):
            subprocess.run([sys.executable, "-I", "-B", str(HERE / "reason.py"),
                                "--src", str(src), "--out", str(report), "--chains", str(chains),
                                "--max-depth", "4", *flags], check=True, capture_output=True)
            rep = json.loads(report.read_bytes())
            rings = [r for c in rep["chains"] for r in c["rings"]]
            assert rep["edges"] == 3 and rep["closure_pairs"] == 6, rep
            assert rep["input_rows"] == 3 and rep["skipped_rows"] == 4, rep
            assert rep["review_status_counts"] == {"auto": 1, "confirmed": 1, "legacy_unmarked": 1}, rep
            assert {(r["from"],r["to"]) for r in rings} == {("A","B"),("B","C"),("C","D")}, rings
            assert any(c["start"]=="A" and c["end"]=="D" and c["hops"]==3 for c in rep["chains"]), rep
            assert set(r["review_status"] for r in rings) == {"auto","confirmed","legacy_unmarked"}, rings
        assert src.read_text(encoding="utf-8") == buf
    print("reason review gate: default + high; pending/rejected/unknown/null, legacy + confirmed, and transitive closure passed")


if __name__=="__main__":
    main()
