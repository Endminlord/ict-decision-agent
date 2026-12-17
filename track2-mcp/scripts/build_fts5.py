#!/usr/bin/env python3
"""Build a fast SQLite inverted trigram + FTS5 metadata index from chunks.jsonl(.gz).

Zero third-party dependencies required (uses stdlib sqlite3/zlib/marshal/multiprocessing,
with optional orjson fast-path if installed).

Schema:
  meta(k TEXT PRIMARY KEY, v TEXT)
  docs(doc_idx INTEGER PRIMARY KEY, doc_id TEXT UNIQUE, title TEXT, date TEXT, source TEXT, chunk_count INTEGER)
  docs_fts USING fts5(title, source, tokenize='unicode61', content='docs', content_rowid='doc_idx')
  chunks(id INTEGER PRIMARY KEY, cid TEXT UNIQUE, doc_idx INTEGER, char_offset INTEGER, flags INTEGER, ztext BLOB)
  inv(gram TEXT PRIMARY KEY, df INTEGER, comp INTEGER, postings BLOB) WITHOUT ROWID
"""

from __future__ import annotations

import array
import bisect
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import gzip
import json
import marshal
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import zlib

try:
    import orjson as _orjson
    def _loads(b: bytes | str) -> dict:
        return _orjson.loads(b)
except ImportError:
    def _loads(b: bytes | str) -> dict:
        if isinstance(b, (bytes, bytearray)):
            b = b.decode("utf-8")
        return json.loads(b)

_WS = re.compile(r"[\s\u200b-\u200f\u2060\ufeff]+")
_FULLWIDTH = str.maketrans(
    "，。；：！？（）【】《》“”‘’、—～",
    ",.;:!?()[]<>\"\"'',-~",
)

# Pre-filter bitmask regexes (superset of lookup.py risk triggers -> zero false negatives)
_NEG_ANY_RE = re.compile(
    r"不|未|勿|但|严禁|禁止|杜绝|切勿|毋|非法|非经|非正常|无需|无须|毋须|"
    r"否则|然而|而非|反而|反之|"
    r"嚴禁|無需|無須|不應|不準|不許|未經|杜絕|否則|"
    r"(?<![A-Za-z])(?:must\s+not|may\s+not|shall\s+not|should\s+not|will\s+not|"
    r"cannot|can\s+not|could\s+not|do\s+not|does\s+not|is\s+not|are\s+not|"
    r"no|not|never|without|unless|except|excluding|prohibited|forbidden|barred|illegal|unlawful)(?![A-Za-z])",
    re.IGNORECASE,
)
_QUAL_ANY_RE = re.compile(r"原则上|一般|基本|通常|级|除|对")
_DIGIT_ANY_RE = re.compile(r"[0-9０-９一二三四五六七八九十百千万亿两]")


def normalize(s: str) -> str:
    return _WS.sub("", (s or "").translate(_FULLWIDTH))


def _chunk_flags(text: str, ntext: str) -> int:
    f = 0
    if _NEG_ANY_RE.search(text) or _NEG_ANY_RE.search(ntext):
        f |= 1
    if _QUAL_ANY_RE.search(ntext):
        f |= 2
    if _DIGIT_ANY_RE.search(text):
        f |= 4
    return f


def _count_lines_exact(args: tuple[str, int, int]) -> int:
    path, s, e = args
    cnt = 0
    with open(path, "rb") as f:
        f.seek(s)
        pos = s
        while pos < e:
            ln = f.readline()
            if not ln:
                break
            pos += len(ln)
            if ln.strip():
                cnt += 1
    return cnt


def _byte_ranges(path: str, n_workers: int) -> list[tuple[int, int, int]]:
    """Split an uncompressed JSONL file into line-aligned byte ranges with exact 1-based base rowid."""
    size = os.path.getsize(path)
    if size == 0:
        return []
    raw_bounds = [0]
    with open(path, "rb") as f:
        for k in range(1, n_workers):
            pos = (size * k) // n_workers
            if pos <= raw_bounds[-1]:
                continue
            f.seek(pos)
            f.readline()
            npos = f.tell()
            if npos < size:
                raw_bounds.append(npos)
    raw_bounds.append(size)

    ranges: list[tuple[str, int, int]] = [
        (path, raw_bounds[i], raw_bounds[i + 1])
        for i in range(len(raw_bounds) - 1)
        if raw_bounds[i] < raw_bounds[i + 1]
    ]

    with ProcessPoolExecutor(max_workers=min(len(ranges), n_workers)) as ex:
        counts = list(ex.map(_count_lines_exact, ranges))

    out: list[tuple[int, int, int]] = []
    base = 1
    for (_p, s, e), c in zip(ranges, counts):
        out.append((s, e, base))
        base += c
    return out


