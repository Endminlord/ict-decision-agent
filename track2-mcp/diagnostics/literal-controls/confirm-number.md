# 按文号查档案原件

普通主题搜索适合找相近材料。要核对某个完整发文字号，可从仓库根目录显式运行：

```sh
python3 -I -B track2-mcp/scripts/confirm_archive_number.py '财税〔2018〕38号'
```

命令一次顺序读取公开制造业的 489 行归档，先要求 `pcode` 整串一致，再检查同一条中国政府网档案内与标题相连的文首编号或带标签的发文字号。成功时给出原件链接和以 Unicode 字符计数的半开区间。正文提到另一个文号不能当作该文的发文字号。

- `source_confirmed`：定位到一行档案的原件文号。
- `multiple_source_rows`：多行档案通过核对，逐条列出。例如 `农办经〔2018〕3号` 有两个不同的发布页。
- `metadata_only`：有这个目录文号，目前没有符合上述格式的原件定位。例如 `工信厅联企业函〔2022〕208号` 的档案短标题使用“两部门”，原件文首写出机关全称。
- `not_in_archive_metadata`：这批归档的文号字段中没有该串。
- `unsupported_number_format`：请使用“中文机关简称〔四位年〕数字号”形式。标题、模糊词和其他编号形式仍可走主题搜索。

前两种状态退出码为 0，后三种为 2。此入口独立于 Track2 现有检索与 Nexent。它不需要联网或构建索引。在当前 206 行符合编号字形的记录中，130 行有原文定位，另外 76 行保留为目录记录。

回归命令：`python3 -I -B track2-mcp/diagnostics/literal-controls/test_confirm_archive_number.py -v`。

[本次复核收据](confirm-number-receipt.json)记录原件摘要、五对查询和 206 行目录记录的核验结果。
