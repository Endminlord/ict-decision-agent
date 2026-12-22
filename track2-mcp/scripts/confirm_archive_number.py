"""Confirm a literal document number in the archived gov.cn manufacturing documents.

Opt-in companion to Track2 topic discovery; no model, network, sidecar or index writes.
A match is scoped to the archive, not to current legal force or a unique issuing institution.
"""
import argparse
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

ARCHIVE = Path(__file__).resolve().parents[2] / "ict-corpus-manufacturing-real/docs.jsonl"
NUMBER = re.compile(r"[\u3400-\u9fff]{1,32}〔[0-9]{4}〕[0-9]{1,8}号")


def compact(s):
    return "".join(s.split())


def header_span(row, number):
    """Locate a positive declaration, never a bare mention or an approximate query."""
    text = row["text"]
    # Bound examination to the heading region; unknown layouts deliberately return None.
    header = text[:4096]
    if len(text) > len(header) and text[len(header)] not in "\r\n" and header[-1] not in "\r\n":
        header = header[:max(header.rfind("\n"), header.rfind("\r"), 0)]
    lines = [(m.start(), m.group()) for m in re.finditer(r"[^\r\n]+", header) if m.group().strip()]
    title = compact(row["title"])
    if not title:
        return None
    for i, (start, line) in enumerate(lines[:4]):
        ix = line.find(number)
        if ix < 0 or line[ix + len(number):].strip():
            continue
        heading = compact("".join([s for _, s in lines[:i]] + [line[:ix]]))
        if heading == title:
            return ("document_heading", start + ix, start + ix + len(number))
    # Some saved gov.cn pages include their navigation before the metadata table.
    # Match the labelled title, issuing agency and pcode together, never a loose citation in prose.
    for i in range(len(lines)-5):
        group = [compact(s) for _, s in lines[i:i+6]]
        if (group[0] in ("标题：", "标题:") and group[1] == title
                and group[2] in ("发文机关：", "发文机关:") and group[3]
                and group[4] in ("发文字号：", "发文字号:") and lines[i+5][1].strip() == number):
            start, s = lines[i+5]
            pos = start + s.index(number)
            return ("labelled_metadata", pos, pos + len(number))
    return None


def confirm(number, rows):
    if not isinstance(number, str) or not NUMBER.fullmatch(number):
        return {"status": "unsupported_number_format", "sources": []}
    sources = []
    metadata_rows = 0
    for row in rows:
        if row["pcode"] != number:
            continue
        metadata_rows += 1
        url = urlsplit(row["url"])
        if url.scheme not in {"https", "http"} or url.netloc != "www.gov.cn" or not url.path.strip("/"):
            continue
        match = header_span(row, number)
        if match:
            basis, lo, hi = match
            sources.append({"title": row["title"], "url": row["url"], "basis": basis,
                            "quote": number, "archive_span": [lo, hi]})
    # Report archive rows, not a count of distinct legal instruments.
    status = ("multiple_source_rows" if len(sources) > 1 else "source_confirmed" if sources else
              "metadata_only" if metadata_rows else "not_in_archive_metadata")
    return {"status": status, "number": number, "metadata_rows": metadata_rows, "sources": sources}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("number", help="e.g. 财税〔2018〕38号; literal Chinese-bracket form")
    q = ap.parse_args().number
    with ARCHIVE.open(encoding="utf-8") as stream:
        result = confirm(q, (json.loads(s) for s in stream if s.strip()))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["sources"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
