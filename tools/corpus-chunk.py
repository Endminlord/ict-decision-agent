#!/usr/bin/env python3
"""政务语料切分与出处标注（《开发设计文档》§4.6 处理流程第 ⑥ 步）——流式，内存安全。

做的事：在原文里找安全断点（段落换行后、句末标点后）→ 贪心取块 → 每块记录**出处锚**
       （doc_id + 原文起始字符偏移 char_offset）→ 输出 chunks.jsonl（供第 ⑦ 步知识库导入）。

关键约束：**块是原文的忠实切片**（chunk == text[char_offset : char_offset+len(chunk)]），
所以出处锚可原样回查。不做 strip、不做 join——首版用「片段 strip + join」拼块，
300 个抽样里 81% 回查不一致，是判据 D3 把它抓出来的。

判据（全过才算 PASS）：
  D1 输出块数 > 0
  D2 每块长度 ∈ [min_len, max_len]
  D3 出处可回查：抽样块按 (doc_id, char_offset) 回源切片，必须与块文本逐字符一致
  D4 幂等：同一输入跑两次，输出 sha256 相同

用法：python3 tools/corpus-chunk.py <clean.jsonl> --out <dir> [--min-len 80] [--target 800] [--max 1200] [--overlap 100] [--sample 300] [--limit N] [--self-test]
"""
import bisect
import hashlib
import json
import multiprocessing
import os
import random
import re
import statistics as st
import sys

try:
    import orjson as _orjson
    def _json_loads(raw):
        return _orjson.loads(raw)
except ImportError:
    def _json_loads(raw):
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        return json.loads(raw)

_BP_RE = re.compile(r"[\n。！？；!?;]")


def breakpoints(text):
    """原文中的安全断点（字符位置，含 0 与 len），O(N) 单遍单调生成。"""
    bps = [0]
    append = bps.append
    for m in _BP_RE.finditer(text):
        append(m.end())
    n = len(text)
    if bps[-1] != n:
        append(n)
    return bps


def chunk_text(text, min_len, target, max_len, overlap):
    """返回 [(chunk_str, start_offset)]；chunk 恒为 text 的忠实切片。"""
    bps = breakpoints(text)
    n = len(text)
    n_bps = len(bps)
    res, start = [], 0
    bisect_left = bisect.bisect_left
    bisect_right = bisect.bisect_right
    while start < n:
        want = start + target
        hi_lim = start + max_len
        i = bisect_left(bps, want)
        if i < n_bps and bps[i] <= hi_lim:
            end = bps[i]
        else:
            j = bisect_right(bps, hi_lim) - 1
            if j >= 0 and bps[j] >= start + min_len:
                end = bps[j]
            else:
                end = hi_lim if hi_lim < n else n
        chunk = text[start:end]
        if len(chunk) >= min_len:
            res.append((chunk, start))
        if end >= n:
            break
        nxt = max(end - overlap, start + 1)
        k = bisect_right(bps, nxt) - 1
        if k >= 0:
            nxt = bps[k]
        start = nxt if nxt > start else end
    return res


def _chunk_doc_record(o, min_len, target, max_len, overlap):
    doc_id, text = o.get("id", ""), o.get("text", "")
    cs = chunk_text(text, min_len, target, max_len, overlap)
    if not cs:
        return None
    title = o.get("title", "")
    date = o.get("date", "")
    source = o.get("source", "")
    out_lines = []
    lens = []
    mismatch = 0
    chars = 0
    dumps = json.dumps
    for i, (c, s) in enumerate(cs):
        clen = len(c)
        if text[s:s + clen] != c:
            mismatch += 1
        chars += clen
        lens.append(clen)
        out_lines.append(dumps({
            "chunk_id": "%s-%04d" % (doc_id, i), "doc_id": doc_id,
            "char_offset": s, "title": title, "date": date,
            "source": source, "text": c}, ensure_ascii=False) + "\n")
    return "".join(out_lines).encode("utf-8"), len(cs), chars, mismatch, lens


