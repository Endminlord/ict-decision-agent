---
name: governance-policy-trace
allowed-tools:
  - retrieval_cross_doc
  - retrieval_trace_source
  - retrieval_corpus_stats
description: |
  查找政策依据，按文件和文本块核对引文，说明适用范围、来源与尚缺的证据。
tags:
  - retrieval
  - governance
  - traceability
  - mcp
---

# 从政策问题查到原文

先找文件，再核对它是否真的支持要写的答案。比如，回答“每个场景的申报说明限多少字”时，依据应包含“每个场景”的限定和具体数字，同时标明是哪一份通知。

1. **检索。** 调用 `retrieval_cross_doc(query, hops=2, top_k=5)`。简单问题可用一次检索；如有被引用的文件名，可在一次工具调用内继续追查，总计一至三轮。工具会融合语义与关键词候选、补图谱线索、精排，再检查首轮证据。
2. **先看运行状态。** 工具调用失败、返回顶层 `error` 或 `execution.status == "error"` 时，说明检索服务出错，暂时无法判断资料是否充分。即使故障响应同时带有 `insufficient_evidence: true`，也按故障处理。`degraded` 表示部分环节不可用：查看 `execution.issues`，只用来源仍能核实的材料；若关键材料无法核实，说明缺在哪一步。
3. **再看证据。** 若正常检索返回 `insufficient_evidence: true`，说明这次查询没有找到足够依据，可请读者补充文号、地区或版本。若返回原因是这类问法超出检索支持范围，就说明原因，不把它说成资料不存在。保留工具自己的判定，不用单个分数替代首轮联合判断。
4. **逐条核对出处。** 核对要引用的整句、文件标识、文本块和上下文。图谱关系或高分只是检索线索。即使图谱候选的引文通过核验，要写出“两份文件存在引用、修订或其他关系”，仍需指出原文中明确连接两者的表述。随仓新版的 quote_verification 中，只有 `source_bound: true` 且 `verified: true` 才表示该锚句已在指定来源通过核验。`anchor_span` 是块内左闭右开的字符区间，`char_offset` 是块在文件内的起点。旧平台如不返回绑定状态，则回查指定来源并核对原句，不能把旧的全库命中升级为已绑定。工具核验的锚句可能只是段落的一部分；写入答案的数字、否定、对象、版本和例外都要能在同一出处读到。同一句出现在多份文件时，保留与问题相符的那一份。如果现有正文已足够，无需重复回查；否则可按块号调 `retrieval_trace_source(chunk_id)`。没有找到指定块、没有绑定到指定来源或服务返回错误时，该条不作为已核实引文。
5. **写出读者可以检查的答案。** 先说结论，再列文件标题、适用对象、日期（如有）、短引文和块号。有多个版本就分别列明；缺原文时，直接写明仍需查哪一份文件，不用常识填空。

## 读者问覆盖规模时

普通政策问答不需要调用统计工具。只看本地记录时显式传 `retrieval_corpus_stats(include_services=False)`；省略参数会检查服务。需要完全离线且不写缓存时，直接用随仓已存报告。

- `cleaned_docs` 计清洗记录。`stats_source.chunks` 是文件计数来源：值为 `missing` 时，若返回了 `total_chunks`，该数来自 `track2_verifier.chunks`。这时标作“当前核验器覆盖的块数”，并注明其 `backend`；内存样本不能作为全库总数。文件计数可用时则报告对应文件的文本块数。
- `indexed_docs` 计 Elasticsearch 指定索引的条目。关闭服务检查时没有此字段；查询失败时可能为 `null` 并带 `es_error`。两者都不能写成零。随统计注明查询对象和工具返回的 `checked_at`；它是检查时间，不是语料发布日期。
