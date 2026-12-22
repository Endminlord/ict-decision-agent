"""Replay a paired vocabulary switch over three original public archive rows."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# All offsets are Unicode character offsets, zero based, half open.
# Tuple: predicate, target, exact context in archive, expected baseline / domain strict status.
ACTION = "原材料工业质量提升三年行动方案（2018-2020年）"
GUIDE = "工业企业技术改造升级投资指南"
OPINION = "关于开展消费品工业“三品”专项行动营造良好市场环境的若干意见"
CASES = {
    "manufacturing": (
        "ict-corpus-manufacturing-real/chunks.jsonl", "087a8329c1920a00", "087a8329c1920a00-0004",
        [
            ("cites", ACTION, f"深入实施《{ACTION}》", "absent", "auto"),
            ("cites", GUIDE, f"按照《{GUIDE}》规划", "auto", "auto"),
            ("cites", OPINION, f"贯彻落实《{OPINION}》", "auto", "auto"),
            ("implements", OPINION, f"贯彻落实《{OPINION}》", "auto", "absent"),
        ],
    ),
    "finance": (
        "evidence/finance-chunks.jsonl", "csrc-bdf4b21564dd", "csrc-bdf4b21564dd-0000",
        [
            ("cites", "证券法", "2019年《证券法》修订，将程序化交易纳入规制范围，明确了法律依据", "absent", "auto"),
            ("amends", "上市规则", "我们将会同交易所有序推进《上市规则》等的修订工作", "absent", "auto"),
        ],
    ),
    "medical": (
        "evidence/medical-chunks.jsonl", "nhsa-002", None,
        [("cites", "医疗保障法", "健全医保法治体系，推进落实《医疗保障法》", "absent", "pending")],
    ),
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def one(items, name):
    result = list(items)
    if len(result) != 1:
        raise ValueError(f"{name}: expected one match, found {len(result)}")
    return result[0]


def locate(haystack, needle):
    if haystack.count(needle) != 1:
        raise ValueError(f"cannot uniquely locate: {needle}")
    i = haystack.index(needle)
    return [i, i + len(needle)]


def process_row(root, temp, domain, spec):
    path, doc, chunk, checks = spec
    with (root / path).open("rb") as file:
        rows = ((line.rstrip(b"\r\n"), json.loads(line)) for line in file)
        raw, row = one(((raw, r) for raw, r in rows if r.get("doc_id") == doc
                        and r.get("chunk_id") == chunk), doc)
    src = temp / f"{domain}.jsonl"
    src.write_bytes(raw + b"\n")  # original row, no metadata repairs
    backup = row
    external_path = path
    if domain == "manufacturing":
        external_path = "ict-corpus-manufacturing-real/docs.jsonl"
        with (root / external_path).open(encoding="utf-8") as file:
            backup = one((r for r in map(json.loads, file) if r["title"] == row["title"]), doc)
    arms = {}
    for lexicon in ("governance", domain):
        target = temp / f"{domain}-{lexicon}.jsonl"
        args = [sys.executable, "-S", "-B", str(root / "ontology/build.py"),
                "--src", str(src), "--schema", str(root / "ontology/schema.json"),
                "--terms", str(root / f"ontology/terms.{lexicon}.zh.json"),
                "--out", str(target), "--workers", "1"]
        subprocess.run(args, cwd=temp, check=True, stdout=subprocess.DEVNULL,
                       env={**os.environ, "PYTHONHASHSEED": "0", "PYTHONPATH": ""})
        arms[lexicon] = [json.loads(line) for line in target.read_bytes().splitlines()]
    result = []
    for pred, obj, quote, generic, industry in checks:
        span = locate(row["text"], quote)
        orig = locate(backup["text"], quote)
        keyword_pos = span[0] + quote.index(f"《{obj}》")
        actual = {}
        for lexicon, triples in arms.items():
            edges = [e for e in triples if e["predicate"] == pred and e["object"] == obj
                     and e["subject"] == row["title"] and e["provenance"]["doc_id"] == doc
                     and e["provenance"].get("chunk_id") == chunk and e["tier"] == "strict"]
            if edges:
                edge = one(edges, f"{domain}/{lexicon}/{obj}/{pred}")
                if edge["provenance"]["char_offset"] != keyword_pos:
                    raise ValueError(f"edge points away from quoted target: {domain}/{obj}")
                actual[lexicon] = edge["review_status"]
            else:
                actual[lexicon] = "absent"
        if list(actual.values()) != [generic, industry]:
            raise ValueError(f"{domain}/{pred}/{obj}: observed {actual} vs expected {[generic, industry]}")
        result.append({"predicate": pred, "target": obj, "quote": quote, "input_span": span,
                       "archive_span": orig, "target_open_bracket_offset_in_input": keyword_pos,
                       "strict_review_status": actual})
    return {"domain": domain, "input_path": path, "row_sha256_without_newline": sha(raw), "doc_id": doc,
            "chunk_id": chunk, "title": row["title"], "public_url_in_archive": backup.get("url") or
            backup.get("source") or backup.get("path_or_url"), "source_archive": external_path,
            "checks": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--output", type=Path, help="write deterministic JSON to this new or existing file")
    group.add_argument("--check", action="store_true", help="byte-compare with adjacent receipt.json")
    args = parser.parse_args()
    root = args.repo.resolve()
    impl = ["ontology/build.py", "ontology/schema.json",
            *[f"ontology/terms.{d}.zh.json" for d in ["governance", *CASES]]]
    with tempfile.TemporaryDirectory() as temp:
        receipt = {"mode": "offline/strict/stdlib/one-worker/hashseed-0", "sha256": {
            p: sha((root / p).read_bytes()) for p in impl}, "cases": [
                process_row(root, Path(temp), name, spec) for name, spec in CASES.items()]}
    blob = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode()
    if args.check:
        if (HERE / "receipt.json").read_bytes() != blob:
            raise SystemExit("receipt differs; review inputs and observed output")
        print("OK: 3 paired source rows, 6 offline CLI runs, 7 anchored edge comparisons")
    elif args.output:
        args.output.write_bytes(blob)
    else:
        sys.stdout.buffer.write(blob)


if __name__ == "__main__":
    main()
