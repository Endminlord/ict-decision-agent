---
name: governance-policy-trace
allowed-tools:
  - retrieval_cross_doc
  - retrieval_trace_source
  - retrieval_corpus_stats
description: |
  面向政务/政策法规语料的「检索-推理-溯源」工作流：单步多跳检索定位文件并自带出处与引文核验，
  逐条核对后成文；证据不足时必须明确拒答，不得用模型记忆补答。
tags:
  - retrieval
  - governance
  - traceability
  - mcp
---

# 政策法规检索与溯源工作流

## 目标
基于语料库真实原文片段作答并附可回查出处；证据不足时明确拒答，禁止编造。

## 工具契约
- `retrieval_cross_doc(query, hops=2, top_k=5)`：单步完成混合召回 + GraphRAG/实体跳 + 重排 + 拒答门控，直接返回每条命中的完整 `content`、`chunk_id`/`corpus_chunk_id` 与 `quote_verification`。
- `retrieval_trace_source(chunk_id)`：按 `chunk_id` 回查原文块；**仅作按需兜底**。
- `retrieval_corpus_stats()`：获取语料与 ES 索引统计（按需说明数据口径时调用一次）。

## 执行步骤
1. **单步检索**：优先调用 1 次 `retrieval_cross_doc(query, hops=2, top_k=5)`（简单事实题设 `hops=1` 更快）。
2. **拒答门控**：若 `insufficient_evidence == true`、`max_score < 0.75` 或命中全部 `grounded == false` ⇒ **立即停止**，明确回答「语料库中没有找到足够依据」并给出可改问方向。
3. **溯源直通（禁止逐条空转回查）**：`retrieval_cross_doc` 若已返回完整 `content` 与 `corpus_chunk_id`（或 `quote_verification.verified == true`），**直接校验引用，不要重复调用 `retrieval_trace_source`**；仅当个别核心条目的原文被截断、`corpus_chunk_id` 缺失或需核对邻接上下文时，才按需补调 `retrieval_trace_source(chunk_id)`（建议不超过 2 次），回查 `found == false` 的条目禁止写入结论。
4. **成文**：按模板输出，末尾附引用块清单。

## 成文模板
```
结论：<一句话>
依据（按时间排序）：
- <date> <title>（<发文机关 / 国家|省级|市级|媒体>）：<作用>  [chunk_id]
制度沿革：<上位文件> → <落实文件> → …
引用块清单：
- chunk_id / title / date
数据来源：<说明 indexed_docs 与 cleaned_docs 口径差异>
```

## 约束
- `grounded=false` 的高分命中不得作为依据。
- `indexed_docs`（ES 索引文档数）与 `cleaned_docs`（清洗后文档数）口径不同，引用时须标明。
- 换行业时只改查询词与领域文案，不改流程与工具名。
