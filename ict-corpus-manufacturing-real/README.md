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
