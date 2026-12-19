#!/usr/bin/env python3
"""走真实 MCP 协议复核冻结题、原文 ID、风险与旧链接，无外部生成模型调用。"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import runpy
import statistics
import time
from collections import Counter
from pathlib import Path

import retrieval_baseline as baseline


def compare_binding(case, ring):
    """独立的历史真值与当前结果比较，不调用被测端的任何定位函数。"""
    reasons = []
    body = ring.get("content") or ""
    doc = case["chunk"].rsplit("-", 1)[0]
    if ring.get("path_or_url") != doc + ".txt" or baseline.sha256(body.encode()) != case["sha256"]:
        reasons.append("source_changed")
    expected = {"doc_id": doc, "corpus_chunk_id": case["chunk"], "char_offset": case["offset"]}
    qv = ring.get("quote_verification") or {}
    if any(ring.get(k) != v or qv.get(k) != v for k, v in expected.items()):
        reasons.append("wrong_binding")
    if not qv.get("available") or qv.get("error") or not qv.get("hit_count"):
        reasons.append("verification_missing")
    if not set(case["risks"]).issubset(qv.get("risk_flags") or []):
        reasons.append("lost_risk")
    if (case["risks"] or not case["old_verified"]) and qv.get("verified"):
        reasons.append("unsafe_promotion")
    return reasons


def summarize(rows):
    times = sorted(x["ms"] for x in rows)
    return dict(n=len(rows), p50_ms=round(statistics.median(times), 3),
                p95_ms=times[math.ceil(len(times) * 0.95) - 1],
                errors=sum(bool(r.get("error")) for r in rows))


async def run(client, core, fixture):
    before = time.perf_counter()
    expected = baseline.options(core)
    graph = core._get_graph_mod() if expected["graph"] else None
    invalid, failed = [], []
    data = fixture["layers"]
    refs = {(b["id"], b["es"]): b for b in fixture["bindings"]}
    if len(refs) != len(fixture["bindings"]):
        raise ValueError("重复出处基准键")

    async def call(tool, **kw):
        try:
            response = (await client.call_tool(tool, kw)).data
            if not isinstance(response, dict):
                raise ValueError("invalid_response")
            return response
        except Exception as exc:
            return {"error": type(exc).__name__}

    async def snapshot():
        stats = await call("retrieval_corpus_stats")
        version, issues = baseline.snapshot(core, {core.DEFAULT_INDEX}, graph=graph, service=stats)
        invalid.extend(issues)
        if version.get("graph") != fixture["graph"]:
            invalid.append("graph_differs_from_fixture")
        if not expected["graph"] or not expected["rerank"] or "reranker" not in version:
            invalid.append("full_mode_required")
        return version, stats.get("readiness")

    start, ready = await snapshot()
    rows, actual, traces, history = [], [], [], []
    seen = Counter()
    cases = [q for pair in zip(data["M"], data["X"]) for q in pair] + data["N"]
    for case in cases:
        key = case["id"]
        t = time.perf_counter()
        result = await call("retrieval_cross_doc", query=case["q"], hops=2, top_k=5)
        ms = round((time.perf_counter() - t) * 1000, 3)
        issues = baseline.runtime_issues(result, expected)
        invalid.extend(f"{key}:{tag}" for tag in issues)
        row = dict(id=key, q=case["q"], ms=ms, error=result.get("error"),
                   execution=result.get("execution"), refused=result.get("insufficient_evidence"),
                   verified=result.get("track2_verified_rings"), score=result.get("max_score"))
        rows.append(row)
        rings = result.get("rings") or []
        if key.startswith("N"):
            # 近域压力题是诊断集，单列误放，不修改冻结 M/X 判据。
            row["constraint"] = case["constraint"]
            row["contains"] = sum(case["constraint"] in ((r.get("title") or "") + (r.get("content") or ""))
                                  for r in rings)
            continue
        if key.startswith("X"):
            if row["refused"] is not True:
                failed.append(key + ":expected_refusal")
            continue
        span = len(result.get("levels", [])) >= 2 or len(result.get("dates", [])) >= 2
        if row["refused"] is not False or not span or not result.get("grounded_rings"):
            failed.append(key + ":chain_failed")
        for r in rings:
            if r.get("via") != "hybrid":
                continue
            ident = (key, r["chunk_id"])
            seen[ident] += 1
            problems = compare_binding(refs[ident], r) if ident in refs else ["unexpected_ring"]
            actual.append(dict(id=key, es=ident[1], chunk=r.get("corpus_chunk_id"),
                               risks=(r.get("quote_verification") or {}).get("risk_flags"),
                               problems=problems))
            failed.extend(f"{key}:{tag}" for tag in problems)
    if seen != Counter(refs.keys()):
        failed.append("ring_set_changed")
    for case in {v["es"]: v for v in refs.values()}.values():
        r = await call("retrieval_trace_source", chunk_id=case["es"])
        problems = compare_binding(case, r)
        if r.get("found") is not True or r.get("chunk_id") != case["es"]:
            problems.append("not_found")
        traces.append(dict(es=case["es"], problems=problems))
        failed.extend(f"trace:{tag}" for tag in problems)
    for h in fixture["history"]:
        r = await call("retrieval_trace_source", chunk_id=h["id"])
        ok = (r.get("found") is True and r.get("chunk_id") == h["id"]
              and r.get("resolved_chunk_id", r.get("chunk_id")) == h["canonical"]
              and r.get("title") == h["title"] and r.get("path_or_url") == h["doc"]
              and r.get("doc_id") == h["doc"][:-4] and r.get("corpus_chunk_id")
              and baseline.sha256((r.get("content") or "").encode()) == h["current_sha256"])
        history.append(dict(id=h["id"], ok=bool(ok), chunk=r.get("corpus_chunk_id")))
        if not ok:
            failed.append("history:unresolved")
    # ES 近似检索的实时候选可能波动。固定的 201 条全部独立回查，
    # 按原出现次数计分；实时集合差异另外保留，不能靠取交集通过。
    by_es = {r["es"]: r["problems"] for r in traces}
    replay_ok = sum(not by_es[b["es"]] for b in fixture["bindings"])
    end, ready_after = await snapshot()
    if start != end:
        invalid.append("source_version_changed")
    summary = {layer: summarize([r for r in rows if r["id"][0] == layer]) for layer in "MXN"}
    summary.update(frozen_aligned=replay_ok, expected=len(refs),
                   live_aligned=sum(not r["problems"] for r in actual), live_count=len(actual),
                   same_candidates=seen == Counter(refs.keys()),
                   traces_ok=sum(not r["problems"] for r in traces),
                   history_ok=sum(r["ok"] for r in history),
                   near_unsupported=sum(r["refused"] is False and not r["contains"]
                                        for r in rows if r["id"][0] == "N"),
                   elapsed_s=round(time.perf_counter() - before, 3))
    return dict(fixture=baseline.FIXTURE_SHA, sources=start, options=expected,
                readiness=[ready, ready_after], valid=not invalid, passed=not failed and not invalid,
                invalid=sorted(set(invalid)), failures=dict(Counter(failed)), summary=summary,
                rows=rows, bindings=actual, traces=traces, history=history)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--in-process", action="store_true", help="用本地代码走内存 MCP，仍访问实际索引和模型")
    ap.add_argument("--url", default="http://127.0.0.1:8793/mcp")
    args = ap.parse_args()
    from fastmcp import Client
    fixture = baseline.load_fixture()
    module = runpy.run_path(str(baseline.ROOT / "mcp" / "retrieval-mcp-server.py"))
    async with Client(module["mcp"] if args.in_process else args.url, timeout=90) as client:
        report = await run(client, module["core"], fixture)
    report["entry"] = "mcp_memory" if args.in_process else "mcp_http"
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("entry", "valid", "passed", "summary", "invalid", "failures")},
                     ensure_ascii=False))
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
