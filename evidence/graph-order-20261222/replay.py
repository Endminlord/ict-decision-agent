#!/usr/bin/env python3
"""Fail-closed offline replay of graph ordering, pinned to one public Git snapshot."""
import argparse
from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import tempfile
import time
import tracemalloc
from types import ModuleType

REV = "4c9d1946849f3be6c4380b229afb73a9d3916a39"
CORPUS = "ict-corpus-manufacturing-real"
ORIGINAL = "d80df33596c70bbef5d5db07163a9f5f97c2eb19e4c45cba4d0a4ea1c9f67c05"
FILES = [
    f"{CORPUS}/chunks.jsonl", f"{CORPUS}/docs.jsonl", f"{CORPUS}/source_view.py",
    "tools/corpus-clean.py", "tools/graph_retrieval.py", "ontology/build.py",
    "ontology/terms.manufacturing.zh.json", "ontology/schema.json",
]
# Each arm is (input chunk order, graph tie mode, process hash seed).
ARMS = [
    ("archive", "stock", "0"), ("doc_id", "stock", "0"), ("restored", "stock", "0"),
    ("archive", "stock", "1"), ("archive", "stable", "0"),
    ("archive", "stable", "1"), ("doc_id", "stable", "0"),
]
PAIRS = {
    "stock_archive_vs_doc_id": (0, 1), "stock_archive_vs_restored": (0, 2),
    "stock_hashseed": (0, 3), "stable_hashseed": (4, 5),
    "stock_vs_stable": (0, 4), "stable_archive_vs_doc_id": (4, 6),
}


def check(ok, why):
    if not ok:
        raise ValueError(why)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def export_pinned(repo, root):
    for rel in FILES:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(subprocess.check_output(["git", "-C", str(repo), "show", f"{REV}:{rel}"]))


def prepare(root):
    data = root / CORPUS
    raw = (data / "chunks.jsonl").read_bytes()
    check(sha(raw) == ORIGINAL, "pinned input digest mismatch")
    rows = [(line, json.loads(line)) for line in raw.splitlines(keepends=True)]
    docs = read_rows(data / "docs.jsonl")
    check(len(rows) == len({c["chunk_id"] for _, c in rows}) == 2109, "unexpected chunks")
    view = module("frozen_source_view", data / "source_view.py")
    index = view.make_index(docs)
    anchored = [c["chunk_id"] for _, c in rows if view.resolve(c, index)["status"] == "exact_chunk"]
    check(len(anchored) == len(set(anchored)) == 1194, "unexpected bound archive anchors")
    write_json(root / "anchored.json", anchored)

    def restore(shuffled):
        # Rank by raw archive document position; joins are unique in this frozen corpus.
        ranks = {(view.cleaner.clean_text(d["title"]), d["pub"].replace(".", "-")): i
                 for i, d in enumerate(docs)}
        check(len(ranks) == len(docs) == 489, "ambiguous archive title and date")
        def key(item):
            c = item[1]
            return ranks[(c["title"], c["date"])], c["char_offset"], c["chunk_id"]
        return b"".join(line for line, _ in sorted(shuffled, key=key))

    shuffled = list(rows)
    random.Random(20261222).shuffle(shuffled)
    tracemalloc.start()
    start = time.perf_counter()
    restored = restore(shuffled)
    ms = (time.perf_counter() - start) * 1000
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    check(restored == raw, "reconstructed archive bytes differ")
    check(sha(restore(shuffled[1:])) != ORIGINAL, "dropped-row negative control failed")
    mutated = list(shuffled)
    input_line, good = mutated[0]
    bad = dict(good)
    bad["text"] += "异"
    old, new = (json.dumps(r["text"], ensure_ascii=False).encode() for r in (good, bad))
    check(input_line.count(old) == 1, "ambiguous negative-control text")
    amended_line = input_line.replace(old, new, 1)
    check(json.loads(amended_line) == bad, "mutation affected other data")
    mutated[0] = (amended_line, bad)
    check(sha(restore(mutated)) != ORIGINAL, "altered-text negative control failed")
    by_id = sorted(rows, key=lambda x: (x[1]["doc_id"], x[1]["char_offset"], x[1]["chunk_id"]))
    inputs = {"archive": raw, "doc_id": b"".join(line for line, _ in by_id), "restored": restored}
    builds = {}
    for name, blob in inputs.items():
        out = root / name
        out.mkdir()
        (out / "chunks.jsonl").write_bytes(blob)
        cmd = [sys.executable, "-B", str(root / "ontology/build.py"), "--src", str(out / "chunks.jsonl"),
               "--terms", str(root / "ontology/terms.manufacturing.zh.json"), "--workers", "1",
               "--out", str(out / "strict.jsonl"), "--loose-out", str(out / "loose.jsonl")]
        subprocess.run(cmd, env={**os.environ, "PYTHONHASHSEED": "0"}, check=True, stdout=subprocess.DEVNULL)
        builds[name] = {}
        for label in ("strict", "loose"):
            content = (out / f"{label}.jsonl").read_bytes()
            builds[name][label] = {"rows": len(content.splitlines()), "sha256": sha(content)}
    check(builds["archive"] == builds["restored"], "ontology output bytes changed")
    return {
        "documents": len(docs), "chunks": len(rows), "exact_archive_chunks": len(anchored),
        "input_sha256": {k: sha(v) for k, v in inputs.items()},
        "shuffled_sha256": sha(b"".join(line for line, _ in shuffled)),
        "builds": builds, "negative_controls": {"missing_row": "detected", "altered_text": "detected"},
        "restore_after_parse_python_traced_peak_bytes": peak, "restore_after_parse_traced_ms": round(ms, 3),
    }