def _worker_chunk_batch(args):
    batch, min_len, target, max_len, overlap = args
    buf = bytearray()
    in_docs = out_chunks = no_chunk = chars = mismatch = 0
    lens = []
    for raw in batch:
        s = raw.strip()
        if not s:
            continue
        in_docs += 1
        o = _json_loads(s)
        r = _chunk_doc_record(o, min_len, target, max_len, overlap)
        if r is None:
            no_chunk += 1
        else:
            payload, nc, ch, mm, clens = r
            buf.extend(payload)
            out_chunks += nc
            chars += ch
            mismatch += mm
            lens.extend(clens)
    return bytes(buf), in_docs, out_chunks, no_chunk, chars, mismatch, lens


def _iter_doc_batches(src, min_len, target, max_len, overlap, batch_size=256, limit=0):
    batch = []
    count = 0
    with open(src, "rb") as f:
        for line in f:
            if not line.strip():
                continue
            if limit and count >= limit:
                break
            batch.append(line)
            count += 1
            if len(batch) >= batch_size:
                yield (batch, min_len, target, max_len, overlap)
                batch = []
        if batch:
            yield (batch, min_len, target, max_len, overlap)


def run(src, outdir, min_len, target, max_len, overlap, limit=0, workers=None):
    os.makedirs(outdir, exist_ok=True)
    out_path = os.path.join(outdir, "chunks.jsonl")
    src_bytes = os.path.getsize(src)
    stt = {"source": os.path.basename(src), "source_bytes": src_bytes,
           "params": {"min_len": min_len, "target": target, "max_len": max_len, "overlap": overlap},
           "in_docs": 0, "out_chunks": 0, "docs_without_chunk": 0, "chunk_chars": 0,
           "slice_mismatch": 0, "len_sample": []}
    n_workers = max(1, min(workers or (os.cpu_count() or 1), 24))
    use_mp = n_workers > 1 and src_bytes >= 256 * 1024 and (limit == 0 or limit > 256)

    h = hashlib.sha256()
    with open(out_path, "wb") as fo:
        if use_mp:
            ctx = multiprocessing.get_context("fork")
            with ctx.Pool(processes=n_workers) as pool:
                for payload, n_in, nc, n_no, ch, mm, clens in pool.imap(
                    _worker_chunk_batch,
                    _iter_doc_batches(src, min_len, target, max_len, overlap, 256, limit),
                    chunksize=1,
                ):
                    stt["in_docs"] += n_in
                    stt["out_chunks"] += nc
                    stt["docs_without_chunk"] += n_no
                    stt["chunk_chars"] += ch
                    stt["slice_mismatch"] += mm
                    if len(stt["len_sample"]) < 200000:
                        rem = 200000 - len(stt["len_sample"])
                        stt["len_sample"].extend(clens[:rem])
                    if payload:
                        fo.write(payload)
                        h.update(payload)
        else:
            with open(src, "rb") as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    if limit and stt["in_docs"] >= limit:
                        break
                    stt["in_docs"] += 1
                    o = _json_loads(s)
                    r = _chunk_doc_record(o, min_len, target, max_len, overlap)
                    if r is None:
                        stt["docs_without_chunk"] += 1
                        continue
                    payload, nc, ch, mm, clens = r
                    stt["out_chunks"] += nc
                    stt["chunk_chars"] += ch
                    stt["slice_mismatch"] += mm
                    if len(stt["len_sample"]) < 200000:
                        rem = 200000 - len(stt["len_sample"])
                        stt["len_sample"].extend(clens[:rem])
                    fo.write(payload)
                    h.update(payload)
    ls = sorted(stt.pop("len_sample"))
    stt["chunk_len"] = {"min": ls[0] if ls else None, "median": int(st.median(ls)) if ls else None,
                        "p90": ls[int(len(ls) * .9)] if ls else None, "max": ls[-1] if ls else None}
    stt["chunks_bytes"] = os.path.getsize(out_path)
    stt["chunks_sha256"] = h.hexdigest()
    return stt, out_path


def verify_offsets(src, out_path, sample=300, seed=7):
    """D3：抽样块，回源文件按 (doc_id, char_offset) 切片比对。"""
    rnd = random.Random(seed)
    picks = []
    with open(out_path, "rb") as f:
        for i, line in enumerate(f):
            if i < sample:
                picks.append(_json_loads(line))
            elif rnd.random() < sample / float(i + 1):
                picks[rnd.randrange(sample)] = _json_loads(line)
    want = {}
    for p in picks:
        want.setdefault(p["doc_id"], []).append(p)
    ok = bad = 0
    with open(src, "rb") as f:
        for line in f:
            if not line.strip():
                continue
            o = _json_loads(line)
            did = o.get("id", "")
            if did not in want:
                continue
            t = o.get("text", "")
            for p in want.pop(did):
                if t[p["char_offset"]:p["char_offset"] + len(p["text"])] == p["text"]:
                    ok += 1
                else:
                    bad += 1
            if not want:
                break
    return ok, bad, len(picks)


