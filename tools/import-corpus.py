#!/usr/bin/env python3
"""把切分后的语料块导入 Nexent 知识库（POST /indices/{index_name}/documents）。

用法:
  import-corpus.py --index 1-43ce... [--limit 500] [--batch 200] [--offset 0]
                   [--src ict-corpus-chunks/chunks.jsonl] [--host http://localhost:5010]
                   [--defer-refresh] [--checkpoint /tmp/import-corpus.checkpoint]
                   [--dry-run] [--report OUT.json]

特性:
  - 确定性 chunk_id（放入 metadata.chunk_id，配合 ES _id 实现断点续传幂等 upsert）
  - 持久 HTTP 连接复用 + loopback 自动旁路代理
  - --defer-refresh 透传至后端跳过每批 indices.refresh 强刷
  - --checkpoint 每批成功后原子更新断点（供 import-resume.sh 精确续传）

判据（--self-test）：I1 文档字段名契约（content/path_or_url/metadata）I2 分批边界
I3 失败不静默（非 2xx 或 total_indexed != 提交数 → 计失败并记录）
I4 确定性 chunk_id 幂等生成  I5 原子 checkpoint 读写。
"""
import argparse
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SRC = "ict-corpus-chunks/chunks.jsonl"
DEFAULT_HOST = "http://localhost:5010"

_SESSION_LOCAL = threading.local()


def _is_loopback(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _sanitize_es_id(raw_id: str) -> str:
    """Normalize ES _id to strictly URL-safe characters (no /, +, =, whitespace)."""
    s = str(raw_id).strip()
    url_safe = s.replace("/", "_").replace("+", "-").replace("=", "")
    if (
        url_safe
        and url_safe not in {".", ".."}
        and all(ch.isalnum() or ch in "._-" for ch in url_safe)
    ):
        return url_safe
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:24]


def _deterministic_chunk_id(c: dict) -> str:
    """生成跨进程确定性的 URL-safe chunk_id，供 Nexent/ES 幂等写入 _id。"""
    if c.get("chunk_id"):
        return _sanitize_es_id(str(c["chunk_id"]))
    raw = f"{c.get('doc_id', '')}:{c.get('char_offset', c.get('chunk_idx', ''))}:{c.get('text', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def to_doc(c, process_source="corpus-chunk.py"):
    """Nexent 契约：正文放 content（不是 text），元数据放 metadata。

    保持顶层 6 字段不变以兼容 I1 契约，chunk_id 放入 metadata.chunk_id。
    """
    return {
        "content": c["text"],
        "path_or_url": f"{c['doc_id']}.txt",
        "metadata": {
            "title": c["title"],
            "date": c["date"],
            "author": c["source"],
            "process_source": process_source,
            "chunk_id": _deterministic_chunk_id(c),
        },
        "source_type": "text",
        "file_size": len(c["text"]),
        "filename": f"{c['doc_id']}.txt",
    }


def _get_http_session(host: str):
    """每线程持久连接池；回环地址自动绕过环境变量代理。"""
    bypass_proxy = _is_loopback(host)
    cache = getattr(_SESSION_LOCAL, "sessions", None)
    if cache is None:
        cache = {}
        _SESSION_LOCAL.sessions = cache
    if bypass_proxy in cache:
        return cache[bypass_proxy]
    try:
        import requests
        from requests.adapters import HTTPAdapter
        sess = requests.Session()
        sess.trust_env = not bypass_proxy
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        cache[bypass_proxy] = ("requests", sess)
        return cache[bypass_proxy]
    except ImportError:
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if bypass_proxy
            else urllib.request.build_opener()
        )
        cache[bypass_proxy] = ("urllib", opener)
        return cache[bypass_proxy]


