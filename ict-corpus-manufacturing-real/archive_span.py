"""Opt-in public-archive alignment. Raw quotations are always literal; clean replay is separate."""
import argparse
from bisect import bisect_left
import importlib.util
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("source_view", HERE / "source_view.py")
view = importlib.util.module_from_spec(spec)
spec.loader.exec_module(view)
IGNORED = re.compile(r"[\s\u200b]+")
MATERIAL = re.compile(r"[^\s\u200b]")


def raw_at_clean_position(offset, clean_positions, raw_positions):
    """Return a raw coordinate only for a real aligned material character."""
    rank = bisect_left(clean_positions, offset)
    if rank < len(clean_positions) and rank < len(raw_positions) and clean_positions[rank] == offset:
        return raw_positions[rank]
    return None


def align(chunk, index, quote=None):
    """Keep legacy whole-block results. Add coordinates only on independently replayable evidence."""
    out = view.resolve(chunk, index, quote)
    if out["status"] != "document_only_no_unique_raw_span":
        return out
    out.update(clean_aligned_raw_span=None, alignment_status="unresolved")
    if quote is not None:
        out.update(quote_span=None, quote_status="unresolved")
    row, _, clean, _ = index[chunk["doc_id"]][0]  # resolve established document, URL and clean slice
    raw, block, offset = row["text"], chunk["text"], chunk["char_offset"]
    if block in raw or view.unique_offset(clean, block) != offset:
        return dict(out, alignment_status="ambiguous_block")
    # Identical ordered material strings give a unique ordinal-to-ordinal bijection.
    # HTML/entity edits that change material characters do not get approximated.
    if IGNORED.sub("", clean) != IGNORED.sub("", raw):
        return dict(out, alignment_status="document_content_changed")
    clean_pos = [m.start() for m in MATERIAL.finditer(clean)]
    raw_pos = [m.start() for m in MATERIAL.finditer(raw)]
    if MATERIAL.fullmatch(block[0]) and MATERIAL.fullmatch(block[-1]):
        lo = raw_at_clean_position(offset, clean_pos, raw_pos)
        last = raw_at_clean_position(offset + len(block) - 1, clean_pos, raw_pos)
        out["alignment_status"] = "slice_does_not_replay"
        if lo is not None and last is not None and view.cleaner.clean_text(raw[lo:last+1]) == block:
            out.update(clean_aligned_raw_span=[lo, last+1], alignment_status="clean_replay")
    else:
        out["alignment_status"] = "whitespace_boundary"
    if quote and MATERIAL.fullmatch(quote[0]) and MATERIAL.fullmatch(quote[-1]):
        rel = view.unique_offset(block, quote)
        qlo = view.unique_offset(raw, quote)
        if (rel is not None and qlo is not None and view.unique_offset(clean, quote) == offset + rel
                and raw_at_clean_position(offset + rel, clean_pos, raw_pos) == qlo):
            out.update(quote_span=[qlo, qlo + len(quote)], quote_status="exact_literal_at_clean_chunk_position")
    if out["clean_aligned_raw_span"] is not None or out.get("quote_span") is not None:
        out["archive_text_sha256"] = view.digest(raw)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunk", required=True, metavar="CHUNK_ID")
    parser.add_argument("--quote", help="exact wording, including internal spaces and punctuation")
    args = parser.parse_args()
    idx = view.make_index(view.rows(HERE / "docs.jsonl"))
    chunks = list(view.rows(HERE / "chunks.jsonl"))
    if len({c["chunk_id"] for c in chunks}) != len(chunks):
        parser.error("duplicate chunk IDs; source lookup aborted")
    c = next((c for c in chunks if c["chunk_id"] == args.chunk), None)
    result = align(c, idx, args.quote) if c else {"status": "unknown_chunk"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.quote is not None:
        return 0 if result.get("quote_span") is not None else 2
    return 0 if result.get("raw_span") is not None or result.get("clean_aligned_raw_span") is not None else 2


if __name__ == "__main__":
    raise SystemExit(main())
