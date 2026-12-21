# 离线复现：从一句引文查回文件

以下三个步骤可以单独运行。想与他人对照结果，先在仓库根目录运行 `git rev-parse HEAD`，把提交号和测试结果记在一起。若要复现交付当时的示例而不是检查当前工作树，直接用[冻结附件](../release/december/README.md)。先在 Linux 或 Windows 的 WSL 中进入仓库根目录；本次复跑使用 Python 3.10.12。在断网环境中只用 Python 标准库即可，无需账号、API 密钥、显卡或 Elasticsearch。在线问答的运行路径见[架构说明](architecture.md)。

## 1. 查一条真的申报要求，再试一条错引

工信厅联通装函〔2022〕248 号规定，申报示范工厂时，每个场景可以写多少字？[通知原文](https://www.gov.cn/zhengce/zhengceku/2022-09/27/content_5712996.htm)“二、推荐条件”第（五）项给出的上限是 **3000 字**。

下面用项目的引文核验模块 Track2 在[制造业公开资料](../ict-corpus-manufacturing-real/)中检索这句话，取回实际命中的文本块，然后把数字改成 5000 再查一次。

```bash
python3 -S -B - <<'PY'
import sys
sys.path.insert(0, 'track2-mcp/src')
from ict_track2_mcp.lookup import Corpus

corpus = Corpus('ict-corpus-manufacturing-real/chunks.jsonl')
quote = '每个场景描述控制在3000字以内，可配图说明。'
hits = corpus.verify(quote)
assert len(hits) == 1, f'原句命中 {len(hits)} 块'
block = corpus.lookup(hits[0]['chunk_id'])
start = block.char_offset + block.text.index(quote)
print(block.title)
print(f'{block.chunk_id}  [{start}, {start + len(quote)})  {quote}')
wrong = corpus.verify(quote.replace('3000', '5000'))
print(f'改成 5000：命中 {len(wrong)} 块')
assert (block.chunk_id, start, start + len(quote), len(wrong)) == (
    'e60f3d73d68d2781-0000', 665, 688, 0
)
PY
```

预期结果：原句只命中一块，归档正文中第 665 到 687 号字符就是这句话（从 0 起算）；改写句在这份资料中没有命中。这一步查的是已有引文及其出处，不需要模型先生成答案。

同一句话也可以沿另一条路径检查：直接去**指定的文本块和归档文件**定位，而不是先在全库搜到一句相似的话。用[公开来源回查工具](../ict-corpus-manufacturing-real/source_view.py)运行：

~~~bash
python3 -S -B ict-corpus-manufacturing-real/source_view.py --chunk e60f3d73d68d2781-0000 --quote '每个场景描述控制在3000字以内，可配图说明。'
~~~

这个例子同时返回归档文件的公开链接、文本块在原文的位置和原句的区间 [665, 688)。单独使用 --summary 可以重算同批所有文本块的定位情况。

## 2. 看词表怎样改变关系抽取

对同一批 **489 篇公开文件、2,109 个文本块**，使用同一份[抽取程序](../ontology/build.py)，只替换行业词表。程序会提取“哪份文件引用了哪份文件”等关系，给每条候选关系保留文本块和原文片段。请直接使用仓库里的文件顺序。

```bash
out=$(mktemp -d)
for domain in manufacturing governance; do
  python3 -S -B ontology/build.py --workers 1 \
    --src ict-corpus-manufacturing-real/chunks.jsonl \
    --terms "ontology/terms.$domain.zh.json" \
    --out "$out/$domain.jsonl" --report "$out/$domain.json" || break
done
wc -l "$out/manufacturing.jsonl" "$out/governance.jsonl"
head -n 1 "$out/manufacturing.jsonl"
```

预期结果：制造业词表输出 **765 条**严格层关系候选，政务词表输出 **822 条**。两份报告里的 `provenance_failed` 均为 0，表示程序的出处核对通过；候选关系的业务含义还可以取出原文逐条审阅。`head` 展示第一条候选，包括主语、关系、宾语和 `provenance`（出处）。

## 3. 检查改代码时容易弄错的三件事

```bash
python3 -S -B -m unittest discover -s mcp/tests -p test_retrieval_baseline.py
python3 -S -B track2-mcp/tests/test_lookup.py
python3 -S -B ontology/build.py --self-test
```

| 检查 | 本次通过 | 例子 |
| --- | ---: | --- |
| 检索评测 | 7/7 | 同一道题才能配对；检索失败不能当作有效结果。 |
| 引文核验 | 55/55 | 原文有“不得”而引文省略时，模块应提示风险。 |
| 关系抽取规则 | 12/12 | 普通短语不当成文件名；出处对不上时拒绝候选。 |

检查当前公开仓库对错文件、同句多出处的处理，可单独运行下面一项。它加载本地 MCP 封装和合成资料，不启动服务：

~~~bash
python3 -B -m unittest discover -s mcp/tests -p test_source_binding.py
~~~

这些测试使用本地的样例和固定输入。要看 12 月另做了哪些实测、各用了什么数据，请读[验证记录](december-validation.md)。

如果拿到的是比赛提交包，可以按[交付包复验说明](../release/december/README.md)运行对应的源码、知识库和 MCP 样例。

现场演示可查[操作说明](使用说明书.md)、[演示问题卡](演示问题卡.md)和[预检与断网降级](演示预检与断网降级.md)。迁移时使用[契约说明](03-场景无关契约与迁移设计.md)与[改动清单模板](04-迁移改动清单模板.md)。
