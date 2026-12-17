---
name: table-extract
allowed-tools:
  - bash
description: |
  表格抽取工作流：将 PDF 原件或纯文本语料中的清单、指标表、责任分工表还原为结构化行列与线性化文本。
tags:
  - multimodal
  - table
  - extraction
  - corpus
---

# 表格抽取工作流

## 目标
还原文档表格的行列结构与线性化表头标记，避免纯文本打平丢失对应关系。

## 双通道与执行命令
- **PDF 原件（高精矢量线检测）**：
  `python3 tools/extract-tables.py --pdf <文件.pdf> --out /tmp/tables.md`（无矢量线时加 `--strategy text`；自测 `--self-test` 10/10）
- **已清洗纯文本语料（保守结构识别）**：
  `python3 tools/detect-tables.py --src <chunks.jsonl> --out /tmp/tagged.jsonl`（自测 `--self-test` 9/9）

## 识别判据与约束
- 纯文本仅认定两类强结构证据：① 前 120 字含「序号」；② 表头词 ≥3 且同段紧跟数字（宁少判不造假）。
- 线性化输出须保留 `| 列1 | 列2 |` 结构标记；PDF 合并单元格仅保留左上角值；换行业时须更新表头词表。
