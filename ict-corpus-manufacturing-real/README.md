# 制造业公开资料：从文本块查回归档原文

[docs.jsonl](docs.jsonl) 保存 489 份中国政府网公开资料的来源链接、目录日期与归档正文；[chunks.jsonl](chunks.jsonl) 包含同批资料切成的 2,109 个文本块。文本块原有的 `source` 字段为空。想知道一段话出自哪里，可离线运行 [source_view.py](source_view.py)，不用启动 Nexent，也不会改写这两个数据文件。

## 查一条真的申报要求

在仓库根目录，用 Python 3.10 或更高版本运行：

```sh
python3 -I -B ict-corpus-manufacturing-real/source_view.py \
  --chunk e60f3d73d68d2781-0000 \
  --quote '每个场景描述控制在3000字以内，可配图说明。'
```

结果指向[智能制造示范工厂申报通知](https://www.gov.cn/zhengce/zhengceku/2022-09/27/content_5712996.htm)。这个块对应归档正文的 `[0, 835)`，所查原句在 `[665, 688)`。位置以归档正文的 Unicode 字符从零计数，包含起点、不含终点。把 3000 改成 5000，就得不到这句话的位置；指定引文没有唯一命中时，工具返回退出码 2。

## 怎样识别出处

查看器先按[清洗程序](../tools/corpus-clean.py)的规则重建文件 ID，对齐标题和日期；再检查块号、清洗后正文中的偏移，最后在同一份归档正文中寻找完整块的唯一逐字匹配。明确的来源链接与原文字符位置分别输出。只有完整块已唯一定位，才会继续在该块内定位传入的引文。程序只读本地两份归档，不请求网站或模型。

| 12 月逐块复核结果 | 文本块数 | 查看器输出 |
|---|---:|---|
| 完整块在归档正文中逐字且唯一 | 1,194 | 文件链接、原文起止位置和正文指纹；覆盖 295 份文件 |
| 文件已识别，但完整块在归档正文中没有唯一逐字匹配 | 905 | 文件链接；原文位置留空 |
| 文件已识别，但块与给定的清洗位置不符 | 3 | 文件链接；原文位置留空 |
| 无法按当前清洗规则重建该块的文件标识 | 7 | 来源和原文位置留空 |

```sh
python3 -I -B ict-corpus-manufacturing-real/source_view.py --summary
python3 -I -B ict-corpus-manufacturing-real/test_source_view.py
```

[历史导入收据](../evidence/real-corpus/import-report.json)记录当时 2,109 个块被索引；[12 月验证说明](../docs/december-validation.md)另列现场复点与图谱回放。[25 块合成演示数据](../ict-corpus-manufacturing/)用来演示关系提取，与这里的真实公开资料分开。

## 清洗改动了空格，还能查到原句吗？

可以用 [archive_span.py](archive_span.py) 单独查。比如下面这句话来自同一份申报通知的第二个块。虽然整块的首尾空白无法唯一还原，这句原话仍然逐字落在归档的 `[743, 770)`：

```sh
python3 -I -B ict-corpus-manufacturing-real/archive_span.py \
  --chunk e60f3d73d68d2781-0001 --quote '申报主体应通过智能制造数据资源公共服务平台进行线上申报'
```

输出分三种位置：`raw_span` 是逐字匹配的完整块；`clean_aligned_raw_span` 是用本项目清洗程序可还原出完整块的原文区间；`quote_span` 是原文中可直接复制核对的逐字引文。为补查引文，程序先验证整份原文和清洗文本保留字符的先后顺序完全相同，再核对引文在同一原文与清洗文本中的唯一位置。

原来只定位到文件的 905 个块中，815 个可以补上清洗对齐的原文区间，55 个因首尾空白而保留空值，35 个因块重复而保留空值。逐块取第一段连续 12 至 48 个汉字作为固定探针：683 个探针取得逐字引文，215 个未能唯一定位，另有 7 个块没有足够长的汉字段。以下两条命令分别运行专项测试和 2,109 块全量复核；原查看器与默认检索流程保持原样。

```sh
python3 -I -B ict-corpus-manufacturing-real/test_archive_span.py
python3 -I -B ict-corpus-manufacturing-real/audit_archive_spans.py
```

[全量复核收据](archive-span-receipt.json)记录固定输入摘要与各状态数量。
