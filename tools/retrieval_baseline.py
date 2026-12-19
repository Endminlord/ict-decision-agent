"""固定回归样本与运行版本。证据只进入评分端，不传给检索或判定函数。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "evidence" / "retrieval-regression-v1.json"
FIXTURE_SHA = "c8f1a2ae30c14e28eededeef65b7ef2a502f201166608985bbd0eae046d61fa0"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(obj) -> str:
    return sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode())


def load_fixture():
    raw = FIXTURE.read_bytes()
    if sha256(raw) != FIXTURE_SHA:
        raise ValueError("冻结题库已变化，请单独版本化后再做配对")
    return json.loads(raw)


def question(row):
    return row["q"] if "q" in row else row["title"]


def stamp_rows(result: dict, questions: list[dict], layer: str):
    """逐行保留原题和参考项指纹，不能靠截断的题目或数组位置配对。"""
    rows = result["rows"]
    if len(rows) != len(questions) or not rows or result["n"] != len(rows):
        raise ValueError(f"{layer} 题数不一致")
    seen = set()
    for i, (case, row) in enumerate(zip(questions, rows), 1):
        key = case.get("id") or f"{layer}{i:02d}"
        if key in seen or not row["q"] or row["q"] != question(case):
            raise ValueError(f"{layer} 题目重复或错位 {key}")
        seen.add(key)
        row.update(id=key, case_sha256=fingerprint(case))
    result["questions_sha256"] = fingerprint(questions)


def es_version(core, index):
    url = (f"{core.ES}/{index}/_stats?level=shards&filter_path=indices.*.uuid,"
           "indices.*.primaries.docs.count,indices.*.shards.*.seq_no")
    indexes = core.http_get_json(url, headers=core._es_headers(), timeout=5)["indices"]
    if len(indexes) != 1:
        raise ValueError("索引解析不唯一")
    name, stats = next(iter(indexes.items()))
    seq = {}
    for shard, replicas in stats["shards"].items():
        checkpoints = {x["seq_no"]["max_seq_no"] for x in replicas}
        if len(checkpoints) != 1:
            raise ValueError("索引各副本版本不一致")
        seq[shard] = checkpoints.pop()
    return dict(index=name, uuid=stats["uuid"], count=stats["primaries"]["docs"]["count"], seq=seq)


def snapshot(core, indices, *, graph=None, service=None):
    """仅在评测前后取快照。版本缺失或波动时保留结果，禁止作有效对照。"""
    version = {}
    errors = []
    if indices:
        try:
            version["es"] = {i: es_version(core, i) for i in sorted(indices)}
        except Exception:
            errors.append("es_version_unavailable")
        try:
            health = core.http_get_json(core.EMBED.rsplit("/v1/", 1)[0] + "/health", timeout=5)
            version["embed"] = {k: health[k] for k in ("model", "dim", "precision", "max_length", "providers")}
            if health.get("status") != "ok":
                errors.append("embed_unhealthy")
            if health.get("reranker"):
                version["reranker"] = {k: health["reranker"][k] for k in ("model", "precision", "providers")}
        except Exception:
            errors.append("model_version_unavailable")
    if graph is not None:
        try:
            # 对比实际加载时的摘要与当前磁盘。缺装图源不得算完整运行。
            files = graph._resolve_sources()
            disk = {}
            for path in files:
                digest = hashlib.sha256()
                with path.open("rb") as fh:
                    for block in iter(lambda: fh.read(1024 * 1024), b""):
                        digest.update(block)
                disk[path.name] = digest.hexdigest()
            version["graph"] = disk
            loaded = (service.get("graph") if service is not None
                      else graph._get_store().get("stats")) or {}
            if (len(disk) != len(graph.DEFAULT_SOURCES) or loaded.get("bad_lines") != 0
                    or loaded.get("source_sha256") != disk):
                errors.append("graph_version_mismatch")
        except Exception:
            errors.append("graph_version_unavailable")
    if service is not None:
        try:
            db = service["track2_verifier"]
            path = Path(db["db_path"])
            stat = path.stat()
            version["track2"] = dict(chunks=db["chunks"], documents=db["documents"],
                                     bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
            if (db["backend"] != "sqlite" or service["index"] != core.DEFAULT_INDEX
                    or service["indexed_docs"] != db["chunks"] or service["total_chunks"] != db["chunks"]):
                errors.append("track2_version_mismatch")
            model = service["embedding_service"]
            if any(model.get(k) != version["embed"][k] for k in ("model", "dim", "precision")):
                errors.append("model_version_mismatch")
        except Exception:
            errors.append("track2_version_unavailable")
    return version, errors


def options(core):
    return dict(hops=2, top_k=5, graph=os.getenv("GRAPH_BOOST", "on").lower() != "off",
                rerank=os.getenv("RERANK", "on").lower() != "off",
                hybrid=True, index=core.DEFAULT_INDEX, base_min=0.75)


def runtime_issues(result, expected):
    trace = result.get("execution") or {}
    errors = list(trace.get("issues") or [])
    if trace.get("options") != expected:
        errors.append("options_mismatch")
    if trace.get("status") != "ok" or result.get("error"):
        errors.append("execution_incomplete")
    if expected["rerank"] and result.get("rings") and not result.get("rerank_active"):
        errors.append("rerank_inactive")
    return errors
