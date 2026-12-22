"""Measure topic discovery vs literal confirmation on the preregistered controls."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "track2-mcp" / "src"))
from ict_track2_mcp.lookup import Corpus


def run():
    meta = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    data = ROOT / "ict-corpus-manufacturing-real"
    path = data / "chunks.jsonl"
    for name in ("chunks", "docs"):
        if hashlib.sha256((data / (name + ".jsonl")).read_bytes()).hexdigest() != meta[name + "_sha256"]:
            raise ValueError("unexpected public corpus snapshot: " + name)
    raw = [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]
    results = []
    with tempfile.TemporaryDirectory() as temp:
        # Only the pinned public file is available for automatic SQLite-sidecar detection.
        scoped = Path(temp) / "public.jsonl"
        shutil.copyfile(path, scoped)
        corpus = Corpus(str(scoped))
        try:
            by_doc = defaultdict(list)
            for c in corpus.chunks.values():
                by_doc[c.doc_id].append(c)
            for pair in meta["cases"]:
                for label in ("present", "absent"):
                    q = pair[label]
                    gold = {r["doc_id"] for r in raw if q in r["title"] or q in r["text"]}
                    if bool(gold) != (label == "present"):
                        raise ValueError("incorrect preregistered label: " + pair["id"])
                    found = corpus.sources(q, top=10)
                    ranking = [d["doc_id"] for d in found["documents"]]
                    confirmed = [doc for doc in ranking if any(
                        q in c.title or q in c.text for c in by_doc[doc])]
                    results.append(dict(case=pair["id"], label=label, query=q,
                                        matched_by=found["matched_by"], matched_docs=found["matched_docs"],
                                        top10=ranking, literal_gold=sorted(gold), literal_in_candidates=confirmed))
        finally:
            corpus.close()
    summary = {}
    for kind in ("number", "title"):
        group = [r for r in results if r["case"].startswith(kind + "-")]
        pos = [r for r in group if r["label"] == "present"]
        neg = [r for r in group if r["label"] == "absent"]
        summary[kind] = {"positive": len(pos), "positive_found_top10": sum(bool(set(r["top10"]) & set(r["literal_gold"])) for r in pos),
                         "positive_literal_confirmed": sum(bool(r["literal_in_candidates"]) for r in pos),
                         "negative": len(neg), "negative_with_candidates": sum(bool(r["top10"]) for r in neg),
                         "negative_literal_confirmed": sum(bool(r["literal_in_candidates"]) for r in neg)}
    unique = {(r["label"], r["query"]): r for r in results}
    pos = [r for (label, _), r in unique.items() if label == "present"]
    neg = [r for (label, _), r in unique.items() if label == "absent"]
    distinct = {"positive": len(pos), "positive_found_top10": sum(bool(set(r["top10"]) & set(r["literal_gold"])) for r in pos),
                "positive_literal_confirmed": sum(bool(r["literal_in_candidates"]) for r in pos),
                "negative": len(neg), "negative_with_candidates": sum(bool(r["top10"]) for r in neg),
                "negative_literal_confirmed": sum(bool(r["literal_in_candidates"]) for r in neg)}
    return {"base": "4c9d194", "public_chunks": len(raw), "summary": summary, "distinct_queries": distinct, "cases": results}


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