def _sample_cuts(path: str, n_buckets: int, sample_lines: int = 20000) -> list[str]:
    """Sample trigrams to pick n_buckets-1 lexicographic cutpoints for monotonic B-tree insertion."""
    grams: set[str] = set()
    opener = gzip.open if path.endswith(".gz") else open
    mode = "rb" if not path.endswith(".gz") else "rt"
    kw = {} if mode == "rb" else {"encoding": "utf-8"}
    with opener(path, mode, **kw) as f:
        for i, line in enumerate(f):
            if i >= sample_lines:
                break
            if not line.strip():
                continue
            d = _loads(line)
            nt = normalize(d.get("text", ""))
            n = len(nt)
            if n >= 3:
                for j in range(0, n - 2, 2):
                    grams.add(nt[j:j + 3])
    if len(grams) < n_buckets * 2:
        return []
    sg = sorted(grams)
    return [sg[(len(sg) * k) // n_buckets] for k in range(1, n_buckets)]


def _map_file_slice(args: tuple) -> tuple[int, int, dict[str, tuple[str, str, str, int]], dict[str, int], dict[str, int]]:
    wid, path, start_b, end_b, base_rid, cuts, tmpdir = args
    n_b = len(cuts) + 1
    buckets: list[dict[str, list[int]]] = [defaultdict(list) for _ in range(n_b)]
    chunks_out: list[tuple[int, str, str, int, int, bytes]] = []
    docs_local: dict[str, tuple[str, str, str, int]] = {}
    doc_cnt: dict[str, int] = defaultdict(int)
    by_source: dict[str, int] = defaultdict(int)
    by_year: dict[str, int] = defaultdict(int)

    chunk_fh = open(os.path.join(tmpdir, f"c_{wid}.mar"), "wb")
    bucket_fhs: list = [None] * n_b
    flush_every = 10000

    def _flush() -> None:
        if chunks_out:
            marshal.dump(chunks_out, chunk_fh)
            chunks_out.clear()
        for bi, bmap in enumerate(buckets):
            if bmap:
                fh = bucket_fhs[bi]
                if fh is None:
                    fh = open(os.path.join(tmpdir, f"m_{wid}_{bi}.mar"), "wb")
                    bucket_fhs[bi] = fh
                packed = {g: array.array("I", rids).tobytes() for g, rids in bmap.items()}
                marshal.dump(packed, fh)
                bmap.clear()

    rid = base_rid
    try:
        with open(path, "rb") as f:
            f.seek(start_b)
            pos = start_b
            while pos < end_b:
                raw = f.readline()
                if not raw:
                    break
                pos += len(raw)
                if not raw.strip():
                    continue
                d = _loads(raw)
                cid = d["chunk_id"]
                doc_id = d.get("doc_id") or cid.rsplit("-", 1)[0]
                title = d.get("title", "") or ""
                date = d.get("date", "") or ""
                source = d.get("source", "") or ""
                char_offset = int(d.get("char_offset") or 0)
                text = d.get("text", "") or ""

                nt = normalize(text)
                flags = _chunk_flags(text, nt)
                ztext = zlib.compress(text.encode("utf-8"), 3)
                chunks_out.append((rid, cid, doc_id, char_offset, flags, ztext))

                if doc_id not in docs_local:
                    docs_local[doc_id] = (doc_id, title, date, source, 0)
                doc_cnt[doc_id] += 1
                by_source[source or "(未知)"] += 1
                by_year[(date[:4] or "(未知)")] += 1

                n = len(nt)
                if n >= 3:
                    if cuts:
                        for g in {nt[j:j + 3] for j in range(n - 2)}:
                            bi = bisect.bisect_right(cuts, g)
                            buckets[bi][g].append(rid)
                    else:
                        for g in {nt[j:j + 3] for j in range(n - 2)}:
                            buckets[0][g].append(rid)
                rid += 1
                if len(chunks_out) >= flush_every:
                    _flush()
        _flush()
    finally:
        chunk_fh.close()
        for fh in bucket_fhs:
            if fh is not None:
                fh.close()

    # Materialize doc counts
    for k, cnt in doc_cnt.items():
        did, title, date, source, _ = docs_local[k]
        docs_local[k] = (did, title, date, source, cnt)

    return wid, rid - base_rid, docs_local, dict(by_source), dict(by_year)


def _reduce_bucket(args: tuple) -> tuple[int, int]:
    bi, n_workers, tmpdir = args
    merged: dict[str, bytearray] = defaultdict(bytearray)
    for wid in range(n_workers):
        p = os.path.join(tmpdir, f"m_{wid}_{bi}.mar")
        if not os.path.exists(p):
            continue
        with open(p, "rb") as f:
            while True:
                try:
                    part = marshal.load(f)
                except EOFError:
                    break
                for g, rb in part.items():
                    merged[g].extend(rb)
        os.remove(p)

    out: list[tuple[str, int, int, bytes]] = []
    for g in sorted(merged):
        raw = bytes(merged[g])
        df = len(raw) // 4
        if df > 16:
            z = zlib.compress(raw, 1)
            if len(z) < len(raw):
                out.append((g, df, 1, z))
                continue
        out.append((g, df, 0, raw))

    with open(os.path.join(tmpdir, f"r_{bi}.mar"), "wb") as f:
        marshal.dump(out, f)
    return bi, len(out)


def build_sqlite_index(
    src_path: str,
    db_path: str,
    *,
    workers: int | None = None,
    n_buckets: int = 32,
    verbose: bool = True,
) -> dict:
    """Build SQLite inverted trigram + FTS5 metadata database from JSONL(.gz)."""
    t0 = time.time()
    src_abs = os.path.abspath(src_path)
    db_abs = os.path.abspath(db_path)
    os.makedirs(os.path.dirname(db_abs), exist_ok=True)
    tmp_db = db_abs + f".tmp.{os.getpid()}"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    n_workers = max(1, min(workers or (os.cpu_count() or 8), 24))
    tmpdir = tempfile.mkdtemp(prefix="track2_fts5_")
    try:
        # Handle .jsonl.gz by decompressing to temp or running single-process for small files
        work_src = src_abs
        if src_abs.endswith(".gz"):
            # For gz files, decompress to tmpdir for fast parallel byte-range slicing
            work_src = os.path.join(tmpdir, "src.jsonl")
            with gzip.open(src_abs, "rb") as fi, open(work_src, "wb") as fo:
                shutil.copyfileobj(fi, fo, 4 * 1024 * 1024)

        file_size = os.path.getsize(work_src)
        if file_size < 2 * 1024 * 1024:
            n_workers = 1
            n_buckets = 1

        cuts = _sample_cuts(work_src, n_buckets) if n_buckets > 1 else []
        actual_buckets = len(cuts) + 1
        ranges = _byte_ranges(work_src, n_workers)
        actual_workers = len(ranges)

        if verbose:
            print(f"[build_fts5] src={src_abs} workers={actual_workers} buckets={actual_buckets}", flush=True)

        tasks = [
            (wid, work_src, s, e, base, cuts, tmpdir)
            for wid, (s, e, base) in enumerate(ranges)
        ]

        docs_all: dict[str, list] = {}
        by_source: dict[str, int] = defaultdict(int)
        by_year: dict[str, int] = defaultdict(int)
        total_chunks = 0

        with ProcessPoolExecutor(max_workers=actual_workers) as ex:
            for wid, cnt, d_loc, bsrc, byr in ex.map(_map_file_slice, tasks):
                total_chunks += cnt
                for did, tup in d_loc.items():
                    if did in docs_all:
                        docs_all[did][4] += tup[4]
                    else:
                        docs_all[did] = list(tup)
                for k, v in bsrc.items():
                    by_source[k] += v
                for k, v in byr.items():
                    by_year[k] += v

        t_map = time.time() - t0
        if verbose:
            print(f"[build_fts5] map complete: {total_chunks:,} chunks, {len(docs_all):,} docs in {t_map:.2f}s", flush=True)

        # Assign doc_idx 1..D
        doc_id_to_idx: dict[str, int] = {}
        docs_rows = []
        for idx, (did, row) in enumerate(docs_all.items(), 1):
            doc_id_to_idx[did] = idx
            docs_rows.append((idx, row[0], row[1], row[2], row[3], row[4]))

        # Reduce buckets in parallel (cap at 8 concurrent reducers to keep RAM < 2GB)
        t_red0 = time.time()
        red_tasks = [(bi, actual_workers, tmpdir) for bi in range(actual_buckets)]
        total_grams = 0
        with ProcessPoolExecutor(max_workers=min(actual_buckets, n_workers, 8)) as ex:
            for bi, ng in ex.map(_reduce_bucket, red_tasks):
                total_grams += ng
        t_red = time.time() - t_red0
        if verbose:
            print(f"[build_fts5] reduce complete: {total_grams:,} unique trigrams in {t_red:.2f}s", flush=True)

        # Write SQLite DB sequentially (monotonic PK inserts!)
        t_db0 = time.time()
        con = sqlite3.connect(tmp_db)
        con.execute("PRAGMA page_size=8192")
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute("PRAGMA cache_size=-512000")

        con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")
        con.execute(
            "CREATE TABLE docs("
            "doc_idx INTEGER PRIMARY KEY, "
            "doc_id TEXT UNIQUE, "
            "title TEXT, "
            "date TEXT, "
            "source TEXT, "
            "chunk_count INTEGER)"
        )
        con.execute(
            "CREATE TABLE chunks("
            "id INTEGER PRIMARY KEY, "
            "cid TEXT UNIQUE, "
            "doc_idx INTEGER, "
            "char_offset INTEGER, "
            "flags INTEGER, "
            "ztext BLOB)"
        )
        con.execute(
            "CREATE TABLE inv("
            "gram TEXT PRIMARY KEY, "
            "df INTEGER, "
            "comp INTEGER, "
            "postings BLOB) WITHOUT ROWID"
        )
        # Compact gram -> df directory (dense pages, no posting payloads): lets a
        # lookup rank all query trigrams by selectivity with a few cached page
        # reads instead of walking the 6+ GB postings B-tree once per trigram.
        con.execute("CREATE TABLE gdf(gram TEXT PRIMARY KEY, df INTEGER) WITHOUT ROWID")

        con.executemany("INSERT INTO docs VALUES (?,?,?,?,?,?)", docs_rows)
        con.commit()

        # Insert chunks in strict ascending id order
        for wid in range(actual_workers):
            cp = os.path.join(tmpdir, f"c_{wid}.mar")
            if not os.path.exists(cp):
                continue
            with open(cp, "rb") as f:
                while True:
                    try:
                        crows = marshal.load(f)
                    except EOFError:
                        break
                    con.executemany(
                        "INSERT INTO chunks VALUES (?,?,?,?,?,?)",
                        ((rid, cid, doc_id_to_idx[did], off, flags, zt)
                         for rid, cid, did, off, flags, zt in crows),
                    )
            os.remove(cp)
        con.commit()

        # Insert inv in strict ascending lexicographic gram order
        for bi in range(actual_buckets):
            rp = os.path.join(tmpdir, f"r_{bi}.mar")
            if not os.path.exists(rp):
                continue
            with open(rp, "rb") as f:
                irows = marshal.load(f)
            con.executemany("INSERT INTO inv VALUES (?,?,?,?)", irows)
            con.executemany("INSERT INTO gdf VALUES (?,?)", ((r[0], r[1]) for r in irows))
            os.remove(rp)
        con.commit()

        # Build FTS5 trigram index on document titles/sources for fast topic/title substring search
        con.execute(
            "CREATE VIRTUAL TABLE docs_fts USING fts5("
            "title, source, tokenize='trigram', detail='full', content='docs', content_rowid='doc_idx')"
        )
        con.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
        con.commit()

        # Precompute O(1) metadata
        years_valid = sorted(y for y in by_year if y != "(未知)" and y)
        year_range = f"{years_valid[0]}-{years_valid[-1]}" if years_valid else None
        top_sources_sorted = sorted(by_source.items(), key=lambda kv: -kv[1])
        top_docs = sorted(
            (
                {"doc_id": r[1], "title": r[2], "date": r[3], "source": r[4], "chunks": r[5]}
                for r in docs_rows
            ),
            key=lambda d: -d["chunks"],
        )[:200]

        st = os.stat(src_abs)
        meta_rows = [
            ("schema_version", "1"),
            ("total_chunks", str(total_chunks)),
            ("total_docs", str(len(docs_rows))),
            ("total_sources", str(len(by_source))),
            ("data_file", os.path.basename(src_abs)),
            ("data_path", src_abs),
            ("src_size", str(st.st_size)),
            ("src_mtime_ns", str(st.st_mtime_ns)),
            ("year_range", year_range or ""),
            ("top_sources", json.dumps([k for k, _ in top_sources_sorted[:3]], ensure_ascii=False)),
            ("by_source_top200", json.dumps(dict(top_sources_sorted[:200]), ensure_ascii=False)),
            ("by_year", json.dumps(dict(sorted(by_year.items())), ensure_ascii=False)),
            ("top_docs", json.dumps(top_docs, ensure_ascii=False)),
        ]
        con.executemany("INSERT INTO meta VALUES (?,?)", meta_rows)
        con.commit()
        con.close()

        os.replace(tmp_db, db_abs)
        t_total = time.time() - t0
        db_bytes = os.path.getsize(db_abs)
        if verbose:
            print(
                f"[build_fts5] done in {t_total:.2f}s (db={time.time()-t_db0:.2f}s) -> "
                f"{db_abs} ({db_bytes / 1024 / 1024:.1f} MB)",
                flush=True,
            )
        return {
            "chunks": total_chunks,
            "documents": len(docs_rows),
            "sources": len(by_source),
            "unique_trigrams": total_grams,
            "db_path": db_abs,
            "db_bytes": db_bytes,
            "seconds": round(t_total, 2),
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if os.path.exists(tmp_db):
            try:
                os.remove(tmp_db)
            except OSError:
                pass


def add_gdf(db_path: str, *, verbose: bool = True) -> dict:
    """Migrate an existing DB in place: add the compact gdf(gram, df) directory if missing."""
    t0 = time.time()
    con = sqlite3.connect(db_path)
    try:
        have = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdf'").fetchone()
        if have:
            n = con.execute("SELECT COUNT(*) FROM gdf").fetchone()[0]
            return {"db_path": db_path, "gdf_rows": n, "added": False, "seconds": round(time.time() - t0, 2)}
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA cache_size=-512000")
        con.execute("CREATE TABLE gdf(gram TEXT PRIMARY KEY, df INTEGER) WITHOUT ROWID")
        con.execute("INSERT INTO gdf(gram, df) SELECT gram, df FROM inv ORDER BY gram")
        con.commit()
        n = con.execute("SELECT COUNT(*) FROM gdf").fetchone()[0]
    finally:
        con.close()
    info = {"db_path": db_path, "gdf_rows": n, "added": True, "seconds": round(time.time() - t0, 2)}
    if verbose:
        print(f"[build_fts5] gdf added: {n:,} grams in {info['seconds']}s", flush=True)
    return info


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Build SQLite inverted trigram + FTS5 DB for track2-mcp")
    ap.add_argument("--src", default="/home/endmin/dsh/research/ict-corpus-chunks/chunks.jsonl")
    ap.add_argument("--out", default=None, help="Output SQLite DB path (default: <src_dir>/chunks_fts5.db)")
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--buckets", type=int, default=64)
    ap.add_argument("--add-gdf", metavar="DB", default=None,
                    help="Migrate an existing DB in place by adding the compact gram->df table, then exit")
    a = ap.parse_args()
    if a.add_gdf:
        print(json.dumps(add_gdf(a.add_gdf), ensure_ascii=False, indent=2))
        return 0
    out = a.out or os.path.join(os.path.dirname(os.path.abspath(a.src)), "chunks_fts5.db")
    info = build_sqlite_index(a.src, out, workers=a.workers, n_buckets=a.buckets)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