def worker(root, order, ties):
    path = root / "tools/graph_retrieval.py"
    source = path.read_text(encoding="utf-8")
    if ties == "stable":
        # Diagnostic arm only. Baseline executes the pinned original unchanged.
        edits = [
            ("key=lambda x: degree.get(x, 0), reverse=True", "key=lambda x: (-degree.get(x, 0), x)", 2),
            ("key=lambda kv: (-kv[1], -len(kv[0]))", "key=lambda kv: (-kv[1], -len(kv[0]), kv[0])", 2),
            ("    ents = set(entities)", "    ents = dict.fromkeys(entities)", 1),
        ]
        for old, new, expected in edits:
            check(source.count(old) == expected, "tie experiment source context changed")
            source = source.replace(old, new)
    graph = ModuleType("pinned_graph")
    graph.__file__ = str(path)
    exec(compile(source, str(path), "exec"), graph.__dict__)
    graph._ROOTS = [root]  # Only the fixed manufacturing dictionary, no ambient corpus.
    folder = root / order
    subjects, objects, meta = graph.load_edges([folder / "strict.jsonl", folder / "loose.jsonl"])
    check(meta["edges"] == 9826 and graph.MAX_GRAPH_RINGS == 4, "unexpected graph profile")
    store = {"ok": True, "by_subj": subjects, "by_obj": objects, "doc_titles": meta["_doc_titles"],
             "title_to_chunks": meta["_title_to_chunks"], "automaton": graph._build_automaton(subjects, objects)}
    chunks = {c["chunk_id"]: c for c in read_rows(root / CORPUS / "chunks.jsonl")}
    anchored = set(json.loads((root / "anchored.json").read_bytes()))
    titles = sorted({graph._norm(c["title"]) for c in chunks.values()})
    check(len(titles) == 487, "probe set changed")
    result = []
    for title in titles:
        rings = graph.augment_rings(title, [], graph_store=store)
        result_row = []
        for ring in rings:
            cid = ring["chunk_id"]
            c = chunks[cid]
            check(c["doc_id"] == ring["doc_id"] and ring["via"] == "graph", "unknown or incompatible ring")
            exact = cid in anchored and bool(ring["evidence"]) and ring["evidence"] in c["text"]
            result_row.append([cid, ring["doc_id"], ring["score"], exact])
        result.append([title, sha(canonical(rings)), result_row])
    key = "-".join((order, ties, os.environ["PYTHONHASHSEED"]))
    write_json(root / f"{key}.json", result)


def compare(a, b):
    counts = Counter(dict.fromkeys(["queries", "changed_chunk_set", "changed_chunk_order", "changed_doc_set",
                                     "changed_score_vector", "changed_full_payload", "changed_set_same_scores",
                                     "exact_archive_slots_lost", "exact_archive_slots_gained"], 0))
    example = None
    for (q, hx, x), (qq, hy, y) in zip(a, b, strict=True):
        check(q == qq, "unpaired queries")
        cx, cy = [r[0] for r in x], [r[0] for r in y]
        sx, sy = [r[2] for r in x], [r[2] for r in y]
        old, new = set(cx), set(cy)
        lost = [r[0] for r in x if r[3] and r[0] not in new]
        counts["queries"] += 1
        counts["changed_chunk_set"] += old != new
        counts["changed_chunk_order"] += cx != cy
        counts["changed_doc_set"] += {r[1] for r in x} != {r[1] for r in y}
        counts["changed_score_vector"] += sx != sy
        counts["changed_full_payload"] += hx != hy
        counts["changed_set_same_scores"] += old != new and sx == sy
        counts["exact_archive_slots_lost"] += len(lost)
        counts["exact_archive_slots_gained"] += sum(r[3] and r[0] not in old for r in y)
        if lost and sx == sy and example is None:
            example = {"public_title": q, "before": cx, "after": cy, "scores": sx, "lost_anchored_chunk": lost}
    return {"counts": dict(counts), "example": example}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.add_argument("--output", type=Path, help="Write a new JSON report; existing files are not replaced.")
    p.add_argument("--worker", nargs=3, metavar=("ROOT", "ORDER", "TIES"), help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.worker:
        root, order, ties = a.worker
        worker(Path(root), order, ties)
        return
    if a.output and a.output.exists():
        p.error("--output already exists")
    with tempfile.TemporaryDirectory(prefix="ict-order-") as tmp:
        root = Path(tmp)
        export_pinned(a.repo, root)
        prep = prepare(root)
        results = []
        for order, ties, seed in ARMS:
            cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", str(root), order, ties]
            subprocess.run(cmd, check=True, env={**os.environ, "PYTHONHASHSEED": seed})
            results.append(json.loads((root / f"{order}-{ties}-{seed}.json").read_bytes()))
        cases = {name: compare(results[i], results[j]) for name, (i, j) in PAIRS.items()}
    report = {"git": REV, "python": platform.python_implementation() + " " + platform.python_version(),
              "word_bits": 64 if sys.maxsize > 2**32 else 32, "prepare": prep,
              "arms": ARMS, "comparisons": cases}
    if a.output:
        with a.output.open("x", encoding="utf-8") as out:
            out.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
