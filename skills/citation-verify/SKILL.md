---
name: citation-verify
allowed-tools:
  - verify_quote
  - lookup_chunk
  - list_sources
description: |
  在本地语料中查找引文，核对出处、数字、否定词、限定语和上下文后再引用。
tags:
  - verification
  - citation
  - anti-hallucination
  - mcp
---

# 核对引用的原句与出处

把拟引用的完整句子交给 Track2 的 `verify_quote(quote, max_hits=10, strict=False)`。`hit_count` 是命中块总数；展示的 `hits` 最多为 `max_hits` 条。即使文字命中多次，也要找到指定文件、指定版本中的那一处。

1. **先看能否核实。** 工具调用失败时报告核验故障；引文太短时请补全。若没有命中，说明本次在这份语料没找到可用原句。若 `partial` 为真，先纠正相应风险再查。`verified` 为真时继续核对命中的出处；`verbatim` 与每个命中的匹配方式帮助区分连续原句、规范化匹配和带省略号的引用。
2. **读风险指标。** `omitted_negation` 表示漏掉否定或转折；`dropped_qualifier` 表示漏掉条件、范围或例外；`dangling_comparison` 表示引用在比较词处截断，需补足数字。`long_omission` 或 `unverified_segment` 表示省略过长或某段没有得到核验，应拆开或恢复原句。
3. **看原句语境。** `hits` 中的 `sentence_negation` 是单个命中的布尔字段，结合该命中的 `context_sentence` 检查。普通模式下，非短片段且带此标记的命中比例至少一半时，汇总的 `risk_flags` 才加入 `context_negation`。短片段（规范化后不足 12 字）或常见措辞请补足上下文；选用严格模式可把短片段、泛化用语或有否定语境的命中列为需复核。
4. **核对指定文件。** 用命中里的语料块号调 `lookup_chunk(chunk_id)`，读 `text`、`doc_id`、标题和适用条款，再写出可定位的原句。`char_offset` 是块在文档内的起点，不能直接当成引文起点。若 `found: false`、缺指定版本或原文不支持拟写结论，把它列为待核查；不要用另一份文件里的同句替代。
5. **交付。** 给出“引文、文件与块号、上下文、需要修改的字句”。只有要统计某个主题的语料覆盖时才调 `list_sources(topic="", top=30)`。
