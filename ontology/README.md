# 本体：关系如何产生，怎样对照复验

[build.py](build.py) 根据[类型定义](schema.json)和行业词表，在文本块中提出关系候选，保留触发文字和位置。换行业时可先换词表，在同一语料和输入顺序下比较两次输出，再由熟悉业务的人核查候选含义。[离线复跑指南](../docs/reproduce.md)给出完整命令。

12 月使用 [489 份制造业公开资料](../ict-corpus-manufacturing-real/) 的 2,109 个块，在原始顺序下运行。制造业词表产生 765 条严格候选，政务词表产生 822 条。这里统计程序提取了多少条候选；正确率需要独立人工标签。

## 候选的来源审核

抽取仍保留全部候选及其顺序。来源标识缺失、或者 200 字引文窗口无法覆盖关系动词与完整文件名时，程序保留原置信度及引文，将审核状态设为 `pending`，并给出 `review_reason`。通过 `--pending-out` 可导出需复核的候选。

运行 `python3 -B ontology/test_review_provenance.py` 可检查缺少来源 ID、引文截断与正常短句。当同一句出现多个文件、不同分句分别描述修订或废止等动作时，程序也会把有分句归属疑问的候选转待审。运行 `python3 -B ontology/test_clause_review.py` 对照两套行业词表；其中包含多个文件同时废止的正例。[真实政策对照](../evidence/ontology-scope-20261222/README.md)保留三份公开文档、六项检查的修复前后结果（4/6 → 6/6）。

对于书名相邻的显式否定动作（例如“未废止”），保留候选并转待审。运行 `python3 -B ontology/test_direct_negation_review.py`，可检查三类动词的正反例、不同目标和双重否定等对照。

离线关系推理器 [reason.py](reason.py) 按置信度与审核状态筛选可建链的边。明确待审、拒绝或未知状态的候选留在原文件中，但不能进入结论链；未带状态的历史输入可继续回放，输出单列 `legacy_unmarked`。运行 `python3 -B ontology/test_reason_review.py` 可验证这些情况。对同一批 2,109 块制造业输入，严格候选总数仍为 765；此前关系推理纳入的 747 条引用记录经审核过滤后为 724 条。

**分轮审核。** [review.py](review.py) 的 `--accept medium --limit 10` 只确认前 10 条中置信度为 medium 的候选。用 `--predicate`、`--confidence` 或 `--limit` 缩小批次时，`--sort suspicious` 决定先审谁，所有尚未决定的行按原输入顺序写入 `--defer`。每轮为确认、拒绝、待审结果分别指定新的输出文件，下一轮从上轮的待审文件继续。`--limit` 接受正整数。运行 `python3 -B ontology/test_review_scope.py` 可复验重复行、排序和分轮接续。

## 本目录的历史批次

[prune-report.json](prune-report.json) 记录一次历史过滤实验，输入是 **202,553 条边**，报告所列两个完整判定文件为 `judged-subject-full.jsonl` 和 `judge-cache-object.jsonl`。仓库分发的同名 [triples-governance.jsonl](triples-governance.jsonl) 只有 **12,594 条记录**；两份完整判定输入没有随仓发布。要复算这份历史报告，须取得同一批次的三份完整输入。要在当前仓库验证程序，请使用公开制造业语料和离线命令。

[gen-mfg-corpus.py](gen-mfg-corpus.py) 生成的 [25 块合成数据](../ict-corpus-manufacturing/) 用于演示换词表操作；它与真实资料的结果应分别记录。
