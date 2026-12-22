#!/usr/bin/env python3
"""检索-推理 MCP 服务（retrieval-mcp-server.py）

把「跨文档推理 + GraphRAG + 共形拒答门控 + Track2 全库溯源」以标准 MCP（streamable-http）暴露给 Nexent 智能体。
三个工具（保持契约与 nexent_tool_id 不变）：
  1. retrieval_cross_doc(query, hops, top_k)  单次返回完整验证正文、偏移、元数据、GraphRAG 路径与 Track2 引用核验状态
  2. retrieval_trace_source(chunk_id)         按 ES _id 或语料 chunk_id 回查原文（<1ms SQLite + ES 双通道）
  3. retrieval_corpus_stats()                 O(1) 清单统计（mtime/size 校验，<2ms 本地响应）+ ES/Embed 健康态

核心检索逻辑统一复用 tools/cross-doc-demo.py，消除漂移。
用法: PORT=8793 python retrieval-mcp-server.py
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

try:
    from fastmcp import FastMCP
except ImportError:  # 允许无 fastmcp 的离线自测环境导入工具函数
    class FastMCP:  # type: ignore[no-redef]
        def __init__(self, name: str):
            self.name = name

        def tool(self, fn):
            fn.fn = fn
            return fn

        def run(self, **kwargs):
            raise RuntimeError("fastmcp 未安装，无法启动 HTTP 服务")


REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(os.environ.get("TOOLS_DIR", str(REPO_ROOT / "tools")))
TRACK2_SRC = Path(os.environ.get("TRACK2_SRC", str(REPO_ROOT / "track2-mcp" / "src")))
PORT = int(os.environ.get("PORT", "8793"))
CORPUS = Path(os.environ.get("CORPUS_DIR", "/home/endmin/dsh/research"))
MANIFEST_PATH = Path(os.environ.get("CORPUS_MANIFEST_PATH", str(CORPUS / "corpus-manifest.json")))

# 复用统一检索核心（pooled HTTP / hybrid_search / CONFORMAL_TAU / idf_lexical_coverage / cross_doc_search）
_CORE_PATH = str((TOOLS_DIR / "cross-doc-demo.py").resolve())
_existing_core = sys.modules.get("cross_doc_core")
if _existing_core is not None and os.path.abspath(getattr(_existing_core, "__file__", "")) == _CORE_PATH:
    core = _existing_core
else:
    _spec = importlib.util.spec_from_file_location("cross_doc_core", _CORE_PATH)
    if _spec is None or _spec.loader is None:
        raise RuntimeError(f"无法加载检索核心：{_CORE_PATH}")
    core = importlib.util.module_from_spec(_spec)
    sys.modules["cross_doc_core"] = core
    _spec.loader.exec_module(core)

mcp = FastMCP("retrieval")

# ── Track2 FastQuoteVerifier（<1ms SQLite FTS5 全库核验，惰性单例）───────────
_VERIFIER = None
_VERIFIER_ERR: str | None = None
_VERIFIER_LOCK = threading.Lock()

# ── O(1) 语料统计内存缓存 + 持久化清单 ───────────────────────────────────────
_STATS_CACHE: dict[str, tuple[int, int, int]] = {}
_MANIFEST_LOCK = threading.Lock()


def _as_dict(val: Any) -> dict:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


_FTS5_CANDIDATES = (
    os.environ.get("ICT_TRACK2_FULL_DB", ""),
    os.environ.get("ICT_TRACK2_DB", ""),
    str(CORPUS / "ict-corpus-chunks" / "chunks_fts5.db"),
    "/home/endmin/dsh/data/chunks_fts5.db",
)


def _fts5_db_ready() -> bool:
    return any(p and os.path.isfile(p) for p in _FTS5_CANDIDATES)


def _get_verifier():
    global _VERIFIER, _VERIFIER_ERR
    if _VERIFIER is not None:
        # 若此前因库未建成暂走 memory 15k 兜底，现 chunks_fts5.db 已落盘则自动平滑升级到全库 FTS5
        try:
            if getattr(_VERIFIER, "_backend", None) == "memory" and _fts5_db_ready():
                with _VERIFIER_LOCK:
                    _VERIFIER = None
            else:
                return _VERIFIER
        except Exception:
            return _VERIFIER
    with _VERIFIER_LOCK:
        if _VERIFIER is not None:
            return _VERIFIER
        try:
            src_str = str(TRACK2_SRC)
            if TRACK2_SRC.is_dir() and src_str not in sys.path:
                sys.path.insert(0, src_str)
            from ict_track2_mcp import get_fast_verifier
            _VERIFIER = get_fast_verifier()
            _VERIFIER_ERR = None
        except Exception as exc:
            _VERIFIER_ERR = repr(exc)[:160]
            _VERIFIER = None
        return _VERIFIER


def _quote_anchor(text: str) -> str:
    """选连续原句；保留内部空白，字符位置始终对应原始文本。"""
    cleaned = (text or "").strip()
    if len(cleaned) < 12:
        return ""
    # If an automatic lead sentence occurs twice, prefer a different continuous
    # sentence from the same material. No fallback outside this source or snippet.
    best = first = ""
    for seg in re.split(r'[。；！？\r\n"“”‘’\\]+', cleaned):
        part = seg.strip(" ，,：:")
        if len(part) >= 24:
            candidate = part[:48]
            first = first or candidate
            if cleaned.find(candidate) == cleaned.rfind(candidate):
                return candidate
        if len(part) > len(best):
            best = part
    return first or (best[:48] if len(best) >= 12 else cleaned[:48])


def _key(value):
    # Identifiers are case-sensitive; no fuzzy matches or title-based identities.
    return value.strip() if isinstance(value, str) else ""


def _doc_key(ring):
    explicit = _key(ring.get("doc_id"))
    # The repository importers store <document id>.txt in path_or_url.
    name = urllib.parse.urlsplit(_key(ring.get("path_or_url"))).path.rsplit("/", 1)[-1]
    file_key = name[:-4] if re.fullmatch(r"[A-Za-z0-9_-]+\.txt", name) else ""
    return explicit or file_key, bool(explicit and file_key and explicit != file_key)


def _record_issue(ring, rec, cid):
    if not rec.get("found") or not _key(rec.get("doc_id")) or _key(rec.get("chunk_id")) != cid:
        return "chunk_unconfirmed"
    doc, conflict = _doc_key(ring)
    if ring.get("source_conflict") or conflict or (doc and doc != _key(rec.get("doc_id"))):
        return "document_mismatch"
    if ring.get("via") == "graph" and _key(ring.get("chunk_id")) not in ("", cid):
        return "chunk_mismatch"
    for key in ("version", "version_id", "edition"):
        if ring.get(key) not in (None, "") and ring[key] != rec.get(key):
            return "version_unconfirmed"
    title = rec.get("title") or ""
    if ring.get("title") and ring["title"] != (title[:80] if ring.get("via") == "graph" else title):
        return "title_mismatch"
    if ring.get("date") and str(ring["date"])[:10] != str(rec.get("date") or "")[:10]:
        return "date_mismatch"
    if type(rec.get("char_offset")) is not int or rec["char_offset"] < 0:
        return "offset_unconfirmed"
    if ring.get("via") != "graph" and ring.get("char_offset") is not None:
        if type(ring["char_offset"]) is not int or ring["char_offset"] != rec["char_offset"]:
            return "offset_mismatch"
    if ring.get("content") and ring["content"] != rec.get("text"):
        return "content_mismatch"
    return ""


def _graph_evidence_issue(ring, text):
    # Legacy graph char_offset is a trigger *inside* the block, not its document offset.
    trigger = ring.get("graph_trigger_offset", ring.get("char_offset"))
    evidence = ring.get("evidence")
    if not isinstance(evidence, str) or not evidence:
        return "graph_evidence_missing"
    if trigger is None:
        first = text.find(evidence)
        return "" if first >= 0 and text.find(evidence, first + 1) < 0 else "graph_span_unconfirmed"
    if type(trigger) is not int or not 0 <= trigger < len(text):
        return "graph_trigger_mismatch"
    lo, hi = max(0, trigger - len(evidence) + 1), min(len(text), trigger + len(evidence))
    first = text.find(evidence, lo, hi)
    if first < 0 or text.find(evidence, first + 1, hi) >= 0:
        return "graph_trigger_mismatch"
    return ""


def _enrich_graph_ring_content(ring: dict, verifier) -> None:
    """图谱候选只有在对应块、文件与原句一致时，才补充正文供精排。"""
    if verifier is None or ring.get("via") != "graph":
        return
    cid = _key(ring.get("corpus_chunk_id")) or _key(ring.get("chunk_id"))
    if not cid:
        return
    try:
        rec = _as_dict(verifier.lookup_dict(cid, include_text=True))
        text = rec.get("text") or ""
        if _record_issue(ring, rec, cid) or _graph_evidence_issue(ring, text):
            return
        ring.setdefault("graph_trigger_offset", ring.get("char_offset"))
        ring.update(content=text, content_chars=len(text), excerpt=text[:200],
                    corpus_chunk_id=cid, doc_id=rec["doc_id"], char_offset=rec["char_offset"])
        ring["title"] = ring.get("title") or rec.get("title")
        ring["date"] = ring.get("date") or (rec.get("date") or "")[:10]
        ring["source"] = ring.get("source") or rec.get("source")
    except Exception:
        # The verification step returns a fail-closed status.
        return


def _verify_ring_with_track2(ring: dict, verifier, *, looked_up_record: dict | None = None) -> dict:
    """全库检索提供风险信号；确定出处必须在目标块找到连续原句。"""
    t0 = time.perf_counter()
    out = {"available": verifier is not None, "verified": False, "source_bound": False,
           "verbatim": False, "partial": False, "risk_flags": [], "hit_count": 0,
           "specificity": 0.0, "corpus_chunk_id": None, "doc_id": None, "char_offset": None}
    ring["quote_verification"] = out
    try:
        if verifier is None:
            out["reason"] = "track2_unavailable"
            return ring
        graph = ring.get("via") == "graph"
        anchor = _quote_anchor(str((ring.get("evidence") if graph else
                                   ring.get("content") or ring.get("excerpt")) or ""))
        out["anchor"] = anchor
        if len(anchor) < 6:
            out["reason"] = "anchor_too_short"
            return ring
        qv = _as_dict(verifier.verify_quote(anchor, max_hits=1))
        out.update(partial=bool(qv.get("partial")), risk_flags=list(qv.get("risk_flags") or []),
                   hit_count=int(qv.get("hit_count") or 0), specificity=float(qv.get("specificity") or 0))
        # A corpus key is authoritative even if global top-1 is a duplicate in another file.
        cid = _key(ring.get("corpus_chunk_id")) or (_key(ring.get("chunk_id")) if graph else "")
        if not cid:
            doc, conflict = _doc_key(ring)
            first = _as_dict((qv.get("hits") or [{}])[0])
            # An opaque ES id or matching title/text alone cannot establish provenance.
            # To resolve ES -> corpus require independently matching document and full text;
            # when multiple blocks match also require the independently supplied block offset.
            if (conflict or not doc or doc != _key(first.get("doc_id")) or not ring.get("content")
                    or (out["hit_count"] != 1 and ring.get("char_offset") is None)):
                out["reason"] = "source_unconfirmed"
                return ring
            cid = _key(first.get("chunk_id"))
            if not cid:
                out["reason"] = "chunk_unconfirmed"
                return ring
        # Only the local trace fast path supplies the record it just read on this call.
        # Other callers still look it up; both paths perform the identical binding/risk checks.
        rec = (looked_up_record if looked_up_record is not None else
               _as_dict(verifier.lookup_dict(cid, include_text=True)))
        text = rec.get("text") or ""
        issue = _record_issue(ring, rec, cid)
        if not issue and graph:
            issue = _graph_evidence_issue(ring, text)
        if issue:
            out["reason"] = issue
            return ring
        start = text.find(anchor)
        if start < 0 or text.find(anchor, start + 1) >= 0:
            out["reason"] = "anchor_location_unconfirmed"
            return ring
        # The global report can aggregate many copies. Assess *this* occurrence's
        # context independently so another file cannot hide a qualifier or negation.
        local = _as_dict(verifier.verify_span(text, start, start + len(anchor)))
        out["risk_flags"] = list(dict.fromkeys(out["risk_flags"] + list(local.get("risk_flags") or [])))
        out["partial"] = bool(out["partial"] or local.get("partial") or out["risk_flags"])
        if graph:
            ring.setdefault("graph_trigger_offset", ring.get("char_offset"))
        ring.update(corpus_chunk_id=cid, doc_id=rec["doc_id"], char_offset=rec["char_offset"])
        out.update(source_bound=True, verbatim=True, corpus_chunk_id=cid, doc_id=rec["doc_id"],
                   char_offset=rec["char_offset"], anchor_span=[start, start + len(anchor)],
                   verified=bool(qv.get("verified") and local.get("verified") and not out["partial"]))
        if not out["verified"]:
            out["reason"] = "track2_not_verified"
    except Exception as exc:
        out.update(verified=False, reason="verification_error", error=type(exc).__name__)
    finally:
        out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 3)
    return ring



def _load_manifest() -> dict:
    for p in (MANIFEST_PATH, Path("/tmp/ict-corpus-manifest.json")):
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
    return {}


def _save_manifest(manifest: dict) -> None:
    payload = json.dumps(manifest, ensure_ascii=False, indent=2)
    for p in (MANIFEST_PATH, Path("/tmp/ict-corpus-manifest.json")):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(p)
            return
        except Exception:
            continue


def _fast_line_count(path: Path) -> int:
    cnt = 0
    buf_size = 8 * 1024 * 1024
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(buf_size)
            if not chunk:
                break
            cnt += chunk.count(b"\n")
    return cnt


def _get_corpus_file_count(key: str, data_path: Path, stats_path: Path, count_field: str, bytes_field: str) -> tuple[int | None, str]:
    """O(1) 读取大语料行数：内存缓存 -> manifest (size+mtime) -> stats.json (size) -> 8MB 块兜底。"""
    if not data_path.is_file():
        return None, "missing"
    st = data_path.stat()
    size, mtime_ns = int(st.st_size), int(st.st_mtime_ns)
    mem = _STATS_CACHE.get(key)
    if mem and mem[0] == size and mem[1] == mtime_ns:
        return mem[2], "mem_cache"

    with _MANIFEST_LOCK:
        manifest = _load_manifest()
        entry = manifest.get(key)
        if isinstance(entry, dict) and entry.get("size") == size and entry.get("mtime_ns") == mtime_ns:
            cnt = int(entry["count"])
            _STATS_CACHE[key] = (size, mtime_ns, cnt)
            return cnt, "manifest"

        if stats_path.is_file():
            try:
                sj = json.loads(stats_path.read_text(encoding="utf-8"))
                if int(sj.get(bytes_field, -1)) == size and sj.get(count_field) is not None:
                    cnt = int(sj[count_field])
                    _STATS_CACHE[key] = (size, mtime_ns, cnt)
                    manifest[key] = {"size": size, "mtime_ns": mtime_ns, "count": cnt, "path": str(data_path)}
                    _save_manifest(manifest)
                    return cnt, "stats_json"
            except Exception:
                pass

        cnt = _fast_line_count(data_path)
        _STATS_CACHE[key] = (size, mtime_ns, cnt)
        manifest[key] = {"size": size, "mtime_ns": mtime_ns, "count": cnt, "path": str(data_path)}
        _save_manifest(manifest)
        return cnt, "block_scan"


@mcp.tool
def retrieval_cross_doc(query: str, hops: int = 2, top_k: int = 5) -> dict:
    """跨文档多跳检索：一次返回完整验证正文、字符偏移、doc_id/出处元数据、GraphRAG 路径及 Track2 引用核验状态。
    在 Hop-1 未达共形阈值 τ=0.8505 与词面/精排门控时直接短路拒答（insufficient_evidence=true），不编造答案。
    query 为自然语言问题；hops 1-3；top_k 1-10。"""
    t0 = time.perf_counter()
    trace = core.SearchTrace()
    verifier = trace.call("track2_init", _get_verifier)
    if verifier is None:
        trace.issue("track2_unavailable")
    elif verifier.backend != "sqlite":
        trace.issue("track2_subset")
    try:
        res = core.cross_doc_search(
            query=query, hops=hops, top_k=top_k, index=core.DEFAULT_INDEX,
            excerpt_len=200, trace=trace,
            enrich_ring_fn=(lambda r: _enrich_graph_ring_content(r, verifier)) if verifier else None,
        )
    except Exception as exc:
        # 不把服务故障算作正常拒答，也不把上游请求或配置回显给模型。
        trace.issue((trace.failed_stage or "retrieval") + "_error")
        return {
            "query": query, "insufficient_evidence": True, "insufficient": True,
            "error": type(exc).__name__, "execution": trace.summary(error=True),
            "note": "检索服务异常，暂不能判断证据是否充分，请稍后重试。",
            "rings": [], "levels": [], "dates": [], "date_range": [],
            "rerank_active": False, "grounded_rings": 0, "track2_verified_rings": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
    rings = res.get("rings") or []
    # 拒答短路时仅附带元数据，不做冗余全量校验；通过门控后对全部返回环执行 <1ms Track2 溯源核验
    if not res.get("insufficient_evidence"):
        for r in rings:
            trace.call("track2", _verify_ring_with_track2, r, verifier)
            if r["quote_verification"].get("error"):
                trace.issue("verification_error")
    else:
        for r in rings:
            r.setdefault("quote_verification", {"available": verifier is not None, "skipped": "abstained"})

    verified_count = sum(
        1 for r in rings
        if isinstance(r.get("quote_verification"), dict) and r["quote_verification"].get("verified")
    )
    res["track2_verified_rings"] = verified_count
    res["execution"] = trace.summary()
    res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return res


@mcp.tool
def retrieval_trace_source(chunk_id: str) -> dict:
    """按 chunk_id 回查该块在知识库中的原文与元数据（兼容 ES _id 与语料 corpus chunk_id，附 Track2 溯源核验）。"""
    t0 = time.perf_counter()
    cid = str(chunk_id or "").strip()
    verifier = _get_verifier()

    # 1. 优先尝试 <1ms Track2 本地全库索引（对本体/语料 chunk_id 直接 O(1) 命中）
    if verifier is not None and cid:
        try:
            rec = _as_dict(verifier.lookup_dict(cid, include_text=True))
            if rec.get("found"):
                text = rec.get("text") or ""
                out = {
                    "found": True,
                    "chunk_id": cid,
                    "corpus_chunk_id": rec.get("chunk_id") or cid,
                    "doc_id": rec.get("doc_id"),
                    "char_offset": rec.get("char_offset"),
                    "title": rec.get("title"),
                    "date": (rec.get("date") or "")[:10],
                    "source": rec.get("source"),
                    "path_or_url": rec.get("doc_id"),
                    "content_chars": len(text),
                    "content": text,
                    "backend": "track2_fast_lookup",
                }
                _verify_ring_with_track2(out, verifier,
                                         looked_up_record=rec if rec.get("chunk_id") == cid else None)
                out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
                return out
        except Exception:
            pass

    # 2. 查询 ES 文档（针对 ES 自动生成的 _id，含 URL 编码防 `/` 等字符 400），再用 Track2 补齐 corpus_chunk_id 与 char_offset
    try:
        hdrs = {"Authorization": "ApiKey " + core.ES_KEY} if core.ES_KEY else {}
        es_doc_id = urllib.parse.quote(cid, safe="")
        d = _as_dict(core.http_get_json(f"{core.ES}/{core.DEFAULT_INDEX}/_doc/{es_doc_id}", headers=hdrs, timeout=15.0))
    except Exception as exc:
        return {
            "found": False,
            "chunk_id": cid,
            "error": repr(exc)[:160],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    if not d.get("found"):
        return {"found": False, "chunk_id": cid, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)}

    s = _as_dict(d.get("_source"))
    body = s.get("content") or ""
    locator = core.source_locator(s)
    out = {
        "found": True,
        "chunk_id": cid,
        "corpus_chunk_id": None,
        "doc_id": None,
        "char_offset": None,
        **locator,
        "title": locator.get("title"),
        "date": (locator.get("date") or "")[:10],
        "source": s.get("process_source"),
        "path_or_url": s.get("path_or_url"),
        "file_size": s.get("file_size"),
        "content_chars": len(body),
        "content": body,
        "backend": "elasticsearch",
    }
    _verify_ring_with_track2(out, verifier)
    out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return out


@mcp.tool
def retrieval_corpus_stats(include_services: bool = True) -> dict:
    """O(1) 返回知识库与语料统计（基于 size/mtime 清单校验 <2ms），以及 ES / embedding 健康状态。"""
    t0 = time.perf_counter()
    out: dict[str, Any] = {"index": core.DEFAULT_INDEX}

    t_m = time.perf_counter()
    cleaned, clean_src = _get_corpus_file_count(
        "clean",
        CORPUS / "ict-corpus-clean/clean.jsonl",
        CORPUS / "ict-corpus-clean/stats.json",
        "out_records",
        "clean_bytes",
    )
    chunks, chunks_src = _get_corpus_file_count(
        "chunks",
        CORPUS / "ict-corpus-chunks/chunks.jsonl",
        CORPUS / "ict-corpus-chunks/stats.json",
        "out_chunks",
        "chunks_bytes",
    )
    if cleaned is not None:
        out["cleaned_docs"] = cleaned
    if chunks is not None:
        out["total_chunks"] = chunks
    out["manifest_ms"] = round((time.perf_counter() - t_m) * 1000, 3)
    out["stats_source"] = {"clean": clean_src, "chunks": chunks_src}

    verifier = _get_verifier()
    if verifier is not None:
        try:
            vs = _as_dict(verifier.stats())
            out["track2_verifier"] = {"available": True, **vs}
            if "total_chunks" not in out and vs.get("chunks"):
                out["total_chunks"] = vs["chunks"]
        except Exception as exc:
            out["track2_verifier"] = {"available": False, "error": repr(exc)[:120]}
    else:
        out["track2_verifier"] = {"available": False, "error": _VERIFIER_ERR}

    if include_services:
        try:
            hdrs = {"Authorization": "ApiKey " + core.ES_KEY} if core.ES_KEY else {}
            es_cnt = _as_dict(core.http_get_json(f"{core.ES}/{core.DEFAULT_INDEX}/_count", headers=hdrs, timeout=2.0))
            out["indexed_docs"] = es_cnt.get("count")
        except Exception as exc:
            out["indexed_docs"] = None
            out["es_error"] = repr(exc)[:120]

        if os.environ.get("GRAPH_BOOST", "on").lower() != "off":
            try:
                store = core._get_graph_mod()._get_store()
                out["graph"] = {"ok": store.get("ok", False), **store.get("stats", {})}
            except Exception:
                out["graph"] = {"ok": False}
        embed_health_url = core.EMBED.rsplit("/v1/", 1)[0] + "/health"
        try:
            h = _as_dict(core.http_get_json(embed_health_url, timeout=2.0))
            rerank_info = h.get("reranker")
            out["embedding_service"] = {
                "status": h.get("status"),
                "model": h.get("model"),
                "dim": h.get("dim"),
                "precision": h.get("precision"),
                "rerank": bool(rerank_info or h.get("rerank")),
            }
            if isinstance(rerank_info, dict):
                out["embedding_service"]["reranker"] = rerank_info
        except Exception as exc:
            out["embedding_service"] = {"status": "unreachable", "error": repr(exc)[:120]}

    out["checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 3)
    return out


def _self_test() -> int:
    # 1. 测试 O(1) corpus stats manifest（首次读 stats.json/建表，第二次命中 mem_cache/manifest 且 <2ms）
    fn_stats = getattr(retrieval_corpus_stats, "fn", retrieval_corpus_stats)
    s1 = fn_stats(include_services=False)
    s2 = fn_stats(include_services=False)
    assert isinstance(s1, dict) and isinstance(s2, dict)
    assert s2["manifest_ms"] < 5.0, f"manifest too slow: {s2}"
    if (CORPUS / "ict-corpus-chunks/chunks.jsonl").is_file():
        assert s2.get("total_chunks") == 1864451, s2
        assert s2.get("cleaned_docs") == 692698, s2
    # 2. 测试 _as_dict 防 AttributeError
    assert _as_dict('{"a": 1}') == {"a": 1}
    assert _as_dict("not json") == {}
    assert _as_dict({"b": 2}) == {"b": 2}
    # 3. 测试 _quote_anchor 与 ES _id URL 编码
    anc = _quote_anchor("第一条 为了持续优化营商环境，激发市场主体活力，制定本条例。")
    assert len(anc) >= 12, anc
    assert urllib.parse.quote("VleZBlLqAtwJ7OAgS1u2cg4Cz/w=", safe="") == "VleZBlLqAtwJ7OAgS1u2cg4Cz%2Fw%3D"
    print(f"retrieval-mcp-server selftest-ok (manifest_ms={s2['manifest_ms']}, total_chunks={s2.get('total_chunks')})")
    return 0


def _warmup_async() -> None:
    def _run():
        try:
            fn_stats = getattr(retrieval_corpus_stats, "fn", retrieval_corpus_stats)
            fn_stats(include_services=False)
        except Exception:
            pass
        try:
            gr = core._get_graph_mod()
            if gr is not None:
                gr._get_store()
        except Exception:
            pass
        _get_verifier()

    t = threading.Thread(target=_run, daemon=True)
    t.start()


if __name__ == "__main__":
    if "--self-test" in sys.argv or "--selftest" in sys.argv:
        raise SystemExit(_self_test())
    _warmup_async()
    mcp.run(transport="http", host="0.0.0.0", port=PORT, path="/mcp")