def post_batch(host, index, docs, timeout=1800, defer_refresh=False):
    url = f"{host.rstrip('/')}/indices/{index}/documents"
    if defer_refresh:
        url += "?defer_refresh=true"
    kind, client = _get_http_session(host)
    if kind == "requests":
        try:
            req_timeout = (min(10.0, float(timeout)), float(timeout))
            resp = client.post(url, json=docs, timeout=req_timeout)
            if resp.status_code >= 400:
                return {"success": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
            return resp.json()
        except Exception as e:
            return {"success": False, "error": f"{type(e).__name__}: {e}"}

    req = urllib.request.Request(
        url,
        data=json.dumps(docs, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with client.open(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"success": False, "error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:200]}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {e}"}


def _write_checkpoint(path: str, payload: dict) -> None:
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ckpt_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _run_selftest() -> int:
    c1 = {"text": "正文", "doc_id": "abc", "title": "T", "date": "2024-01-01", "source": "S"}
    d = to_doc(c1)
    ok1 = set(d) == {"content", "path_or_url", "metadata", "source_type", "file_size", "filename"}
    ok1b = d["content"] == "正文" and "text" not in d and d["metadata"]["title"] == "T"
    print(("  ok   " if ok1 and ok1b else "  FAIL ") + "I1 文档字段名契约（content 而非 text）")

    n, b = 250, 100
    batches = [(i, min(i + b, n)) for i in range(0, n, b)]
    ok2 = batches == [(0, 100), (100, 200), (200, 250)]
    print(("  ok   " if ok2 else "  FAIL ") + f"I2 分批边界 {batches}")

    ok3 = post_batch("http://127.0.0.1:1", "x", [], timeout=1)["success"] is False
    print(("  ok   " if ok3 else "  FAIL ") + "I3 连接失败不静默（返回 success=False）")

    d2 = to_doc(c1)
    sanitized = _deterministic_chunk_id({"chunk_id": "VleZBlLqAtwJ7OAgS1u2cg4Cz/w+"})
    ok4 = (
        bool(d["metadata"].get("chunk_id"))
        and d["metadata"]["chunk_id"] == d2["metadata"]["chunk_id"]
        and sanitized == "VleZBlLqAtwJ7OAgS1u2cg4Cz_w-"
        and not any(ch in sanitized for ch in "/+=")
    )
    print(("  ok   " if ok4 else "  FAIL ") + f"I4 确定性 URL-safe chunk_id={d['metadata'].get('chunk_id')}")

    ok5 = False
    with tempfile.TemporaryDirectory() as td:
        ckpt = os.path.join(td, "sub", "ckpt.json")
        _write_checkpoint(ckpt, {"src": "chunks.jsonl", "next_offset": 1200})
        loaded = json.load(open(ckpt, encoding="utf-8"))
        ok5 = loaded == {"src": "chunks.jsonl", "next_offset": 1200}
    print(("  ok   " if ok5 else "  FAIL ") + "I5 原子 checkpoint 读写")

    passed = sum(bool(x) for x in (ok1 and ok1b, ok2, ok3, ok4, ok5))
    print(f"自测：{passed}/5 通过")
    return 0 if passed == 5 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", required=False, default="")
    ap.add_argument("--src", default=DEFAULT_SRC)
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--limit", type=int, default=0, help="0 = 全部")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--batch", type=int, default=200)
    ap.add_argument("--process-source", default="corpus-chunk.py",
                    help="写入 metadata.process_source，标明这批语料的产生脚本")
    ap.add_argument("--defer-refresh", action="store_true",
                    help="向后端传递 defer_refresh=true，跳过每批 ES settings/refresh 强刷")
    ap.add_argument("--checkpoint", default="",
                    help="每批成功后原子写入断点 JSON（next_offset）")
    ap.add_argument("--retries", type=int, default=2, help="单批失败重试次数")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default="")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()

    if a.self_test:
        return _run_selftest()

    if not a.index:
        print("必须给 --index（真实索引名，形如 1-<hex>；平台会把知识库显示名改写）", file=sys.stderr)
        return 2

    t0 = time.time()
    n_sub = n_idx = 0
    fails = []
    buf = []
    batch_no = 0
    last_line_idx = a.offset - 1

    def flush(buf, batch_no, end_line_idx):
        nonlocal n_sub, n_idx
        if not buf:
            return batch_no
        if a.dry_run:
            n_sub += len(buf)
            print(f"  [dry-run] 批 {batch_no}: {len(buf)} 条")
            return batch_no + 1

        r = {}
        got = 0
        ok = False
        for attempt in range(max(1, a.retries + 1)):
            r = post_batch(a.host, a.index, buf, defer_refresh=a.defer_refresh)
            got = r.get("total_indexed", 0) if isinstance(r, dict) else 0
            ok = bool(r.get("success")) and got == len(buf)
            if ok:
                break
            if attempt < a.retries:
                time.sleep(min(2.0 * (attempt + 1), 6.0))

        n_sub += len(buf)
        n_idx += got
        print(
            f"  批 {batch_no}: 提交 {len(buf)} / 索引 {got} "
            f"{'ok' if ok else 'FAIL ' + str(r.get('error') or r)[:160]}",
            flush=True,
        )
        if ok:
            _write_checkpoint(
                a.checkpoint,
                {
                    "src": a.src,
                    "index": a.index,
                    "next_offset": end_line_idx + 1,
                    "submitted": n_sub,
                    "indexed": n_idx,
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                },
            )
        else:
            fails.append({
                "batch": batch_no,
                "offset_end": end_line_idx + 1,
                "submitted": len(buf),
                "indexed": got,
                "error": str(r.get("error") or r)[:300],
            })
        return batch_no + 1

    with open(a.src, encoding="utf-8") as f:
        for i, line in enumerate(f):
            if i < a.offset:
                continue
            if a.limit and (n_sub + len(buf)) >= a.limit:
                break
            buf.append(to_doc(json.loads(line), a.process_source))
            last_line_idx = i
            if len(buf) >= a.batch:
                batch_no = flush(buf, batch_no, last_line_idx)
                buf = []
    batch_no = flush(buf, batch_no, last_line_idx)

    dt = time.time() - t0
    summary = {
        "index": a.index,
        "src": a.src,
        "offset": a.offset,
        "submitted": n_sub,
        "indexed": n_idx,
        "failed_batches": len(fails),
        "fails": fails,
        "elapsed_s": round(dt, 1),
        "docs_per_s": round(n_sub / dt, 2) if dt else None,
        "batch": a.batch,
        "defer_refresh": a.defer_refresh,
        "dry_run": a.dry_run,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:900])
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
