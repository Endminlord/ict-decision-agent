# 全国和上海为什么是两个申报日期？

**历史问题：2022 年 10 月 25 日，上海注册的企业还能按这轮智能制造试点示范通知网上申报吗？为什么不能只看全国日期？**

按上海通知，企业线上申报的日期已经过去。两份文件说的是同一轮行动，但地区和办理人不同：

| 文件及条款 | 谁办什么事 | 文件写的时间 |
| --- | --- | --- |
| [四部门通知，工信厅联通装函〔2022〕248号](https://www.gov.cn/zhengce/zhengceku/2022-09/27/content_5712996.htm)，三（一） | 全国通知中，申报主体完成线上申报 | 10 月 28 日前 |
| [上海通知，沪经信制〔2022〕672号](https://www.shanghai.gov.cn/gwk/search/content/841e3d83acf147f585d600b2be57487a)，一（一）、二（一） | 上海注册的申报主体完成线上申报 | 10 月 21 日前 |
| 同一上海通知，二（二） | 推荐单位填写汇总表、报送材料 | 10 月 24 日前 |

上海通知在引言里点名引用全国通知的文号。10 月 25 日在上海企业的申报日期之后，10 月 24 日是推荐单位的工作日期。这里回答的是当年通知规定的办理时间。

## 离线运行

在仓库根目录执行，使用 Python 3.10+ 标准库：

```sh
python3 -I -B ict-corpus-manufacturing-real/examples/shanghai-2022/replay.py
python3 -I -B ict-corpus-manufacturing-real/examples/shanghai-2022/replay.py --national-only
python3 -I -B ict-corpus-manufacturing-real/examples/shanghai-2022/test_replay.py -v
```

第一条输出三个办理日期、对应原文及来源，默认对 2022-10-25 返回 `after_local_date`。可用 `--date 2022-10-20` 更换比较日期。第二条只提供全国文件，预期返回 `insufficient_evidence`、退出码 2。第三条跑 7 个回归用例，其中包括把全国日期错挂在上海文件下，以及把推荐单位条款放进企业申报位置。

## 数据从哪里来

- 全国条款取自仓库已有的制造业归档。脚本通过 [source_view.py](../../source_view.py) 绑定文本块 `e60f3d73d68d2781-0001` 和来源文件，再单独查找这句引文在归档正文中的唯一位置：`[835, 859)`（Unicode 字符，从零起算）。整个文本块在原件中的连续位置仍未确认。
- 上海文件使用从市政府网站单独核对的四处短摘，见 [shanghai.json](shanghai.json)。它是这道示例的新材料，与原有 489 篇归档分开存放。脚本核对链接、文号、适用地区、办理人及短摘指纹。
- 这是给定两份材料后的定向规则复演，可在没有 Nexent、模型或联网服务时重复运行。线上检索与模型生成要用平台的实际调用记录单独评测。

## 使用真实 Track2 离线主题检索

`track2_probe.py` 从 2,109 个原库文本块临时构建 Track2 倒排索引，并可追加独立的上海短摘。固定主题词“2022年度智能制造试点示范行动”作为检索输入，不输入答案或已知文档 ID。

```sh
python3 -I -B ict-corpus-manufacturing-real/examples/shanghai-2022/track2_probe.py
python3 -I -B ict-corpus-manufacturing-real/examples/shanghai-2022/track2_probe.py --archive-only
python3 -I -B ict-corpus-manufacturing-real/examples/shanghai-2022/test_track2_probe.py
```

追加后从 2,110 块中检索到两份通知；只用原库时检索到全国通知并返回证据不足；无关主题零命中。三项回归通过。这里采用 Track2 的主题搜索，不启动线上向量模型或 Nexent。