def self_test():
    import tempfile
    d = tempfile.mkdtemp()
    src = os.path.join(d, "c.jsonl")
    long_text = "第一段内容。" * 60 + "\n" + "第二段内容。" * 60 + "\n短"
    rows = [{"id": "d1", "title": "T1", "date": "2024-01-01", "source": "S", "text": long_text},
            {"id": "d2", "title": "T2", "date": "2024-01-02", "source": "S", "text": "太短"}]
    with open(src, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    s1, p1 = run(src, os.path.join(d, "o1"), 80, 800, 1200, 100)
    ok, bad, n = verify_offsets(src, p1, sample=50)
    s2, p2 = run(src, os.path.join(d, "o2"), 80, 800, 1200, 100)
    s3, p3 = run(src, os.path.join(d, "o3"), 5000, 800, 1200, 100)
    cases = [
        ("N1 切出块且块长在界内", s1["out_chunks"] > 0 and s1["chunk_len"]["min"] >= 80 and s1["chunk_len"]["max"] <= 1200),
        ("N2 出处可回查（切片逐字符一致）", bad == 0 and ok == n and n > 0),
        ("N3 太短文档被丢弃并计数", s1["docs_without_chunk"] == 1),
        ("N4 幂等（两次跑 sha256 相同）", s1["chunks_sha256"] == s2["chunks_sha256"]),
        ("N5 负对照：min_len 调到 5000 → 输出 0 块", s3["out_chunks"] == 0),
    ]
    for name, v in cases:
        print("  %s  %s" % ("PASS" if v else "FAIL", name))
    print("自测：%d/%d 个对照通过" % (sum(1 for _, v in cases if v), len(cases)))
    return 0 if all(v for _, v in cases) else 1


def main():
    argv = sys.argv[1:]
    if "--self-test" in argv:
        return self_test()

    def take(flag, default=None):
        if flag in argv:
            i = argv.index(flag)
            v = argv[i + 1]
            del argv[i:i + 2]
            return v
        return default

    outdir = take("--out")
    min_len = int(take("--min-len", "80"))
    target = int(take("--target", "800"))
    max_len = int(take("--max", "1200"))
    overlap = int(take("--overlap", "100"))
    sample = int(take("--sample", "300"))
    limit = int(take("--limit", "0"))
    workers_s = take("--workers")
    workers = int(workers_s) if workers_s is not None else None
    if not outdir or not argv:
        print(__doc__)
        return 2
    stt, out_path = run(argv[0], outdir, min_len, target, max_len, overlap, limit, workers=workers)
    ok, bad, n = verify_offsets(argv[0], out_path, sample=sample)
    stt.update(offset_ok=ok, offset_bad_sample=bad, sampled=n)
    for k in ("in_docs", "out_chunks", "docs_without_chunk", "chunk_chars", "chunks_bytes",
              "chunks_sha256", "slice_mismatch"):
        print("  %-20s %s" % (k, stt[k]))
    print("  块长 %s" % stt["chunk_len"])
    checks = [("D1 输出块数 > 0", stt["out_chunks"] > 0),
              ("D2 块长均在 [min_len, max_len]", stt["chunk_len"]["min"] >= min_len and stt["chunk_len"]["max"] <= max_len),
              ("D3 抽样出处回查全部一致", bad == 0 and ok == n and n > 0),
              ("D3b 全量切片自检零失配", stt["slice_mismatch"] == 0)]
    for name, v in checks:
        print("  %s  %s" % ("ok " if v else "FAIL", name))
    with open(os.path.join(outdir, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stt, f, ensure_ascii=False, indent=1)
    good = all(v for _, v in checks)
    print("判据：%s（抽样 %d 块，一致 %d，不一致 %d）" % ("PASS %d/%d" % (sum(1 for _, v in checks if v), len(checks)) if good else "FAIL", n, ok, bad))
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
