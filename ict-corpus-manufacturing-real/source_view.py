"""Read-only cross-reference from a frozen manufacturing chunk to an archived public source."""
import argparse
import hashlib
import importlib.util
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ict_corpus_clean", HERE.parent / "tools" / "corpus-clean.py")
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def rows(path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def make_index(docs):
    """Rebuild the existing cleaner's document identifiers; never choose between collisions."""
    index = defaultdict(list)
    for row in docs:
        title = cleaner.clean_text(row["title"])
        clean = cleaner.clean_text(row["text"])
        date = row["pub"].replace(".", "-")
        key = digest(cleaner.dedup_key(title, clean) + date)[:16]
        index[key].append((row, title, clean, date))
    return index


def official_url(value):
    # These archive rows are explicitly scoped to the State Council portal.
    if not isinstance(value, str):
        return False
    try:
        u = urlsplit(value)
        return u.scheme in {"http", "https"} and u.netloc.lower() == "www.gov.cn" and bool(u.path.strip("/"))
    except ValueError:
        return False


def unique_offset(text, fragment):
    if not fragment:
        return None
    ix = text.find(fragment)
    return ix if ix >= 0 and text.find(fragment, ix + 1) < 0 else None


def resolve(chunk, index, quote=None):
    """raw_span is returned only for a verified, unique whole chunk in the same archive text."""
    cid, did = chunk["chunk_id"], chunk["doc_id"]
    out = {"chunk_id": cid, "doc_id": did, "source_url": None, "raw_span": None}
    candidates = index.get(did, ())
    if len(candidates) != 1:
        return dict(out, status="unknown_document" if not candidates else "ambiguous_document")
    row, title, clean, date = candidates[0]
    if chunk["title"] != title or chunk["date"] != date:
        return dict(out, status="document_fields_mismatch")
    if not re.fullmatch(re.escape(did) + r"-[0-9]{4,}", cid):
        return dict(out, status="chunk_id_mismatch")
    if not official_url(row.get("url")):
        return dict(out, status="unsupported_source")
    out["source_url"] = row["url"]  # Document identified; this alone does not locate a quotation.
    offset, text = chunk["char_offset"], chunk["text"]
    if type(offset) is not int or offset < 0 or not text or clean[offset:offset + len(text)] != text:
        return dict(out, status="document_only_clean_mismatch")
    start = unique_offset(row["text"], text)
    if start is None:
        return dict(out, status="document_only_no_unique_raw_span")
    out.update(status="exact_chunk", raw_span=[start, start + len(text)], archive_text_sha256=digest(row["text"]))
    if quote is not None:
        pos = unique_offset(text, quote)
        out["quote_span"] = [start + pos, start + pos + len(quote)] if pos is not None else None
        out["quote_status"] = "exact_in_bound_chunk" if pos is not None else "not_uniquely_found_in_bound_chunk"
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--summary", action="store_true")
    mode.add_argument("--chunk", metavar="CHUNK_ID")
    parser.add_argument("--quote", help="also locate these exact words inside the bound chunk")
    args = parser.parse_args()
    if args.quote is not None and not args.chunk:
        parser.error("--quote requires --chunk")
    index = make_index(rows(HERE / "docs.jsonl"))
    chunks = list(rows(HERE / "chunks.jsonl"))
    if len({r["chunk_id"] for r in chunks}) != len(chunks):
        parser.error("duplicate chunk IDs; source lookup aborted")
    if args.summary:
        resolved = [resolve(c, index) for c in chunks]
        result = {"chunks": len(chunks), "chunk_documents": len({c["doc_id"] for c in chunks}),
                  "by_status": dict(Counter(r["status"] for r in resolved)),
                  "documents_with_exact_chunk": len({r["doc_id"] for r in resolved if r["status"] == "exact_chunk"})}
        code = 0
    else:
        chunk = next((c for c in chunks if c["chunk_id"] == args.chunk), None)
        result = resolve(chunk, index, args.quote) if chunk else {"status": "unknown_chunk", "source_url": None, "raw_span": None}
        code = 0 if result["status"] == "exact_chunk" and (args.quote is None or result.get("quote_span") is not None) else 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
