# 可进化决策智能体：让政策问答能回到原文

第十一届华为 ICT 大赛 · 中国创新赛 · 赛题 3「基于华为 ModelEngine Nexent 打造可进化决策智能体」

企业申报人员不必逐份翻找通知。提出问题后，系统用 Nexent 编排检索和核验，沿着文件里提到的通知或办法继续查找，再把结论、出处和可核对的短引文一起给出。

**公开材料：** [开发设计 Word 摘要](01-开发设计文档.docx) · [Nexent 平台设计 Word 摘要](02-Nexent平台智能体设计说明.docx) · [公开复验附件：源码、知识库、MCP 与 Skill](release/december/README.md)。比赛提交请使用组内正式包。

## 看一个真实案例

**2022 年智能制造试点示范行动对每个场景的描述有什么要求？** 四部门的[公开通知](https://www.gov.cn/zhengce/zhengceku/2022-09/27/content_5712996.htm)在「二、推荐条件」第（五）项写道：

> 每个场景描述控制在3000字以内，可配图说明。

关键在于限制针对的是**每个场景**。把文本块编号和这句话交给离线回查工具，能在归档正文找到位置 `[665, 688)`；把 **3000** 改成 **5000**，这个来源就找不到对应引文。这个例子展示单份文件的出处核验。跨文件查找和证据不足时的交互，见 2026 年 10 月 Nexent 演示的[跨文档问答截图](evidence/09-ui-qa-cross-doc.png)与[证据不足截图](evidence/10-ui-qa-insufficient.png)。

## 跨文件决策：全国截止日与地方截止日

**2022 年 10 月 25 日，上海企业还能参加当年的智能制造试点示范申报吗？** 只看全国通知很容易得出错误结论：

| 证据 | 对应办理人 | 通知规定的日期 |
| --- | --- | --- |
| [四部门通知（工信厅联通装函〔2022〕248号）](https://www.gov.cn/zhengce/zhengceku/2022-09/27/content_5712996.htm) 第三条（一） | 全国申报主体 | 10 月 28 日前 |
| [上海通知（沪经信制〔2022〕672号）](https://www.shanghai.gov.cn/gwk/search/content/841e3d83acf147f585d600b2be57487a) 第二条（一） | 上海申报主体 | 10 月 21 日前 |
| 同一上海通知第二条（二） | 推荐单位 | 10 月 24 日前 |

上海文件直接引用全国通知的文号，因此能串起同一轮行动的两份材料。对上海企业而言，10 月 25 日已经超过地方申报日期。推荐单位的日期也不能作为企业的截止日。

[离线案例与七项回归](ict-corpus-manufacturing-real/examples/shanghai-2022/README.md)可在给定两份公开文件后复演上述决策：读取全国归档、回查原句位置、核对上海短摘和适用主体，再比较日期。如果只有全国文件，则返回证据不足。进一步用真实 Track2 离线主题检索，从 2,110 个文本块找回两份文件；仅用 2,109 块原库时只找到全国文件，无法得出地方结论。上海新增摘录独立存放，线上 Nexent 问答待单独实测。

## 一次问答怎么走

```mermaid
flowchart TB
    Q["用户提问"] --> N["Nexent 智能体：选择工具，组织答案"]
    S["政策溯源 Skill：约定检索和引用步骤"] -.-> N
    N --> M["检索 MCP：向量和关键词双路召回"]
    M --> R["合并候选；启用时用图谱补线索；精排"]
    R --> G{"首轮证据是否足够？"}
    G -->|足够| C["按需续查相关文件，并在原文核实引文"]
    G -->|不足| E["说明缺哪份材料、版本或条款"]
    M -->|工具出错| F["单独提示查询故障"]
    C --> A["Nexent 返回结论、来源和短引文"]
```

图展示当前仓库的流程。Nexent 通过 MCP 调用 `retrieval_cross_doc` 查证据，必要时用 `retrieval_trace_source` 按文本块回查。引文核验在检索服务内完成。已发布的 Nexent v2 配置及其与当前公开代码、冻结附件的关系，见[平台配置](02-Nexent平台智能体设计说明.md)和[版本索引](docs/public-version-map.md)。

## 三条技术亮点

| 做法 | 为什么有用 | 去哪里核对 |
| --- | --- | --- |
| **Nexent 编排与 MCP / Skill 分工** | Nexent 决定何时查资料，Skill 明确何时续查、引用或提示缺证，MCP 提供可复用的检索和原文回查工具。 | [系统架构](docs/architecture.md) · [政策溯源 Skill](skills/governance-policy-trace/SKILL.md) · [检索 MCP 契约](mcp/retrieval-mcp.json) |
| **同源引文核验** | 相似段落可以提供线索，但引文必须回到指定文件和文本块。如果同一句话只出现在另一份文件，原引用仍标为待核实。 | [27 项同源回归](mcp/tests/test_source_binding.py) · [30 个公开样本的归属对照](docs/december-revision.md) |
| **用行业词表辅助构建本体** | 共用抽取程序，通过切换词表提出行业关系候选，供进一步核对。同一批 2,109 个公开制造业文本块，制造业与政务词表分别提出 765 和 822 条严格候选，其中 675 条共有；新增来源与分句审核保留所有候选，将高风险关系送人工核对。 | [本体构建与词表](ontology/README.md) · [语料与实验口径](docs/december-validation.md) |

## 两条命令，离线复验

在仓库根目录使用 Python 3.10 或以上运行。无需 Nexent 账号、模型密钥或在线服务。

```sh
python3 -S -B ict-corpus-manufacturing-real/source_view.py \
  --chunk e60f3d73d68d2781-0000 \
  --quote '每个场景描述控制在3000字以内，可配图说明。'

python3 -S -B -m unittest discover -s mcp/tests -p 'test_source_binding.py'
```

第一条返回原始通知地址、文本位置 `[665, 688)` 和状态 `exact_in_bound_chunk`。第二条检查错文件、错位置和一条原句出现在多处等情形。制造业资料中，295 份文件里的 1,194 处原文区段可逐字唯一定位；可用同一个[来源回查工具](ict-corpus-manufacturing-real/README.md)继续检查。 按发文字号找文件时，还可以用[原件文号核验](track2-mcp/diagnostics/literal-controls/confirm-number.md)区分确切编号、目录记录和相近材料。 对空白被清洗的文件，另有[原文区间和逐字引文补查](ict-corpus-manufacturing-real/README.md)，可将清洗对齐与真实引文分开核验。

**继续阅读：** [离线运行与复核](docs/reproduce.md) · [12 月实测记录](docs/december-validation.md) · [历史资料](docs/archive/README.md)。代码采用 [Apache 2.0](LICENSE)，政策文件按原始来源引用。
