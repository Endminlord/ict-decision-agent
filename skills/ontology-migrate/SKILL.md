---
name: ontology-migrate
allowed-tools:
  - bash
description: |
  换行业迁移工作流：验证「换行业只换词表、抽取代码零改动」的本体迁移链路与可执行判据。
  适用于制造、医疗、金融等新领域冷启动及跨行业复用验证。
tags:
  - ontology
  - migration
  - cross-domain
  - verification
---

# 换行业迁移工作流

## 目标
用哈希校验与自动化迁移脚本证明：**抽取引擎代码零改动，迁移效果完全来自行业词表**。

## 文件分工
- `ontology/schema.json` / `ontology/build.py` / `ontology/align.py` / `ontology/reason.py`：**跨行业不变**
- `ontology/terms.<行业>.zh.json`：**唯一随行业替换的词表**

## 执行步骤
1. **记录代码基线哈希**（仓库根目录执行）：
   `sha256sum ontology/schema.json ontology/build.py ontology/align.py ontology/reason.py`
2. **准备新行业词表**：复制 `ontology/terms.governance.zh.json` 为 `ontology/terms.<行业>.zh.json`，替换 `doc_suffixes*`、`org_suffixes`、`org_bad_infix`、`*_verbs`、`region_names`、`concept_seeds`。
3. **执行抽取**：
   `python3 ontology/build.py --src <新行业语料.jsonl> --limit 2000 --terms ontology/terms.<行业>.zh.json --out /tmp/new.jsonl --loose-out /tmp/new-loose.jsonl`
4. **一键迁移验证（7 项检查）**：`bash tools/verify-migration.sh`
5. **复核零改码**：再次运行第 1 步 `sha256sum`，四个文件须逐字节一致。

## 验收判据
- 四核心文件迁移前后 `sha256` 完全一致；`provenance_failed == 0`；`reason.py --self-test` 全过。
- 新行业词表产出三元组数显著高于政务词表在同语料上的产出。
- 机关词避免单字后缀泛化（须配 `org_bad_infix`）；地名使用 `region_names` 白名单以保精度。
