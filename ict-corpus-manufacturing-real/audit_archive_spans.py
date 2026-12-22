"""Exhaustive, deterministic, offline cross-check. Emits an aggregate receipt, no source text."""
import hashlib
import importlib.util
import json
import re
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("archive_span", HERE / "archive_span.py")
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
# Choose the first run only. Do not search for a successful probe after a refusal.
PROBE = re.compile(r"[\u3400-\u9fff]{12,48}")
NEGATIVE = "〔离线验伪※〕"


def sequence(s):
    return "".join(ch for ch in s if not ch.isspace() and ch != "\u200b")


def check(condition, msg):
    if not condition:
        raise ValueError(msg)


def main():
    idx = a.view.make_index(a.view.rows(HERE / "docs.jsonl"))
    old, aligned, probe, old_anchor = Counter(), Counter(), Counter(), Counter()
    unique, quote_docs, block_docs, block_spans = set(), set(), set(), set()
    rows = list(a.view.rows(HERE / "chunks.jsonl"))
    check(len({c["chunk_id"] for c in rows}) == len(rows), "non-unique chunk ID")
    for c in rows:
        block, off, did = c["text"], c["char_offset"], c["doc_id"]
        m = PROBE.search(block); q = m[0] if m else None
        before = a.view.resolve(c, idx, q); after = a.align(c, idx, q)
        status = before["status"]; old[status] += 1
        check(all(after.get(k) == v for k, v in before.items()), c["chunk_id"] + " legacy field changed")
        negative = a.align(c, idx, NEGATIVE + (q or ""))
        check(negative.get("quote_span") is None, c["chunk_id"] + " false positive control")
        if status not in ("exact_chunk", "document_only_no_unique_raw_span"):
            check(before == after, c["chunk_id"] + " unresolved document unexpectedly changed")
            continue
        raw, clean = idx[did][0][0]["text"], idx[did][0][2]
        if status == "exact_chunk":
            check(before == after, "exact output changed")
            lo, hi = before["raw_span"]
            check(raw[lo:hi] == block and raw.find(block) == raw.rfind(block) == lo, "legacy raw text mismatch")
            if sequence(raw) != sequence(clean):
                old_anchor["not_checked_material_sequence_differs"] += 1
            elif sequence(raw[:lo]) == sequence(clean[:off]) and sequence(raw[hi:]) == sequence(clean[off+len(block):]):
                old_anchor["same_material_prefix_and_suffix"] += 1
            else:
                old_anchor["material_prefix_or_suffix_differs"] += 1
            continue
        aligned[after["alignment_status"]] += 1
        b = after["clean_aligned_raw_span"]
        if b is not None:
            lo, hi = b
            check(0 <= lo < hi <= len(raw) and not any(x.isspace() or x == "\u200b" for x in (raw[lo], raw[hi-1])), "range")
            check(clean.find(block) == clean.rfind(block) == off and raw[lo:hi] != block, "block uniqueness/type mismatch")
            check(sequence(raw[:lo]) == sequence(clean[:off]) and sequence(raw[hi:]) == sequence(clean[off+len(block):]), "different raw interval")
            check(a.view.cleaner.clean_text(raw[lo:hi]) == block, "raw slice does not replay")
            block_docs.add(did); block_spans.add((did, lo, hi))
        if not q:
            probe["no_12_character_run"] += 1
            continue
        qspan = after.get("quote_span")
        if qspan is None:
            probe["refused"] += 1
            continue
        lo, hi = qspan; co = off + m.start()
        check(raw[lo:hi] == clean[co:co+len(q)] == q, "quote not literal")
        check(raw.find(q) == raw.rfind(q) == lo and clean.find(q) == clean.rfind(q) == co, "quote not unique")
        check(sequence(raw[:lo]) == sequence(clean[:co]) and sequence(raw[hi:]) == sequence(clean[co+len(q):]), "different raw quotation")
        check(after["archive_text_sha256"] == hashlib.sha256(raw.encode()).hexdigest(), "wrong archive digest")
        if b is not None:
            check(b[0] <= lo < hi <= b[1], "quote outside aligned block")
        probe["exact_literal"] += 1; unique.add((did, lo, hi)); quote_docs.add(did)
    print(json.dumps({"protocol": "archive-span-v1", "input_hashes": {
        name: hashlib.sha256((HERE/name).read_bytes()).hexdigest() for name in ("docs.jsonl", "chunks.jsonl")},
        "chunks": len(rows), "old_status": old, "old_exact_coordinate_check": old_anchor,
        "legacy_unchanged_chunks": len(rows), "file_only_block_alignment": aligned,
        "unique_new_aligned_spans": len(block_spans), "docs_with_new_aligned_span": len(block_docs),
        "fixed_probe_in_file_only_chunks": {"rule": "first run of 12–48 consecutive Han characters (U+3400..U+9FFF)", **probe},
        "unique_new_probe_quote_spans": len(unique), "docs_with_new_probe_quote": len(quote_docs),
        "negative_controls_rejected": len(rows)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
