#!/usr/bin/env python3
"""rerank.py — cross-encoder 精排（默认 BAAI/bge-reranker-base）。

三级后端优先级（永不炸链）：
  1. HTTP GPU 端点（RERANK_URL，默认 http://127.0.0.1:8792/rerank，带连接池与短超时）
  2. 进程内 CrossEncoder（本地缓存 ~/.cache/huggingface/hub/models--BAAI--bge-reranker-base，local_files_only=True）
  3. 可选跨 venv 本地 worker（仅 RERANK_LOCAL_BRIDGE=on 时启用，兼容 uv 精简运行环境）
降级路径：全部不可用时原样返回输入，主链路零阻塞。

用法：
  python3 tools/rerank.py --selftest            # 纯逻辑自检（不加载模型）
  python3 tools/rerank.py --probe               # 实测打分（优先端点，否则本地模型）
  python3 tools/rerank.py --worker              # stdin/stdout JSON-line 打分 worker
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

MODEL = os.environ.get("RERANK_MODEL", "BAAI/bge-reranker-base")
RERANK_URL = os.environ.get("RERANK_URL", "http://127.0.0.1:8792/rerank").strip()
RERANK_TIMEOUT = float(os.environ.get("RERANK_TIMEOUT", "3.0"))
BASE = Path(__file__).resolve().parent.parent

_HTTP_CLIENT = None
_HTTP_LOCK = threading.Lock()


def _is_loopback(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _post_json(url: str, payload: dict, timeout: float = RERANK_TIMEOUT) -> dict:
    """Pooled HTTP JSON POST bypassing proxy env for loopback URLs."""
    global _HTTP_CLIENT
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    try:
        import httpx
        to = httpx.Timeout(timeout, connect=0.25 if _is_loopback(url) else min(3.0, timeout))
        with _HTTP_LOCK:
            if _HTTP_CLIENT is None:
                _HTTP_CLIENT = httpx.Client(
                    trust_env=not _is_loopback(url),
                    limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                    timeout=to,
                )
        resp = _HTTP_CLIENT.post(url, content=data, headers=headers, timeout=to)
        resp.raise_for_status()
        return resp.json()
    except ImportError:
        pass
    try:
        import requests
        with _HTTP_LOCK:
            if _HTTP_CLIENT is None:
                sess = requests.Session()
                sess.trust_env = not _is_loopback(url)
                _HTTP_CLIENT = sess
        to_req = (0.25 if _is_loopback(url) else min(3.0, timeout), timeout)
        resp = _HTTP_CLIENT.post(url, data=data, headers=headers, timeout=to_req)
        resp.raise_for_status()
        return resp.json()
    except ImportError:
        pass
    req = urllib.request.Request(url, data=data, headers=headers)
    if _is_loopback(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as r:
            return json.load(r)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _extract_http_scores(obj: object, expected_n: int) -> list[float] | None:
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except Exception:
            return None
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("scores"), list) and len(obj["scores"]) == expected_n:
        return [float(x) for x in obj["scores"]]
    results = obj.get("results")
    if isinstance(results, list) and len(results) == expected_n:
        ordered = [0.0] * expected_n
        for i, item in enumerate(results):
            if isinstance(item, dict):
                idx = int(item.get("index", i))
                val = item.get("relevance_score", item.get("score"))
                if 0 <= idx < expected_n and val is not None:
                    ordered[idx] = float(val)
                else:
                    return None
            else:
                ordered[i] = float(item)
        return ordered
    return None


class _WorkerBridge:
    """Optional persistent subprocess bridge to /usr/bin/python3 for isolated venvs."""

    def __init__(self, model: str, python_bin: str = "/usr/bin/python3"):
        self.model = model
        self.python_bin = python_bin
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def _ensure(self) -> subprocess.Popen | None:
        if not os.path.isfile(self.python_bin):
            return None
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                [self.python_bin, str(Path(__file__).resolve()), "--worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        return self._proc

    def score(self, query: str, docs: list[str]) -> list[float] | None:
        with self._lock:
            proc = self._ensure()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return None
            try:
                req = json.dumps({"query": query, "docs": docs, "model": self.model}, ensure_ascii=False)
                proc.stdin.write(req + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    return None
                res = json.loads(line)
                scores = res.get("scores")
                if isinstance(scores, list) and len(scores) == len(docs):
                    return [float(x) for x in scores]
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                self._proc = None
        return None


class Reranker:
    """三级惰性 cross-encoder：HTTP GPU /rerank -> 进程内 CrossEncoder -> 可选 worker。"""

    def __init__(self, model: str = MODEL, rerank_url: str = RERANK_URL):
        self.model_name = model
        self.rerank_url = rerank_url
        self.backend = "none"
        self.available = False
        self.err = ""
        self._ce = None
        self._ce_tried = False
        self._worker: _WorkerBridge | None = None
        self._http_down_until = 0.0
        self._lock = threading.Lock()
        self._probe_backends(load_local=True)

    def _can_http(self) -> bool:
        return bool(self.rerank_url and self.rerank_url.lower() not in ("off", "none", "false"))

    def _load_local_ce(self) -> bool:
        with self._lock:
            if self._ce is not None:
                return True
            if self._ce_tried:
                return False
            self._ce_tried = True
            try:
                from sentence_transformers import CrossEncoder
                try:
                    self._ce = CrossEncoder(self.model_name, max_length=512, local_files_only=True)
                except TypeError:
                    self._ce = CrossEncoder(self.model_name, max_length=512)
                self.backend = "local_cross_encoder"
                self.available = True
                return True
            except Exception as e:
                self.err = f"{type(e).__name__}: {e}"
                return False

    def _probe_backends(self, load_local: bool = False) -> None:
        if self._can_http():
            # Mark HTTP eligible lazily; first real score() checks endpoint with short cooldown
            self.backend = "http"
            self.available = True
        if load_local and os.environ.get("RERANK_DEFER_LOCAL", "1") != "1":
            self._load_local_ce()
        elif os.environ.get("RERANK_LOCAL_BRIDGE", "off").lower() == "on":
            self._worker = _WorkerBridge(self.model_name)
            self.available = True

    def _score_http(self, query: str, docs: list[str]) -> list[float] | None:
        if not self._can_http():
            return None
        now = time.monotonic()
        if now < self._http_down_until:
            return None
        payload = {
            "query": query,
            "documents": docs,
            "texts": docs,
            "model": self.model_name,
        }
        try:
            obj = _post_json(self.rerank_url, payload, timeout=RERANK_TIMEOUT)
            scores = _extract_http_scores(obj, len(docs))
            if scores is not None:
                self.backend = "http"
                self.available = True
                return scores
        except Exception as e:
            self.err = f"{type(e).__name__}: {e}"
            self._http_down_until = now + 30.0
        return None

    def score(self, query: str, docs: list[str]) -> list[float]:
        if not docs or os.environ.get("RERANK", "on").lower() == "off":
            return []
        http_scores = self._score_http(query, docs)
        if http_scores is not None:
            return http_scores
        if self._load_local_ce() and self._ce is not None:
            pairs = [(query, (d or "")[:1500]) for d in docs]
            raw = self._ce.predict(pairs)
            return [float(x) for x in raw]
        if self._worker is None and os.environ.get("RERANK_LOCAL_BRIDGE", "off").lower() == "on":
            self._worker = _WorkerBridge(self.model_name)
        if self._worker is not None:
            w_scores = self._worker.score(query, docs)
            if w_scores is not None:
                self.backend = "worker"
                return w_scores
        self.available = False
        return []


def fuse(rings: list[dict], scores: list[float], top_k: int = 5, cap: float = 0.98) -> list[dict]:
    """重排分与原 RRF 分线性融合（召回不丢，序重排；cap 防精排分压过拒答护栏语义）。

    fused = 0.6 * norm(rerank) + 0.4 * norm(rrf)；norm 用批次内 min-max。
    返回按 fused 降序的前 top_k，ring 增补 via:"rerank"、rrf_score 与原始 rerank_score 留痕。
    """
    if not rings:
        return []
    if len(scores) != len(rings) or not scores:
        return rings[:top_k]
    lo_s, hi_s = min(scores), max(scores)
    rng_s = (hi_s - lo_s) or 1.0
    rrf = [float(r.get("score", 0.0)) for r in rings]
    lo_r, hi_r = min(rrf), max(rrf)
    rng_r = (hi_r - lo_r) or 1.0
    fused = []
    for r, s in zip(rings, scores):
        ns = (s - lo_s) / rng_s
        nr = (float(r.get("score", 0.0)) - lo_r) / rng_r
        out = dict(r)
        out["rrf_score"] = r.get("score")
        out["rerank_score"] = round(float(s), 4)
        out["score"] = round(min(cap, 0.6 * ns + 0.4 * nr), 4)
        out["via"] = "rerank"
        fused.append(out)
    fused.sort(key=lambda x: x["score"], reverse=True)
    return fused[:top_k]


def score_rings(rings: list[dict], query: str, top_k: int | None = None) -> tuple[list[dict], bool]:
    """非破坏性精排打分：保留原始检索 `score`（不因 min-max 虚高），写入 `rerank_score` 并重排。

    用于主检索链路与拒答护栏联合判定：
    - 保留原始 `score` 让共形阈值 `tau=0.8505` 仍工作在真实向量空间；
    - 附加原始 `rerank_score` ∈ [0, 1]（cross-encoder 语义相关性）；
    - 按 `0.55 * rerank_score + 0.45 * dense_score` 排序，把真正贴合的文档（含图谱候选）排在前面。
    返回 `(ranked_rings, rerank_active)`。
    """
    if not rings or os.environ.get("RERANK", "on").lower() == "off":
        return (list(rings[:top_k]) if top_k else list(rings)), False
    r = _get()
    docs = [
        f"{x.get('title') or ''}\n{x.get('content') or x.get('excerpt') or ''}".strip()[:1200]
        for x in rings
    ]
    scores = r.score(query, docs)
    if len(scores) != len(rings):
        return (list(rings[:top_k]) if top_k else list(rings)), False
    ranked = []
    for item, s in zip(rings, scores):
        out = dict(item)
        dense_s = float(out.get("dense_score", out.get("score", 0.0)) or 0.0)
        rs = float(s)
        out["dense_score"] = round(dense_s, 4)
        out["rerank_score"] = round(rs, 4)
        out["_rank_key"] = 0.55 * rs + 0.45 * dense_s
        out["reranked"] = True
        ranked.append(out)
    ranked.sort(key=lambda x: x["_rank_key"], reverse=True)
    for out in ranked:
        out.pop("_rank_key", None)
    if top_k is not None:
        ranked = ranked[:top_k]
    return ranked, True


def rerank(rings: list[dict], query: str, top_k: int = 5) -> list[dict]:
    """主链路入口：可用则精排，不可用恒等返回——调用方零负担。"""
    if not rings or os.environ.get("RERANK", "on").lower() == "off":
        return rings[:top_k] if rings else rings
    r = _get()
    docs = [f"{x.get('title') or ''}\n{x.get('content') or x.get('excerpt') or ''}".strip()[:1200] for x in rings]
    scores = r.score(query, docs)
    if not scores:
        return rings[:top_k]
    return fuse(rings, scores, top_k)


_R: Reranker | None = None
_R_LOCK = threading.Lock()


def _get() -> Reranker:
    global _R
    if _R is None:
        with _R_LOCK:
            if _R is None:
                _R = Reranker()
    return _R


def _worker_loop() -> int:
    from sentence_transformers import CrossEncoder
    cache: dict[str, CrossEncoder] = {}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            m = req.get("model") or MODEL
            if m not in cache:
                try:
                    cache[m] = CrossEncoder(m, max_length=512, local_files_only=True)
                except TypeError:
                    cache[m] = CrossEncoder(m, max_length=512)
            q = req.get("query", "")
            docs = req.get("docs") or []
            scores = [float(x) for x in cache[m].predict([(q, (d or "")[:1500]) for d in docs])] if docs else []
            sys.stdout.write(json.dumps({"scores": scores}) + "\n")
            sys.stdout.flush()
        except Exception as e:
            sys.stdout.write(json.dumps({"error": repr(e), "scores": []}) + "\n")
            sys.stdout.flush()
    return 0


def _selftest() -> int:
    rings = [{"score": 0.83, "chunk_id": "a"}, {"score": 0.91, "chunk_id": "b"},
             {"score": 0.75, "chunk_id": "c"}]
    # 精排把 c 提到第一（语义更贴），融合后顺序应翻转且分不过 cap
    out = fuse(rings, [0.2, 0.3, 0.95], top_k=3)
    assert out[0]["chunk_id"] == "c", out
    assert all(x["score"] <= 0.98 for x in out)
    assert all("via" in x and "rrf_score" in x and "rerank_score" in x for x in out)
    # 分数长度不齐 → 恒等截断
    assert fuse(rings, [0.1], top_k=2)[0]["chunk_id"] == "a"
    # 降级：空 rings
    assert fuse([], []) == []
    # HTTP 响应格式解析校验
    assert _extract_http_scores({"scores": [0.9, 0.1]}, 2) == [0.9, 0.1]
    assert _extract_http_scores({"results": [{"index": 1, "relevance_score": 0.2}, {"index": 0, "relevance_score": 0.8}]}, 2) == [0.8, 0.2]
    assert _extract_http_scores('{"scores": [0.5]}', 1) == [0.5]
    # score_rings 降级时保持原始 score（不虚高）
    old_url = os.environ.get("RERANK_URL")
    old_rerank = os.environ.get("RERANK")
    try:
        os.environ["RERANK"] = "off"
        unchanged, active = score_rings(rings, "test", top_k=2)
        assert not active and len(unchanged) == 2 and unchanged[0]["score"] == 0.83
    finally:
        if old_url is None:
            os.environ.pop("RERANK_URL", None)
        else:
            os.environ["RERANK_URL"] = old_url
        if old_rerank is None:
            os.environ.pop("RERANK", None)
        else:
            os.environ["RERANK"] = old_rerank
    print("selftest-ok")
    return 0


def _probe() -> int:
    r = Reranker()
    q = "先进制造业和现代服务业融合发展的政策要求"
    docs = ["深化先进制造业与现代服务业融合发展，推动两业融合试点。",
            "咖啡豆烘焙温度一般控制在 190-220 摄氏度。",
            "加强新型工业化布局，推进智能制造装备产业链协同。"]
    s = r.score(q, docs)
    if not s:
        print("rerank-unavailable:", r.err or "no backend")
        return 1
    print("probe-scores:", [round(x, 4) for x in s], "model:", r.model_name, "backend:", r.backend)
    print("ranking-ok" if s[0] > s[1] else "ranking-unexpected")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", "--self-test", dest="selftest", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--worker", action="store_true")
    a = ap.parse_args()
    if a.worker:
        raise SystemExit(_worker_loop())
    if a.probe:
        raise SystemExit(_probe())
    raise SystemExit(_selftest())
