---
name: citation-verify
allowed-tools:
  - verify_quote
  - lookup_chunk
  - list_sources
description: |
  引用回查工作流：逐字核对引文真实性，并检测否定词丢失、限定语缺失与跨段拼接三类语义风险。
  适用于成稿前事实核查与反幻觉审计。
tags:
  - verification
  - citation
  - anti-hallucination
  - mcp
---

# 引用回查工作流

## 目标
核验引文是否忠于原文——不仅查「在不在」，更查「否定词/限定语有无被改写」。

## 工具（track2-mcp）
- `verify_quote(quote, max_hits=10, strict=False)`：核对逐字命中与 `risk_flags`。
- `lookup_chunk(chunk_id)`：按 `chunk_id` 回查完整原文。
- `list_sources(topic, top=10)`：统计主题语料覆盖与来源分布。

## 执行步骤
1. **核验引文**：调用 `verify_quote(quote)`（若返回已含命中 `snippet`/原文片段则直接结合第 2 步核对）。
   - `verified == true` → 进入第 2 步
   - `verified == false` 且 `partial == true` → 暂停并排查 `risk_flags`
   - `verified == false` 且 `hit_count == 0` → 判为查不到
2. **核查 `risk_flags`**：
   - `omitted_negation` → 丢掉否定词（**语义反转**），必须补全
   - `dropped_qualifier` → 丢掉限定语（**范围放大**），必须补全
   - `long_omission` → 省略跨度过大（**跨段拼接**），须拆分引用
   - `sentence_negation` → 所在句否定比例 ≥50%，结合 `sentence_example` 复核
3. **回查原文**：对缺乏完整上下文的关键命中按需调 `lookup_chunk(chunk_id)`，`found == false` 不得引用。
4. **按模板报告**：输出 `引用 / 结论 / 命中 / 风险 / 原文（回查）/ 建议`。

## 约束
- `len(quote) < 12` 的短引文易触发限定语误报，需结合 `fragment` 补上下文复核。
- 本技能仅判定原文忠实度，不做跨条逻辑推论。
