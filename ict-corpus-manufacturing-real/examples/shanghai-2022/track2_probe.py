"""Bounded offline Track2 topic search on the public manufacturing archive plus an optional Shanghai source."""
import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parents[1]
sys.path.insert(0, str(CORPUS.parent / "track2-mcp" / "src"))
from ict_track2_mcp.lookup import Corpus

TOPIC = "2022年度智能制造试点示范行动"
SH_TITLE = "上海市经济信息化委关于开展国家级2022年度智能制造试点示范行动申报工作的通知"
SH_ID = "fixture-shanghai-672"
CN_ID = "e60f3d73d68d2781"
CN_NO = "工信厅联通装函〔2022〕248号"


def probe(include_local, topic=TOPIC):
    """Use repository Corpus.sources directly, with no globally discovered database."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "scoped.jsonl"
        shutil.copyfile(CORPUS / "chunks.jsonl", path)
        if include_local:
            data = json.loads((HERE / "shanghai.json").read_text(encoding="utf-8"))
            row = dict(doc_id=SH_ID, chunk_id=SH_ID + "-0000", title=SH_TITLE,
                       text="\n".join([data["doc_no"], *data["excerpts"].values()]),
                       date="2022-10-09", char_offset=0, source=data["source_url"])
            with path.open("a", encoding="utf-8") as stream:
                stream.write("\n" + json.dumps(row, ensure_ascii=False) + "\n")
        corpus = Corpus(str(path))
        try:
            found = corpus.sources(topic, top=10)
            documents = found["documents"]
            ids = {d["doc_id"] for d in documents}
            # Inspect only retrieved documents. These two IDs are evaluation labels,
            # never inputs to the index query or a source of substitute candidates.
            picked = {CN_ID: [], SH_ID: []}
            for chunk in corpus.chunks.values():
                if chunk.doc_id in ids and chunk.doc_id in picked:
                    picked[chunk.doc_id].append(chunk.text)
            national, local = ("\n".join(picked[key]) for key in (CN_ID, SH_ID))
            citations = {"national": CN_ID in ids, "local": SH_ID in ids,
                         "cross_reference": CN_NO in national and CN_NO in local,
                         "national_deadline": "申报主体须于2022年10月28日前完成线上申报" in national,
                         "local_deadline": "申报主体须于2022年10月21日前完成线上申报" in local,
                         "local_recommender": "推荐单位应于2022年10月24日前" in local}
            return {"topic": topic, "matched_by": found["matched_by"], "top": 10,
                    "indexed_chunks": len(corpus.chunks), "matched_docs": found["matched_docs"],
                    "retrieved": [d["doc_id"] for d in documents], "evidence_checks": citations,
                    "status": "both_sources_retrieved" if all(citations.values()) else "incomplete"}
        finally:
            corpus.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-only", action="store_true")
    parser.add_argument("--topic", default=TOPIC)
    args = parser.parse_args()
    result = probe(not args.archive_only, args.topic)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "both_sources_retrieved" else 2


if __name__ == "__main__":
    raise SystemExit(main())
