---
name: table-extract
allowed-tools:
  - bash
description: |
  从 PDF 或已清洗文本提取表格线索，核对页码、表头和行列对应关系后引用。
tags:
  - multimodal
  - table
  - extraction
  - corpus
---

# 从文件中读取表格

先看输入是什么。PDF 原件能保留更多布局信息；只有清洗文本时，先标出疑似表格的位置，不要从一串数字猜出列名。

- **PDF 原件。** 在配置好 PyMuPDF 的环境中运行 `python3 tools/extract-tables.py --pdf <文件.pdf> --out /tmp/tables.jsonl`。默认先尝试表格结构识别，没有候选时再按文本间距识别；也可指定 `--strategy text`。输出按行保存 JSON，包含页码、行列数、Markdown 表格和“表头：值”的文本。抽查合并单元格、单位及行列对应关系。
- **已清洗的文本块。** 运行 `python3 tools/detect-tables.py --src <chunks.jsonl> --out /tmp/tagged.jsonl`。判断依据包括前 120 字是否出现“序号”，或同一段是否有至少三个表头词及数字且不像叙述句。表格标记只用于发现候选；若要引用某行数字，需要核对原文件。

给出结论时保留原文件、页码（有则写）、表头、行名、数值与单位；结构不清楚就报告缺少哪一项。
