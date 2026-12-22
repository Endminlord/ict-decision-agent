"""语料索引与查询：自包含，无外部依赖。

数据文件 `data/chunks.jsonl.gz` 每行一个 JSON 对象，字段：
  chunk_id / doc_id / char_offset / title / date / source / text
"""

from __future__ import annotations

import array
import bisect
from collections import OrderedDict, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
import gzip
import json
import os
import re
import sqlite3
import threading
import zlib

try:
    import orjson as _orjson
    def _json_loads(raw: bytes | str) -> dict:
        return _orjson.loads(raw)
except ImportError:
    def _json_loads(raw: bytes | str) -> dict:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        return json.loads(raw)

DATA_FILE = os.environ.get(
    "ICT_TRACK2_DATA",
    os.path.join(os.path.dirname(__file__), "data", "chunks.jsonl.gz"),
)

DEFAULT_FULL_DB_CANDIDATES = (
    "/home/endmin/dsh/research/ict-corpus-chunks/chunks_fts5.db",
    "/home/endmin/dsh/data/chunks_fts5.db",
)


def resolve_full_db_path(explicit: str | None = None) -> str:
    """Resolve full-corpus SQLite FTS5/trigram DB path with zero-config fallback."""
    if explicit:
        return explicit
    for env_key in ("ICT_TRACK2_FULL_DB", "ICT_TRACK2_DB"):
        val = (os.environ.get(env_key) or "").strip()
        if val and os.path.isfile(val):
            return val
    for cand in DEFAULT_FULL_DB_CANDIDATES:
        if os.path.isfile(cand):
            return cand
    env_data = (os.environ.get("ICT_TRACK2_DATA") or "").strip()
    if env_data and os.path.isfile(env_data):
        return env_data
    return DATA_FILE

# 返回片段的最大长度（字符）。全文由知识库提供，MCP 只给定位 + 片段。
SNIPPET_LIMIT = 600

# list_sources 的 `top` 上限。没有上限时 top=10**6 会把 12,250 篇文档全部
# 塞进一次响应（实测 1.48 MB / 5 ms）—— 单次调用就能吃满上下文（M4）。
TOP_MAX = 200
# topic 长度上限：`sources()` 的降级路径 `_best_substring` 是 O(长度 × 块数)，
# 10 KB 的 topic 实测要 180 秒（2026-10-18 压测发现）。超过这个长度直接截断，
# 语义上也不需要更长的主题词。
TOPIC_MAX = 200
# `_best_substring` 的滑窗总数上限：正常问句（<60 字）窗口数远低于此，
# 只有异常长输入会触发。超过就放弃降级匹配，返回 None（宁可不匹配）。
WINDOW_MAX = 600

# ---- 引用核验的语义风险阈值（2026-10-17 对抗修复）----
# 省略号能吞掉否定框架：「不得借乡村振兴之名违法违规变相举债」写成
# 「借乡村振兴之名……违法违规变相举债」——两段零间隙、逐段都在原文里，
# 但语义完全反转。这类「拼得太近」的伪造，gap/span 两条阈值都拦不住，
# 必须看**被省略的到底是什么**。
# R1/A1（第二轮对抗）：3 字窗口装不下「不得以任何方式」——「不得」被推到第
# 5 字，窗口里只剩「任何方式」，禁止条款整段消失（「为招标人指定招标代理机构」
# 于是读成陈述）。8 字覆盖「以任何方式」「以任何名义」这类插入语的常见跨度；
# 邻句噪声仍由 _clause_tail / _clause_head 挡（L27 不变）。
CONTEXT_CHARS = 8          # 命中区间前后各回看多少字（找边界外的否定词）
# R2：判断「边界窗口里的否定词有没有被引用保留」时，只看引用**同侧边界**
# 的这么多个字。看整条引用会被引用中间任意一个否定字洗白（K1：「不合理」
# 的「不」）。6 字装得下「不得」「严禁」「禁止」「未经」。
FRAME_CHARS = 6
LONG_OMISSION_CHARS = 40   # 单个省略区超过多少字算「跨度失控」（拼接而非省略）
OMITTED_KEEP = 40          # omitted 字段回传的省略区最大长度
GENERIC_MIN_BLOCKS = 20    # 「泛滥引用」的绝对下限（少于 20 块谈不上无区分度）
GENERIC_RATIO = 0.02       # 命中块数占语料 2% 以上 ⇒ 该引用没有区分度
FRAGMENT_CHARS = 12        # 短于此的引用只能证明「字符出现过」，证明不了整句语境
# 可核验的引用下限（规范化后的字符数）。原为 6，导致 4-5 字的真实专名
# （「放管服改革」21 块、「一网通办」387 块）被判「语料中未找到」——
# 把真的说成假的比漏报更糟。降到 4；区分度不足由 generic / fragment 事实兜住。
MIN_QUOTE_CHARS = 4
# 省略号分段里每一段的下限。分段放宽到 4 会让「…」两侧的零碎字词也参与
# 拼装，段数一多就容易凑出假命中，所以单独保留 6。
MIN_SEGMENT_CHARS = 6

# 否定 / 禁止 / 转折标记。只收高精度写法：裸「不」在「不断」「不同」「不仅」
# 里大量出现，单字无脑匹配会把正常引用判成风险（实测「持续优化营商环境……
# 加快建设现代化经济体系」的省略区就含「不断解放和发展社会生产力」）。
# 否定/禁止类：省略它会把「禁止做 X」读成「做 X」。这是最危险的一类 ——
# 政策原文「严禁破坏营商环境」，引用写成「破坏营商环境……」，语义完全反转。
_NEG_ONLY = (
    "不得", "不应", "不准", "不许", "不能", "不可", "不宜", "不再", "不予",
    "不搞", "不免", "不失", "严禁", "禁止", "杜绝", "切勿", "毋", "勿",
    "未经", "未按", "未依", "未予", "未依法", "未及时",
    "非法", "非经", "非正常",
    # R3（第二轮对抗 G1/G2）：义务的「零要求」形态。缺了它们，
    # 「无需履行备案手续」会被引成「履行备案手续」—— 义务方向整个反转，
    # 而工具连 `omitted='无需再'` 都打印出来了却报「无省略否定」。
    "无需", "无须", "毋须",
)
# 转折类：省略它会把「A，但是 B」读成「A」。危险程度低一档，但同样是
# 「省略即改义」。
# 英文否定词（2026-10-17）：此前整层失明 —— `No department may charge fees`
# 引成 `charge fees for such services`，`omitted_negation=False`。词表是中文的，
# 而 RFC 语料与中英混排引用都真实存在。
# 用 `(?<![A-Za-z])…(?![A-Za-z])` 而不是 `\b`：`\b` 在 `can't` / `mustn't` 上
# 会把撇号当边界，反而切成两段。
_NEG_EN = (
    "must not", "may not", "shall not", "should not", "will not", "cannot",
    "can not", "could not", "do not", "does not", "is not", "are not",
    "no", "not", "never", "without", "unless", "except", "excluding",
    "prohibited", "forbidden", "barred", "illegal", "unlawful",
)
_NEG_EN_RE = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(sorted(_NEG_EN, key=len, reverse=True)) + r")(?![A-Za-z])",
    re.IGNORECASE,
)
# 繁体否定词 → 简体（2026-10-17）：词表全是简体，繁简混排引用匹配不到。
# 只收否定/转折类，不做全文转换 —— 转换会改偏移量，而这里所有位置都用于
# 边界窗口计算，偏移一错全错。
_T2S_NEG = {
    "嚴禁": "严禁", "無需": "无需", "無須": "无须", "不應": "不应",
    "不準": "不准", "不許": "不许", "未經": "未经", "杜絕": "杜绝",
    "否則": "否则", "而非": "而非",
}
_CONJ_ONLY = ("否则", "但是", "然而", "而非", "反而", "反之")
_NEG_WORDS = _NEG_ONLY + _CONJ_ONLY
_NEG_SINGLE = ("不", "未", "勿", "但")
# 单字标记的「假否定」搭配：出现在这些词里的 不/未/但 不表否定。
#
# R2 重做（2026-10-17）：判据是「否定词必须是**独立语义单元**」。否定一旦被
# 吃进一个词里（词汇化），它就不再修饰后面的短语，不能当边界否定用：
#   「不利于 X」= 对 X 有害，**不是**「不优化 X」；
#   「驰而不息」「不遗余力」「坚定不移」「锲而不舍」= 持续/全力，与否定无关；
#   「不符合」「不满足」「不适应」「不一致」= 含否定的实义谓词（主谓结构里的谓语）。
# 把这些「不」当成否定算子，会把「不利于优化营商环境」读成「不优化营商环境」，
# 合法引用被判伪造（假阴性）。词表按**词根**收（「不利」覆盖「不利于/不利影响」），
# 免得为每个搭配单列一条。
_NEG_SKIP = {
    "不": (
        # 副词 / 连词性：不表否定
        "不断", "不同", "不仅", "不但", "不少", "不久", "不论", "不管",
        "不外", "不妨", "不由", "不禁", "不愧", "不时", "不啻", "不失",
        "不免", "不单", "不光", "不止", "不只", "不成", "不意",
        # 含否定的实义谓词（主谓结构里的谓语，不修饰后面的短语）
        "不利", "不符", "不适", "不满", "不履", "不一致", "不相适",
        "不属", "不亚", "不乏", "不外乎", "不在于", "不觉", "不惜",
        # 成语 / 固定短语：否定义已固化
        "不遗余力", "不折不扣", "不懈", "不倦", "不厌", "不辍", "不怠",
        "坚定不移", "坚持不懈", "坚韧不拔", "锲而不舍", "驰而不息",
        "生生不息", "经久不息", "川流不息", "自强不息", "奋斗不息",
        # 动词性固定搭配（「离不开 X」= 依赖 X，不是否定 X）
        "离不开", "少不了", "怪不得", "恨不得", "巴不得", "了不得",
        "动不动", "说不定", "保不齐", "不由得",
    ),
    "未": ("未来", "未必", "未曾", "未尝", "未始"),
    "但": ("不但", "但凡"),
}


def _split_marks(marks: list[str]) -> tuple[list[str], list[str]]:
    """把混合标记拆成（否定/禁止类, 转折类）。

    L10：两类必须分开判 —— 原文「严禁破坏营商环境，但是要依法监管」，
    引用「破坏营商环境……但是要依法监管」省略了「严禁」，但引用里带了
    「但是」。混在一起判（`bool(src_marks) and not q_marks`）会认为
    「引用里也有标记」，于是漏掉真正被省掉的否定词。
    """
    neg = [m for m in marks
           if m in _NEG_ONLY or m in ("不", "未", "勿") or m.lower() in _NEG_EN]
    conj = [m for m in marks if m in _CONJ_ONLY or m == "但"]
    return neg, conj
# 长的优先：「不得」必须先于「不」被匹配到，否则「不」会先吃掉第一个字
_NEG_RE = re.compile(
    "|".join(sorted(set(_NEG_WORDS) | set(_NEG_SINGLE), key=len, reverse=True))
)


def _mark_spans(text: str) -> list[tuple[str, int, int]]:
    """文本里出现的否定/转折标记及其位置（`(词, 起, 止)`，保序）。

    单字标记要排除「不断」「未来」「不但」这类不表否定的搭配——判定结果是
    `verified=False`，误报会把合法引用判成伪造，代价比漏报更高。

    R2 重做：返回位置而不只是词，是因为**边界窗口**要按「否定词紧不紧贴
    命中区间」再筛一遍（`_boundary_marks`）。同一套词表，两种作用域。
    """
    out: list[tuple[str, int, int]] = []
    if not text:
        return out
    # 英文否定词：独立扫描，词边界用 `(?<![A-Za-z])` 而非 `\b`。
    for m in _NEG_EN_RE.finditer(text):
        out.append((m.group(0).lower(), m.start(), m.end()))
    # 繁体否定词：按 `_T2S_NEG` 逐个 `find`，位置取原文偏移（不做全文转换）。
    for tw, sw in _T2S_NEG.items():
        start = 0
        while True:
            j = text.find(tw, start)
            if j < 0:
                break
            out.append((sw, j, j + len(tw)))
            start = j + 1
    for m in _NEG_RE.finditer(text):
        w = m.group(0)
        skip = _NEG_SKIP.get(w)
        if skip:
            dropped = False
            for s in skip:
                j = s.find(w)              # 假否定词里 w 的位置（可能在开头或结尾）
                if j < 0:
                    continue
                start = m.start() - j
                if start >= 0 and text.startswith(s, start):
                    dropped = True
                    break
            if dropped:
                continue
        out.append((w, m.start(), m.end()))
    out.sort(key=lambda t: t[1])
    return out


def _negation_marks(text: str) -> list[str]:
    """返回文本里出现的否定/转折标记（去重、保序）。"""
    out: list[str] = []
    for w, _s, _e in _mark_spans(text):
        if w not in out:
            out.append(w)
    return out


def _boundary_marks(text: str, side: str) -> list[str]:
    """边界窗口里的否定词：只认**独立语义单元**（R2 重做，2026-10-17）。

    旧实现把窗口里任意一个「不」都当成对命中区间的否定限定，于是
    「不利于优化营商环境」（11 块）「驰而不息优化营商环境」「不符合…规定」
    里的「不」把合法引用判死 —— 全库 `优化营商环境` 7918 次命中里 73 次触发。

    判据：否定的作用域是**紧邻的谓词/规则**，不是跨越主谓结构的成分。

      * 多字算子（不得/严禁/禁止/未经/无需/不予/不能…）自带谓词，命中即算；
      * 裸「不/未/但」在 **before** 侧只在**紧贴命中区间**时才算 —— 中间隔了
        字，说明「不」属于那个字所在的谓词（利于/符合/遗余力/断/懈…），
        修饰的是那个谓词，不是引用片段；
      * 裸「不/未/但」在 **after** 侧一律不认：引用片段是主语，其后的「不V」
        是**新的谓语**（「优化营商环境不止步」否定的是「止步」，不是
        「优化营商环境」；「…未作规定的」的主语是「本条例」）；
      * after 侧的多字算子也必须**紧贴引用结尾**（`start == 0`）——隔了字
        就是另一个谓词域（「优化营商环境要求政务服务**不能**仅专注于…」，
        「不能」的主语是「政务服务」）；
      * 裸「但」是**篇章连接词**，不承载否定义（「…合理增长。但优化营商环境
        方面存在一些问题」），边界两侧都不认。

    保守方向：宁可漏掉几个真否定（假阳性），也不把合法引用判死（假阴性）。
    """
    out: list[str] = []
    n = len(text)
    for w, s, e in _mark_spans(text):
        if len(w) == 1:
            # 单字：只有 before 侧紧贴命中区间的「不/未/勿」才算否定算子
            if side != "before" or e != n or w == "但":
                continue
        elif side == "after" and s != 0:
            # after 侧：只有紧贴引用结尾的多字算子才算
            continue
        if w not in out:
            out.append(w)
    return out


# 句界：中文句末标点 + 换行 + 半角句点。分号也算——政策文本常把并列项写成
# 一句，「不得出现 A、B、C 的行为；……」这种列举在分号处切开更贴近人的读法。
#
# 半角句点必须收进来：`normalize()` 把「。」转成「.」，normalized / segments
# 两条路径拿到的都是规范化文本，句界不含「.」时整段会被当成一句，
# `context_sentence` 于是横跨多句（否定词从邻句「泄漏」进来）。
# 但小数点不能切：「增长5.2%」被切开会让句子莫名断开，所以前后都是数字的
# 「.」不算句界；「...」（省略号）里每个点仍算——它本来就是断句。
_SENT_SPLIT = re.compile(r"[。；！？;!?\n]|(?<!\d)\.(?!\d)")


def _sentence_of(cn: str, lo: int, hi: int, limit: int = 80) -> str:
    """取命中区间所在的整句（以句末标点 / 换行切分），供人核对语境。

    为什么需要：6 字片段「破坏营商环境」在原文里是「……不得出现……违反廉洁
    纪律、破坏营商环境的行为」的一部分，否定框架在 20 字外，3 字邻域看不到。
    这类片段无法靠窗口判死（放宽窗口会把合法引用一起误伤），所以只把整句
    作为事实回传，由调用方判断。
    """
    start = 0
    for m in _SENT_SPLIT.finditer(cn, 0, lo):
        start = m.end()
    m = _SENT_SPLIT.search(cn, hi)
    end = m.start() if m else len(cn)
    raw = cn[start:end]
    # 前导空白会让 `lo - start` 偏离 strip 后的坐标，先把偏移量折算掉再截窗
    rel = max(0, lo - start - (len(raw) - len(raw.lstrip())))
    s = raw.strip()
    if len(s) > limit:
        left = max(0, rel - limit // 2)
        s = s[left:left + limit]
    return s


# 小句分隔符。命中区间与否定词之间若隔着这些字符，那个否定词属于邻句
# （`"一网通办",不动产` / `"一网通办",不断提升`），不修饰命中区间。
# 3 字窗口跨过逗号取词会把 4/387 块的邻句噪声放大成整条引用的判决。
_CLAUSE_SEP = re.compile(r"[\s，。；：！？、,.;:!?…\"'“”‘’「」『』（）()\[\]【】《》<>|]")


def _clause_tail(s: str) -> str:
    """before 窗口：只保留最后一个分隔符之后的部分（同一小句内）。"""
    last = None
    for last in _CLAUSE_SEP.finditer(s):
        pass
    return s[last.end():] if last else s


def _clause_head(s: str) -> str:
    """after 窗口：只保留第一个分隔符之前的部分（同一小句内）。"""
    m = _CLAUSE_SEP.search(s)
    return s[:m.start()] if m else s


# ---- 限定语（qualifier）覆盖比对（第三轮对抗 A3/A4/A8/H1/B3/O1/O2/B1/B2）----
# 9 条绕过的共同形态：引用是原文的**逐字子串**，被丢掉的限定语贴在子串边界
# **外侧**（原文「除银团贷款外，不得向小微企业收取…」→ 引用「不得向小微企业
# 收取…」）。所以「扫 span 内部」一条都抓不到 —— span 就是引用本身，内部
# 集合恒等于引用集合。判据必须锚在边界上：
#
#   只有**紧贴边界**、且与命中区间**同属一句**的限定语，才判定它修饰的是被
#   引用的那个小句；隔着逗号/句号的是别的小句，不报（这是精度的来源）。
#
# 方向：只报「原文有、引用无」= 引用把局部规则读成普遍规则（削弱/放宽）。
# 反向（引用加了原文没有的限定语）不报：逐字子串不可能凭空多出原文没有的
# 字；能「加」限定语的只有省略号拼接，那条路径已由 omitted_negation /
# long_omission 兜住，另起一套判据只会带来误报（见 BUILD.md）。
QUAL_WINDOW = 80           # 边界外侧回看多少字（够装「除…以外，」这类长例外）
_QUAL_STRENGTH = ("原则上", "一般", "基本", "通常")
_QUAL_SCOPE = ("县级以上", "省级以上", "市级以上", "设区的市",
               "各级", "县级", "省级", "市级", "国家级")
# 例外前置：「除…外，」「除…以外，」紧贴 span 起点
_EXC_PRE_RE = re.compile(r"除[^。；.\n]{1,60}?(?:以外|外)[，,]?$")
# 例外后置：「，另有含义的除外」「，法律另有规定的除外」紧贴 span 终点
_EXC_POST_RE = re.compile(r"^[，,]?\s*[^。；.,，\n]{0,20}?除外")
# 条件前置：「对未列入清单的证明事项，」——「对/对于」起首的小句 + 逗号，
# 紧贴 span 起点。`(?:^|[，,])` 保证「对」是小句首字（挡掉「针对」「绝对」）。
_COND_PRE_RE = re.compile(r"(?:^|[，,])\s*(?:对|对于)[^。；.,，\n]{2,40}[，,]$")
# 「对X，Y」在政策文本里多数是**并列举措**而非条件（「对各类市场主体一视同仁，
# 加快打造…」「对城区40余条道路…清淤，安装安全防坠网4100余套」）。条件只
# 修饰「规则」，所以被引用的 Y 必须是道义句（含不得/应当/必须…）才认；纯
# 举措句（加快/推进/安装/提升）一律不认 —— 这是本层唯一的精度闸门。
_DEONTIC = ("不得", "禁止", "严禁", "应当", "必须", "应予", "不予",
            "可以", "不得", "须", "应")


def _tail_sentence(s: str) -> str:
    """取最后一个句界之后的部分（限定语不跨句修饰）。"""
    last = 0
    for m in _SENT_SPLIT.finditer(s):
        last = m.end()
    return s[last:]


def _head_sentence(s: str) -> str:
    """取第一个句界之前的部分。"""
    m = _SENT_SPLIT.search(s)
    return s[:m.start()] if m else s


def _dropped_qualifiers(cn: str, spans: list[tuple[int, int]],
                        qn: str) -> list[dict]:
    """命中区间边界外侧、修饰本小句的限定语，若引用未覆盖 ⇒ 判定被丢弃。

    返回 `[{"text": 原文限定语, "kind": exception|condition|strength|scope,
    "side": before|after}]`。空列表 = 边界上没有被丢掉的限定语。

    覆盖判定用 `text in qn`：引用自带同一个限定语（省略号引用把「原则上」
    放在前一段）就算已覆盖 —— 宁漏报不误报。
    """
    start, end = spans[0][0], spans[-1][1]
    pre = _tail_sentence(cn[max(0, start - QUAL_WINDOW):start])
    post = _head_sentence(cn[end:end + 24])
    out: list[dict] = []
    seen: set[str] = set()

    def add(text: str, kind: str, side: str) -> None:
        t = text.strip(" \t，,")
        if not t or t in seen or t in qn:
            return
        seen.add(t)
        out.append({"text": t, "kind": kind, "side": side})

    # 1) 限定强度：原则上 / 一般 / 基本 / 通常 —— 紧贴 span 起点
    for w in _QUAL_STRENGTH:
        if pre.endswith(w):
            add(w, "strength", "before")
            break
    # 2) 主体范围：各级 / 县级以上 / 省级以上 … —— 紧贴 span 起点。
    # 这一层只收「行政层级」写法（本身无歧义）；「所有」「全部」不收 ——
    # 「所有权」「全部价款」里它们不是范围限定，误报代价高于漏报。
    for w in _QUAL_SCOPE:
        if pre.endswith(w):
            add(w, "scope", "before")
            break
    # 3) 例外前置：「除银团贷款外，」「除法律、行政法规…规定的以外，」
    # 例外把绝对禁止变成「只对一部分主体禁止」，丢掉它 = 范围无限扩大。
    if "除" in pre:
        m = _EXC_PRE_RE.search(pre)
        if m:
            add(m.group(0), "exception", "before")
    # 4) 例外后置：「…不得作为字号，另有含义的除外」
    if "除外" in post:
        m = _EXC_POST_RE.search(post)
        if m:
            add(m.group(0), "exception", "after")
    # 5) 条件前置：「对未列入清单的证明事项，各部门…不得…」
    # 前置状语把全称规则限缩到一个子集（清单外事项），丢掉它 = 清单外变全域。
    # 只认「对/对于」起首的小句：`(?:^|[，,])` 挡住「针对」「绝对」「应对」；
    # 再加道义句闸门，挡住「对X，<并列举措>」这类非条件并列（见 _DEONTIC）。
    if pre.endswith(("，", ",")) and any(w in qn for w in _DEONTIC):
        m = _COND_PRE_RE.search(pre)
        if m:
            add(m.group(0), "condition", "before")
    return out


# 悬空比较句：引用停在「不得少于」这类量词比较词上，而原文紧接着是数字。
# 数量是这句话的全部信息量 —— 截掉数字，模型可以自由补成「6 个月」「3 年」
# 而仍显示「逐字可核实」（A5：17 字，连 fragment 标记都不给）。
_QUANT_TAIL = (
    "不得少于", "不得低于", "不得高于", "不得多于", "不得超过", "不得短于",
    "不少于", "不超过", "不多于", "不低于", "不高于", "少于", "多于",
    "低于", "高于", "超过", "短于", "长达",
)
_DIGIT_HEAD = re.compile(r"^[0-9０-９一二三四五六七八九十百千万亿两]")


def _lead(s: str, n: int = FRAME_CHARS) -> str:
    """引用开头的 n 个字（跳过前导省略号/分隔符）。

    R2：边界窗口（命中区间之前）的否定词修饰的是整个命中区间，引用要保留
    它就必须在**开头**也出现同类标记。取「整条引用里有没有否定词」会被
    引用中间任意一个否定字洗白 —— K1 的「不合理」在第 5 字，而「严禁」
    在边界外紧邻，二者毫无关系。
    """
    i = 0
    while i < len(s) and _CLAUSE_SEP.match(s[i]):
        i += 1
    return s[i:i + n]


def _trail(s: str, n: int = FRAME_CHARS) -> str:
    """引用结尾的 n 个字（跳过尾部省略号/分隔符）。与 `_lead` 对称。"""
    j = len(s)
    while j > 0 and _CLAUSE_SEP.match(s[j - 1]):
        j -= 1
    return s[max(0, j - n):j]


def _risk_core(cn: str, spans: list[tuple[int, int]], qn: str,
               q_marks: list[str] | None = None) -> tuple[dict, bool]:
    """算一次命中的**廉价**风险事实，不算整句。

    spans 是引用各段在规范化原文里的 [起, 止) 区间。检查两个地方：
      1. 省略区（相邻两段之间的原文）——省略号吞掉的内容；
      2. 命中区间前后各 CONTEXT_CHARS 字——exact/normalized 命中时没有省略区，
         但边界外的否定词同样能反转语义（「不得」+「滥用行政权力……」）。

    只有「原文侧有否定/转折、引用侧没有」才算风险：引用自带否定说明否定
    没有被丢掉，此时再报风险就是误报。

    返回 `(fields, has_src_marks)`。`has_src_marks` 给全量扫描用：整句语境
    只在原文侧确有标记时才值得再算一次。`q_marks` 由调用方传入——全量扫描
    时它只跟引用有关，逐块重算是纯浪费。
    """
    if q_marks is None:
        q_marks = _negation_marks(qn)
    before = cn[max(0, spans[0][0] - CONTEXT_CHARS):spans[0][0]]
    after = cn[spans[-1][1]:spans[-1][1] + CONTEXT_CHARS]
    gaps = [cn[spans[i][1]:spans[i + 1][0]] for i in range(len(spans) - 1)]
    omitted = "…".join(g for g in gaps if g)
    # 窗口跨过小句分隔符时，那个否定词属于邻句（`"一网通办",不动产登记`），
    # 不修饰命中区间；只取同一小句内的部分去认标记。回传的 context_* 仍是原样窗口。
    scan_before, scan_after = _clause_tail(before), _clause_head(after)

    # ---- R2：否定词的作用域对齐（第二轮对抗 K1 / A6 / G2）----
    # 旧判定是集合存在性：`bool(src_neg) and not q_neg` —— 引用里出现**任意
    # 一个**否定词就算「否定框架被保留」，既不核对它是不是被省掉的那个，也
    # 不核对它修饰谁。于是「严禁 X」→「X」只要在引用里塞一个「不合理」的
    # 「不」就能过闸（K1，成本一个汉字）。
    #
    # 两处否定词必须分开判：
    #   1. 省略区（gap）里的否定词 —— gap 就是原文被吃掉的那一块，引用在别
    #      处补任何否定都补不回它 ⇒ **无条件**风险，与引用侧有无否定无关。
    #   2. 边界窗口里的否定词 —— 它修饰整个命中区间，引用要保留它就必须在
    #      **同侧边界**出现同类标记（before ↔ 引用开头，after ↔ 引用结尾）。
    #      看整条引用会被中间任意一个否定字洗白（K1）。
    gap_marks = _negation_marks("|".join(gaps))
    gap_neg, gap_conj = _split_marks(gap_marks)
    # R2 重做：边界窗口只认**独立语义单元**（见 `_boundary_marks`）——
    # 「不利于/不符合/驰而不息/不遗余力/坚定不移」里的「不」属于那个词，
    # 不修饰命中区间；after 侧的「不V」是新的谓语，否定的是 V 不是引用片段。
    before_marks = _boundary_marks(scan_before, "before")
    after_marks = _boundary_marks(scan_after, "after")
    # 英文否定词的窗口要比中文宽得多：`No department may charge fees` 里
    # 「No」距引用 18 字符，8 字窗口看不到；而中文窗口一旦放大到 48，就会把
    # 邻句的「不利于」「不符合」拉进来，误报率上升。所以英文单独扫宽窗口，
    # 且**只认英文词** —— 中文词仍走 8 字窗口。
    _EN_WIDE = 48
    for _w in _boundary_marks(cn[max(0, spans[0][0] - _EN_WIDE):spans[0][0]], "before"):
        if _w.lower() in _NEG_EN and _w not in before_marks:
            before_marks.append(_w)
    b_neg, b_conj = _split_marks(before_marks)
    a_neg, a_conj = _split_marks(after_marks)
    # L10 的两类分判保留：引用里带「但是」不能替原文的「严禁」顶包。
    qh_neg, qh_conj = _split_marks(_negation_marks(_lead(qn)))
    qt_neg, qt_conj = _split_marks(_negation_marks(_trail(qn)))
    risky: list[str] = []
    if gap_neg or gap_conj:
        risky += gap_marks
    if b_neg and not qh_neg:
        risky += b_neg
    if b_conj and not qh_conj:
        risky += b_conj
    if a_neg and not qt_neg:
        risky += a_neg
    if a_conj and not qt_conj:
        risky += a_conj
    marks: list[str] = []
    for m in risky:                     # 去重保序
        if m not in marks:
            marks.append(m)
    reversed_risk = bool(marks)
    # R1/A5：悬空比较句 —— 引用停在量词比较词上、原文紧接着数字。数量被截掉，
    # 引用就只剩「要求至少/至多」的骨架，模型可以任意补数而仍「逐字可核实」。
    tail_win = _trail(qn, n=8)
    dangling = (bool(after)
                and any(tail_win.endswith(w) for w in _QUANT_TAIL)
                and bool(_DIGIT_HEAD.match(after.lstrip())))
    # 限定语覆盖比对：短于 fragment 下限的引用是名词短语，边界外侧的
    # 「各级」「原则上」多属邻句噪声（与 context_negation 同一条精度闸门）。
    dq = _dropped_qualifiers(cn, spans, qn) if len(qn) >= FRAGMENT_CHARS else []
    fields = {
        "omitted": omitted[:OMITTED_KEEP],
        "omitted_len": sum(len(g) for g in gaps),
        "long_omission": any(len(g) > LONG_OMISSION_CHARS for g in gaps),
        "omitted_negation": reversed_risk,
        "dangling_comparison": dangling,
        "dropped_qualifiers": dq,
        "negation_words": marks,
        "negation_in_quote": bool(q_marks),
        "context_before": before,
        "context_after": after,
        "gap_max": max((len(g) for g in gaps), default=0),
    }
    return fields, bool(gap_marks or before_marks or after_marks)


def _risk_fields(cn: str, spans: list[tuple[int, int]], qn: str,
                 q_marks: list[str] | None = None) -> dict:
    """`_risk_core` + 整句语境（供返回给调用方的那几条命中用）。

    句级语境只作事实回传，不参与 verified：短片段（「破坏营商环境」）的否定
    框架可能远在 20 字外，但把窗口放宽到整句会把大量合法引用一起误伤，
    所以这里给原文、不给结论。
    """
    fields, _ = _risk_core(cn, spans, qn, q_marks)
    sentence = _sentence_of(cn, spans[0][0], spans[-1][1])
    fields["context_sentence"] = sentence
    # 与 _risk_core 同口径：两类分开判，引用里的转折词不算「否定已被覆盖」。
    qn_neg, qn_conj = _split_marks(q_marks or [])
    sent_neg, sent_conj = _split_marks(_negation_marks(sentence))
    fields["sentence_negation"] = ((bool(sent_neg) and not qn_neg)
                                   or (bool(sent_conj) and not qn_conj))
    return fields

# \s 在 Python re 里不含 Unicode Cf 类（零宽空格 U+200B、零宽连接符 U+200C/D、
# 词连接符 U+2060、BOM U+FEFF）。从 PDF / 网页复制的引用常带这些字符，
# 不剥除会让「看起来一模一样」的引用逐字匹配失败 —— 假阴性，演示现场更尴尬。
_WS = re.compile(r"[\s\u200b-\u200f\u2060\ufeff]+")
# 源与目标必须等长：19 个全角标点 → 19 个半角对应
_FULLWIDTH = str.maketrans(
    "，。；：！？（）【】《》“”‘’、—～",
    ",.;:!?()[]<>\"\"'',-~",
)


# 滑窗兜底时，以这些字开头或结尾的子串不作为关键词候选（虚词/疑问词，无检索价值）
_STOP_CHARS = set(
    "的了在和与有为对从到把被使让给向往往及或而之其此该等些个中上下方面里内外前后时"
    "哪些什么怎么如何为什么多少哪一年"
)


def _topic_terms(topic: str) -> list[str]:
    """把用户问句降级成可匹配的候选词。

    模型常把整句问句当 topic 传进来（如「《某某管理办法》是哪一年发布的？」），
    直接子串匹配会 0 命中。这里按命中概率从高到低给出候选：

      1. 书名号 / 括号 / 引号里的专名（《某某管理办法》）—— 用户显式指名的，
         高置信，无条件接受（只要求 >= 2 字）。
      2. 按标点 / 空白切分出的片段 —— 必须覆盖原句 >= 25% 且 >= 4 字符。
         否则英文长句会被按空格切成 `proof` / `decoherence` 这类通用词，
         在语料里撞上几块就被当成主题词（RFC 语料实测命中 4 块，
         见 tests/test_domains.py 的 D7）。
      3. 整串（保底，通常匹配不到，会落到 _best_substring 滑窗）。

    与领域无关：不假设书名号里装的是法规还是标准、论文还是合同。
    """
    out: list[str] = []
    n = len(topic.strip())

    def add(s: str, *, quoted: bool = False) -> None:
        s = s.strip()
        if not s or s in out:
            return
        if quoted:
            if len(s) >= 2:
                out.append(s)
            return
        if len(s) < 4:
            return
        if n and len(s) / n < 0.25:
            return
        out.append(s)

    for m in re.findall(r"[《【（(]([^》】）)]{2,40})[》】）)]", topic):
        add(m, quoted=True)
    for m in re.findall(r"[\"'『「]([^\"'』」]{2,40})[\"'』」]", topic):
        add(m, quoted=True)
    for part in re.split(r"[，。；：！？、,.!?;:\s]+", topic):
        add(part)
    add(topic)
    return out


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    doc_id: str
    char_offset: int
    title: str
    date: str
    source: str
    text: str

    def snippet(self, limit: int = SNIPPET_LIMIT) -> str:
        t = self.text.strip()
        return t if len(t) <= limit else t[:limit] + "…"

    def to_dict(self, limit: int = SNIPPET_LIMIT) -> dict:
        """`limit` 由 Corpus 传入它的 `snippet_limit`——构造参数要真的生效，
        否则 `Corpus(path, snippet_limit=100)` 是个静默无效的死参数（L1）。"""
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "char_offset": self.char_offset,
            "title": self.title,
            "date": self.date,
            "source": self.source,
            "snippet": self.snippet(limit),
            "text_length": len(self.text),
        }


def normalize(s: str) -> str:
    """规范化：去所有空白 + 全角标点转半角。用于引用比对。"""
    return _WS.sub("", (s or "").translate(_FULLWIDTH))


@dataclass
class ScanResult:
    """一次引用核验的完整结论：返回的命中列表 + 对**全量命中**的风险扫描。

    B1 的根因就在这个分离：`max_hits` 是展示参数，风险事实必须对全部命中成立。
    否则同一条引用、同一份语料，`verified` 会取决于调用方传了 10 还是 500 ——
    风险命中排在第 11 条之后就被静默丢弃，闸门等于可被参数关掉。

    `hits` 之外的字段都是全量聚合结果，与 `max_hits` 无关。
    """
    quote: str
    qn: str
    qlen: int                 # 规范化后的长度（零宽/空白不计，见 H1）
    total: int
    matched: int = 0
    hits: list[dict] = field(default_factory=list)
    # ---- 全量风险扫描（与 max_hits 无关）----
    omitted_negation: bool = False
    long_omission: bool = False
    # R1/A5：引用停在「不得少于」这类量词比较词上、原文紧接着数字。
    dangling_comparison: bool = False
    negation_words: list[str] = field(default_factory=list)
    gap_max: int = 0
    sentence_negation: bool = False
    sentence_example: str = ""
    # 带否定的邻句块数。`sentence_negation` 是 any 语义（有一块就算），对
    # 高频短语必然误报：实测「优化营商环境条例」命中 379 块里只有 18 块
    # （4.75%）邻句带否定，「一网通办」387 块里 42 块（10.85%）—— 全是少数派。
    # 而 A2 要拦的「条款片段」场景，命中块几乎全带否定（比例接近 1）。
    # 所以判定该用比例，不该用存在性。
    sentence_neg_blocks: int = 0
    # R4（第三轮对抗）：边界外侧被引用丢掉的限定语（例外/条件/强度/主体范围）。
    # 非空 ⇒ 引用把局部规则读成了普遍规则。
    dropped_qualifiers: list[dict] = field(default_factory=list)
    # ---- 引用本身的属性 ----
    short: bool = False       # 短于可核验下限（≠ 语料里不存在）
    match_kinds: list[str] = field(default_factory=list)
    # 省略号分段里因过短而未参与匹配的段。非空 ⇒ 这条引用有「没核验的部分」，
    # 命中成立也不能当原文引用（M6）。
    dropped_segments: list[str] = field(default_factory=list)

    @property
    def specificity(self) -> float:
        return round(self.matched / max(1, self.total), 4)

    @property
    def generic(self) -> bool:
        return self.matched >= GENERIC_MIN_BLOCKS and self.specificity >= GENERIC_RATIO

    @property
    def fragment(self) -> bool:
        return self.qlen < FRAGMENT_CHARS

    @property
    def block_hits(self) -> int:
        return self.matched

    @property
    def sentence_neg_ratio(self) -> float:
        """带否定邻句的命中块占全部命中块的比例。

        用比例而不是存在性：条款片段（A2 要拦的）命中块几乎全带否定（≈1.0），
        高频短语（「优化营商环境条例」4.75%）只是邻句噪声。阈值 0.5 把两者分开。
        """
        return round(self.sentence_neg_blocks / max(1, self.matched), 4)

    @property
    def verbatim(self) -> bool:
        return any(k in ("exact", "normalized") for k in self.match_kinds)


def _absorb(rep: ScanResult, fields: dict) -> None:
    """把一次命中的风险事实并进整轮结论。只升不降（any 语义）。"""
    if fields.get("omitted_negation"):
        rep.omitted_negation = True
        for w in fields.get("negation_words") or ():
            if w not in rep.negation_words:
                rep.negation_words.append(w)
    if fields.get("long_omission"):
        rep.long_omission = True
    if fields.get("dangling_comparison"):
        rep.dangling_comparison = True
    for dq in fields.get("dropped_qualifiers") or ():
        if dq not in rep.dropped_qualifiers:
            rep.dropped_qualifiers.append(dq)
    g = fields.get("gap_max") or 0
    if g > rep.gap_max:
        rep.gap_max = g
    if fields.get("sentence_negation"):
        # 计数无条件累加；`sentence_negation` 保留 any 语义供展示，判定看 ratio。
        rep.sentence_neg_blocks += 1
        if not rep.sentence_negation:
            rep.sentence_negation = True
            rep.sentence_example = fields.get("context_sentence") or ""


def format_verify_result(rep: ScanResult, *, strict: bool = False) -> dict:
    """Format a ScanResult into the QuoteVerification-1.0 verify_quote response dict."""
    hits = rep.hits
    verbatim = rep.verbatim
    risk_flags: list[str] = []
    if rep.omitted_negation:
        risk_flags.append("omitted_negation")
    if rep.long_omission:
        risk_flags.append("long_omission")
    if rep.dropped_segments:
        risk_flags.append("unverified_segment")
    if rep.sentence_neg_ratio >= 0.5 and not rep.fragment:
        risk_flags.append("context_negation")
    if rep.dangling_comparison:
        risk_flags.append("dangling_comparison")
    if rep.dropped_qualifiers:
        risk_flags.append("dropped_qualifier")
    partial = bool(risk_flags)
    verified = bool(hits) and not partial
    if strict and hits:
        strict_flags = []
        if rep.fragment:
            strict_flags.append("fragment")
        if rep.generic:
            strict_flags.append("generic")
        if rep.sentence_negation:
            strict_flags.append("context_negation")
        if strict_flags:
            risk_flags = list(dict.fromkeys(risk_flags + strict_flags))
            partial = True
            verified = False
    if rep.short:
        msg = (f"引用规范化后仅 {rep.qlen} 字，短于可核验下限"
               f"（{MIN_QUOTE_CHARS} 字），无法核验——这不等于语料中"
               "不存在，请补充成完整句子再查。")
    elif not hits:
        msg = "语料中未找到该引用，不能作为依据使用。"
    elif "omitted_negation" in risk_flags:
        words = rep.negation_words
        msg = ("引用内容在语料中存在，但省略或边界处含否定/转折词（原文侧："
               + "、".join(words[:5])
               + "），引用把否定框架去掉了，语义可能反转——不能当原文引用。")
    elif "long_omission" in risk_flags:
        msg = (f"引用内容在语料中存在，但被省略的原文跨度达 {rep.gap_max} 字"
               "（阈值 40），两段原文相距过远，属拼接而非省略——"
               "不能当原文引用。")
    elif "unverified_segment" in risk_flags:
        msg = (f"引用内容在语料中存在，但省略号后有 {len(rep.dropped_segments)}"
               f" 段过短（{'、'.join(rep.dropped_segments[:5])}），"
               "短于分段下限、未参与核验——不能当原文引用，"
               "请把这些段补成完整句子再查。")
    elif "dangling_comparison" in risk_flags:
        msg = ("引用在量词比较词上截断（「不得少于/不超过…」），原文紧接着"
               "就是具体数字——数量是这句话的全部信息量，不能当原文引用，"
               "请把数字一并引出。")
    elif "dropped_qualifier" in risk_flags:
        _kinds = {"exception": "例外", "condition": "条件",
                  "strength": "限定强度", "scope": "主体范围"}
        _shown = "、".join(
            f"「{d['text']}」（{_kinds.get(d['kind'], d['kind'])}）"
            for d in rep.dropped_qualifiers[:4])
        msg = ("引用内容在语料中存在，但原文在被引用片段旁边还有限定语、"
               f"引用没有带上：{_shown}——丢掉限定语会把局部规则读成普遍"
               "规则（范围/条件/例外/强度被削掉），不能当原文引用，"
               "请连同限定语一起引出。")
    elif "context_negation" in risk_flags:
        msg = ("引用内容在语料中存在，但所在原句含否定/转折框架而引用不含"
               f"（原句：「{rep.sentence_example[:60]}…」）——引用等于把"
               "禁止性表述读成事实陈述，不能当原文引用，请回到原句核对。")
    elif verbatim:
        msg = "引用逐字可在语料中核实。"
    else:
        msg = ("引用内容可在语料中核实，但为省略写法（含「……」），非逐字——"
               "如需精确回查请让模型给出原文。")
    generic = rep.generic
    if generic and hits:
        msg += (f" 注意：该引用命中 {rep.block_hits} 块"
                f"（占语料 {rep.specificity:.1%}），区分度低，"
                "不宜单独作为依据。")
    fragment = rep.fragment
    if fragment and hits:
        if rep.sentence_negation:
            msg += (f" 警告：该引用仅 {rep.qlen} 字，是原句的一截；"
                    f"所在原句含否定/转折（「{rep.sentence_example[:40]}…」），"
                    "单独引用可能把禁止性表述读成事实陈述，请回到原句核对。")
        else:
            msg += (f" 提示：该引用仅 {rep.qlen} 字，只能证明这些字"
                    "在语料中出现过，不能证明整句语境。")
    return {
        "quote": rep.quote,
        "verified": verified,
        "partial": partial,
        "verbatim": verbatim,
        "risk_flags": risk_flags,
        "match_kinds": rep.match_kinds,
        "hit_count": rep.matched,
        "returned_hits": len(hits),
        "dropped_segments": rep.dropped_segments,
        "dropped_qualifiers": rep.dropped_qualifiers,
        "specificity": rep.specificity,
        "generic": generic,
        "fragment": fragment,
        "hits": hits,
        "message": msg,
    }


def _is_sqlite_file(path: str) -> bool:
    if path.startswith("file:"):
        return True
    low = path.lower()
    if low.endswith((".db", ".sqlite", ".sqlite3")):
        return True
    if os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                return f.read(16) == b"SQLite format 3\x00"
        except OSError:
            return False
    return False


def _matching_sidecar_db(path: str) -> str | None:
    """Return a prebuilt sidecar SQLite index DB if it matches path's size/mtime."""
    if not os.path.isfile(path) or path.startswith("file:"):
        return None
    abs_p = os.path.abspath(path)
    cands = [
        abs_p + ".fts5.db",
        os.path.join(os.path.dirname(abs_p), "chunks_fts5.db"),
    ]
    st = os.stat(abs_p)
    for dbp in cands:
        if not os.path.isfile(dbp):
            continue
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            rows = dict(con.execute(
                "SELECT k, v FROM meta WHERE k IN ('data_path','src_size','src_mtime_ns','schema_version')"
            ).fetchall())
            con.close()
            if (rows.get("schema_version") == "1"
                    and os.path.basename(rows.get("data_path", "")) == os.path.basename(abs_p)
                    and rows.get("src_size") == str(st.st_size)
                    and rows.get("src_mtime_ns") == str(st.st_mtime_ns)):
                return dbp
        except Exception:
            continue
    return None


def _decode_postings(comp: int, blob: bytes) -> array.array:
    raw = zlib.decompress(blob) if comp == 1 else blob
    arr = array.array("I")
    arr.frombytes(raw)
    return arr


def _fts5_phrase(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


class _SQLiteChunkMap(Mapping):
    """Lazy read-only Mapping proxy for chunks stored in SQLite (zero full-corpus RAM load)."""

    def __init__(self, corpus_obj: Corpus) -> None:
        self._c = corpus_obj

    def __len__(self) -> int:
        return self._c._total_chunks

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        con = self._c._conn()
        row = con.execute("SELECT 1 FROM chunks WHERE cid = ?", (key,)).fetchone()
        return row is not None

    def __getitem__(self, key: str) -> Chunk:
        c = self._c.lookup(key)
        if c is None:
            raise KeyError(key)
        return c

    def get(self, key: str, default=None):
        if not isinstance(key, str):
            return default
        c = self._c.lookup(key)
        return default if c is None else c

    def __iter__(self) -> Iterator[str]:
        con = self._c._conn()
        cur = con.execute("SELECT cid FROM chunks ORDER BY id")
        while True:
            batch = cur.fetchmany(1024)
            if not batch:
                break
            for (cid,) in batch:
                yield cid

    def values(self) -> Iterator[Chunk]:  # type: ignore[override]
        con = self._c._conn()
        cur = con.execute(
            "SELECT c.cid, d.doc_id, c.char_offset, d.title, d.date, d.source, c.ztext "
            "FROM chunks c JOIN docs d ON c.doc_idx = d.doc_idx ORDER BY c.id"
        )
        while True:
            batch = cur.fetchmany(256)
            if not batch:
                break
            for cid, doc_id, off, title, date, source, ztext in batch:
                yield Chunk(
                    chunk_id=cid, doc_id=doc_id, char_offset=off,
                    title=title, date=date, source=source,
                    text=zlib.decompress(ztext).decode("utf-8"),
                )


class _SQLiteDocMap(Mapping):
    """Lazy read-only Mapping proxy for document metadata stored in SQLite."""

    def __init__(self, corpus_obj: Corpus) -> None:
        self._c = corpus_obj

    def __len__(self) -> int:
        return self._c._total_docs

    def __getitem__(self, doc_id: str) -> dict:
        con = self._c._conn()
        row = con.execute(
            "SELECT doc_id, title, date, source FROM docs WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        if row is None:
            raise KeyError(doc_id)
        return {"doc_id": row[0], "title": row[1], "date": row[2], "source": row[3], "chunks": []}

    def __iter__(self) -> Iterator[str]:
        con = self._c._conn()
        cur = con.execute("SELECT doc_id FROM docs ORDER BY doc_idx")
        while True:
            batch = cur.fetchmany(1024)
            if not batch:
                break
            for (did,) in batch:
                yield did


class Corpus:
    """语料库索引与核验引擎：支持内存倒排（jsonl/jsonl.gz）与 SQLite 全量索引（<1ms）。"""

    def __init__(self, path: str = DATA_FILE, snippet_limit: int = SNIPPET_LIMIT):
        self.path = path
        self.snippet_limit = snippet_limit
        self._db_mode = False
        self._db_path: str | None = None
        self._tls = threading.local()
        self._meta: dict[str, str] = {}
        self._total_chunks = 0
        self._total_docs = 0

        self.chunks: dict[str, Chunk] | _SQLiteChunkMap = {}
        self.docs: dict[str, dict] | _SQLiteDocMap = {}
        self._norm_text: dict[str, str] = {}
        self._ordered_chunks: list[Chunk] = []
        self._inv: dict[str, list[int]] | None = None
        self._inv_lock = threading.Lock()

        if _is_sqlite_file(self.path):
            self._init_sqlite(self.path)
        else:
            sidecar = _matching_sidecar_db(self.path)
            if sidecar is not None:
                self._init_sqlite(sidecar)
            else:
                self._load()

    def _init_sqlite(self, db_path: str) -> None:
        if not db_path.startswith("file:") and not os.path.isfile(db_path):
            raise FileNotFoundError(f"SQLite 索引库不存在：{db_path}")
        self._db_mode = True
        self._db_path = db_path
        con = self._conn()
        self._meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        self._total_chunks = int(self._meta.get("total_chunks") or con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        self._total_docs = int(self._meta.get("total_docs") or con.execute("SELECT COUNT(*) FROM docs").fetchone()[0])
        has_gdf = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdf'").fetchone()
        # gdf = compact gram->df directory (dense pages); fall back to inv on older DBs
        self._df_table = "gdf" if has_gdf else "inv"
        self.chunks = _SQLiteChunkMap(self)  # type: ignore[assignment]
        self.docs = _SQLiteDocMap(self)      # type: ignore[assignment]

    def _db_uri(self) -> str:
        assert self._db_path is not None
        if self._db_path.startswith("file:"):
            return self._db_path
        return f"file:{os.path.abspath(self._db_path)}?mode=ro"

    def _conn(self) -> sqlite3.Connection:
        con = getattr(self._tls, "con", None)
        if con is None:
            con = sqlite3.connect(self._db_uri(), uri=True, check_same_thread=False)
            con.execute("PRAGMA query_only = ON")
            con.execute("PRAGMA mmap_size = 536870912")
            con.execute("PRAGMA cache_size = -65536")
            self._tls.con = con
        return con

    def close(self) -> None:
        con = getattr(self._tls, "con", None)
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
            self._tls.con = None

    def _load(self) -> None:
        if not os.path.isfile(self.path):
            raise FileNotFoundError(
                f"语料数据不存在：{self.path}。"
                f"请先运行 scripts/build_data.py 生成。"
            )
        opener = gzip.open if self.path.endswith(".gz") else open
        with opener(self.path, "rt", encoding="utf-8") as f:
            # 带行号解析：15,000 行里坏一行，没有行号就只能二分定位。
            # 行号是**解压后**的逻辑行号（gzip 的 JSONDecodeError 报的是流内
            # 偏移，跟文件行号对不上，排障时没用）——M7。
            for n, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = _json_loads(line)
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        msg = e.msg
                    else:
                        try:
                            json.loads(line)
                            msg = str(e)
                        except json.JSONDecodeError as je:
                            msg = je.msg
                    raise ValueError(
                        f"{self.path}: 第 {n} 行: JSON 解析失败（{msg}）"
                    ) from e
                try:
                    c = Chunk(
                        chunk_id=d["chunk_id"],
                        doc_id=d.get("doc_id", ""),
                        char_offset=int(d.get("char_offset", 0)),
                        title=d.get("title", ""),
                        date=d.get("date", ""),
                        source=d.get("source", ""),
                        text=d.get("text", ""),
                    )
                except (KeyError, TypeError, ValueError) as e:
                    raise ValueError(
                        f"{self.path}: 第 {n} 行: 字段非法（{type(e).__name__}: {e}）"
                    ) from e
                self.chunks[c.chunk_id] = c  # type: ignore[index]
                self._ordered_chunks.append(c)
                doc = self.docs.setdefault(  # type: ignore[union-attr]
                    c.doc_id,
                    {"doc_id": c.doc_id, "title": c.title, "date": c.date,
                     "source": c.source, "chunks": []},
                )
                doc["chunks"].append(c.chunk_id)
        self._total_chunks = len(self._ordered_chunks)
        self._total_docs = len(self.docs)

    def _ensure_mem_inv(self) -> dict[str, list[int]]:
        inv = self._inv
        if inv is not None:
            return inv
        with self._inv_lock:
            if self._inv is not None:
                return self._inv
            built: dict[str, list[int]] = defaultdict(list)
            norm_cache = self._norm_text
            for idx, c in enumerate(self._ordered_chunks):
                cn = norm_cache.get(c.chunk_id)
                if cn is None:
                    cn = normalize(c.text)
                    norm_cache[c.chunk_id] = cn
                n = len(cn)
                if n >= 3:
                    for g in {cn[j:j + 3] for j in range(n - 2)}:
                        built[g].append(idx)
            self._inv = dict(built)
            return self._inv

    # ---- 工具 1：精确回查 ----
    def lookup(self, chunk_id: str) -> Chunk | None:
        if not isinstance(chunk_id, str):
            return None
        cid = chunk_id.strip()
        if not cid:
            return None
        if not self._db_mode:
            return self.chunks.get(cid)  # type: ignore[return-value]
        con = self._conn()
        row = con.execute(
            "SELECT c.cid, d.doc_id, c.char_offset, d.title, d.date, d.source, c.ztext "
            "FROM chunks c JOIN docs d ON c.doc_idx = d.doc_idx WHERE c.cid = ?",
            (cid,),
        ).fetchone()
        if row is None:
            return None
        return Chunk(
            chunk_id=row[0], doc_id=row[1], char_offset=row[2],
            title=row[3], date=row[4], source=row[5],
            text=zlib.decompress(row[6]).decode("utf-8"),
        )

    # ---- 工具 2：引用验证 ----
    def _norm(self, c: Chunk) -> str:
        n = self._norm_text.get(c.chunk_id)
        if n is None:
            n = normalize(c.text)
            self._norm_text[c.chunk_id] = n
        return n

    def _inv_cands_mem(self, segs: list[str]) -> list[int] | None:
        grams = list(dict.fromkeys(
            s[j:j + 3] for s in segs for j in range(len(s) - 2)
        ))
        if not grams:
            return None
        inv = self._ensure_mem_inv()
        lists: list[list[int]] = []
        for g in grams:
            lst = inv.get(g)
            if not lst:
                return []
            lists.append(lst)
        lists.sort(key=len)
        cands = set(lists[0])
        for lst in lists[1:]:
            if len(cands) <= 16 and len(lst) > len(cands) * 40:
                break
            cands.intersection_update(lst)
            if not cands:
                return []
            if len(cands) <= 4:
                break
        return sorted(cands)

    def _inv_cands_sqlite(self, segs: list[str]) -> list[int] | None:
        grams = list(dict.fromkeys(
            s[j:j + 3] for s in segs for j in range(len(s) - 2)
        ))
        if not grams:
            return None
        con = self._conn()
        df_rows: list[tuple[str, int]] = []
        # Chunk IN-clauses cleanly well below SQLite's variable limit
        for i in range(0, len(grams), 200):
            batch = grams[i:i + 200]
            ph = ",".join("?" * len(batch))
            df_rows.extend(con.execute(f"SELECT gram, df FROM {self._df_table} WHERE gram IN ({ph})", batch).fetchall())
        if len(df_rows) < len(grams):
            return []
        df_rows.sort(key=lambda r: r[1])
        if df_rows[0][1] == 0:
            return []

        first_g = df_rows[0][0]
        comp, blob = con.execute("SELECT comp, postings FROM inv WHERE gram = ?", (first_g,)).fetchone()
        cands = set(_decode_postings(comp, blob))
        if len(cands) <= 1:
            return sorted(cands)

        for idx, (g, df) in enumerate(df_rows[1:], 1):
            if len(cands) <= 16 and df > len(cands) * 40:
                break
            # Cost cut-off: once 2+ lists are intersected, decoding a posting list far larger
            # than the surviving candidate set costs more than just text-checking those
            # candidates (each is verified by an exact substring find anyway, so stopping
            # early can only add candidates, never drop a true hit).
            if idx >= 2 and df > len(cands) * 64:
                break
            comp, blob = con.execute("SELECT comp, postings FROM inv WHERE gram = ?", (g,)).fetchone()
            arr = _decode_postings(comp, blob)
            if len(cands) * 32 < len(arr):
                filtered = set()
                n_arr = len(arr)
                for x in cands:
                    p = bisect.bisect_left(arr, x)
                    if p < n_arr and arr[p] == x:
                        filtered.add(x)
                cands = filtered
            else:
                cands.intersection_update(arr)
            if not cands:
                return []
            if idx >= 2 and len(cands) <= 4:
                break
        return sorted(cands)

    def _fetch_sqlite_rows(self, rowids: list[int]):
        con = self._conn()
        sql_head = (
            "SELECT c.id, c.cid, d.doc_id, c.char_offset, d.title, d.date, d.source, c.flags, c.ztext "
            "FROM chunks c JOIN docs d ON c.doc_idx = d.doc_idx WHERE c.id IN ("
        )
        for i in range(0, len(rowids), 500):
            batch = rowids[i:i + 500]
            ph = ",".join("?" * len(batch))
            for row in con.execute(sql_head + ph + ") ORDER BY c.id", batch).fetchall():
                yield row

    def _iter_all_sqlite_rows(self):
        con = self._conn()
        cur = con.execute(
            "SELECT c.id, c.cid, d.doc_id, c.char_offset, d.title, d.date, d.source, c.flags, c.ztext "
            "FROM chunks c JOIN docs d ON c.doc_idx = d.doc_idx ORDER BY c.id"
        )
        while True:
            batch = cur.fetchmany(500)
            if not batch:
                break
            for row in batch:
                yield row

    @staticmethod
    def _record_hit(
        rep: ScanResult,
        c: Chunk,
        snippet_limit: int,
        match_kind: str,
        body: str,
        spans: list[tuple[int, int]],
        qn: str,
        q_marks: list[str],
        probe_sentence: bool,
        max_hits: int,
        flags: int,
        need_dq: bool,
        need_quant: bool,
        extra_hit_fields: dict | None = None,
    ) -> None:
        if len(rep.hits) < max_hits:
            h = {**c.to_dict(snippet_limit), "match": match_kind}
            if extra_hit_fields:
                h.update(extra_hit_fields)
            h.update(_risk_fields(body, spans, qn, q_marks))
            rep.hits.append(h)
            _absorb(rep, h)
            return

        # Fast skip when precomputed chunk flags prove zero risk markers exist in this chunk
        has_gaps = len(spans) > 1
        need_risk = has_gaps or (flags & 1) or (need_dq and (flags & 2)) or (need_quant and (flags & 4))
        if need_risk:
            f, _ = _risk_core(body, spans, qn, q_marks)
            _absorb(rep, f)
        if probe_sentence and (flags & 1):
            s = _sentence_of(body, spans[0][0], spans[-1][1])
            if _negation_marks(s):
                rep.sentence_neg_blocks += 1
                if not rep.sentence_negation:
                    rep.sentence_negation = True
                    rep.sentence_example = s

    def verify_report(self, quote: str, max_hits: int = 10,
                      min_len: int = MIN_QUOTE_CHARS) -> ScanResult:
        """在语料中查找引用文本，返回全量风险扫描 + 截断后的命中列表。"""
        q = (quote or "").strip()
        qn = normalize(q)
        qlen = len(qn)
        max_hits = max(0, int(max_hits))
        rep = ScanResult(quote=q, qn=qn, qlen=qlen, total=self._total_chunks)
        if qlen < min_len:
            rep.short = True
            return rep
        q_marks = _negation_marks(qn)
        probe_sentence = not q_marks
        need_dq = qlen >= FRAGMENT_CHARS
        tail_win = _trail(qn, n=8)
        need_quant = any(tail_win.endswith(w) for w in _QUANT_TAIL)

        if not self._db_mode:
            cands_idx = self._inv_cands_mem([qn])
            if cands_idx is None:
                cand_chunks = self._ordered_chunks
            else:
                cand_chunks = [self._ordered_chunks[idx] for idx in cands_idx]

            # ---- Level 1: exact ----
            matched = 0
            for c in cand_chunks:
                j = c.text.find(q)
                if j < 0:
                    continue
                matched += 1
                self._record_hit(
                    rep, c, self.snippet_limit, "exact", c.text, [(j, j + len(q))],
                    qn, q_marks, probe_sentence, max_hits, 0x7, need_dq, need_quant,
                )
            if matched:
                rep.matched = matched
                return self._seal(rep)

            # ---- Level 2: normalized ----
            matched = 0
            for c in cand_chunks:
                cn = self._norm(c)
                j = cn.find(qn)
                if j < 0:
                    continue
                matched += 1
                self._record_hit(
                    rep, c, self.snippet_limit, "normalized", cn, [(j, j + qlen)],
                    qn, q_marks, probe_sentence, max_hits, 0x7, need_dq, need_quant,
                )
            if matched:
                rep.matched = matched
                return self._seal(rep)

            # ---- Level 3: segments ----
            raw_segs = [s.strip() for s in re.split(r"…+|\.{3,}|⋯+", qn)]
            segs = [s for s in raw_segs if len(s) >= MIN_SEGMENT_CHARS]
            dropped = [s for s in raw_segs if s and len(s) < MIN_SEGMENT_CHARS]
            if len(raw_segs) < 2 or not segs:
                return rep
            seg_cands_idx = self._inv_cands_mem(segs)
            seg_chunks = self._ordered_chunks if seg_cands_idx is None else [self._ordered_chunks[idx] for idx in seg_cands_idx]
            matched = 0
            for c in seg_chunks:
                cn = self._norm(c)
                pos: list[int] = []
                start = 0
                for s in segs:
                    j = cn.find(s, start)
                    if j < 0:
                        break
                    pos.append(j)
                    start = j + len(s)
                if len(pos) != len(segs):
                    continue
                matched += 1
                spans = [(pos[i], pos[i] + len(segs[i])) for i in range(len(segs))]
                span = spans[-1][1] - spans[0][0]
                self._record_hit(
                    rep, c, self.snippet_limit, "segments", cn, spans,
                    qn, q_marks, probe_sentence, max_hits, 0x7, need_dq, need_quant,
                    extra_hit_fields={
                        "segments": len(segs),
                        "span_ratio": round(span / max(1, len(cn)), 3),
                    },
                )
            rep.matched = matched
            rep.dropped_segments = dropped
            return self._seal(rep)

        # ---- SQLite backend ----
        cands_ids = self._inv_cands_sqlite([qn])
        decoded_cache: list[tuple[Chunk, int]] | None = [] if (cands_ids is not None and len(cands_ids) <= 500) else None
        if cands_ids is None:
            row_iter = self._iter_all_sqlite_rows()
        elif not cands_ids:
            row_iter = iter(())
        else:
            row_iter = self._fetch_sqlite_rows(cands_ids)

        # ---- Level 1: exact ----
        matched = 0
        for _rid, cid, doc_id, off, title, date, source, flags, ztext in row_iter:
            txt = zlib.decompress(ztext).decode("utf-8")
            c = Chunk(cid, doc_id, off, title, date, source, txt)
            if decoded_cache is not None:
                decoded_cache.append((c, flags))
            j = txt.find(q)
            if j < 0:
                continue
            matched += 1
            self._record_hit(
                rep, c, self.snippet_limit, "exact", txt, [(j, j + len(q))],
                qn, q_marks, probe_sentence, max_hits, flags, need_dq, need_quant,
            )
        if matched:
            rep.matched = matched
            return self._seal(rep)

        # ---- Level 2: normalized ----
        matched = 0
        if decoded_cache is not None:
            for c, flags in decoded_cache:
                cn = normalize(c.text)
                j = cn.find(qn)
                if j < 0:
                    continue
                matched += 1
                self._record_hit(
                    rep, c, self.snippet_limit, "normalized", cn, [(j, j + qlen)],
                    qn, q_marks, probe_sentence, max_hits, flags, need_dq, need_quant,
                )
        elif cands_ids is None or cands_ids:
            row_iter2 = self._iter_all_sqlite_rows() if cands_ids is None else self._fetch_sqlite_rows(cands_ids)
            for _rid, cid, doc_id, off, title, date, source, flags, ztext in row_iter2:
                txt = zlib.decompress(ztext).decode("utf-8")
                cn = normalize(txt)
                j = cn.find(qn)
                if j < 0:
                    continue
                matched += 1
                c = Chunk(cid, doc_id, off, title, date, source, txt)
                self._record_hit(
                    rep, c, self.snippet_limit, "normalized", cn, [(j, j + qlen)],
                    qn, q_marks, probe_sentence, max_hits, flags, need_dq, need_quant,
                )
        if matched:
            rep.matched = matched
            return self._seal(rep)

        # ---- Level 3: segments ----
        raw_segs = [s.strip() for s in re.split(r"…+|\.{3,}|⋯+", qn)]
        segs = [s for s in raw_segs if len(s) >= MIN_SEGMENT_CHARS]
        dropped = [s for s in raw_segs if s and len(s) < MIN_SEGMENT_CHARS]
        if len(raw_segs) < 2 or not segs:
            return rep
        seg_cands_ids = self._inv_cands_sqlite(segs)
        if seg_cands_ids is None:
            seg_iter = self._iter_all_sqlite_rows()
        elif not seg_cands_ids:
            seg_iter = iter(())
        else:
            seg_iter = self._fetch_sqlite_rows(seg_cands_ids)
        matched = 0
        for _rid, cid, doc_id, off, title, date, source, flags, ztext in seg_iter:
            txt = zlib.decompress(ztext).decode("utf-8")
            cn = normalize(txt)
            pos: list[int] = []
            start = 0
            for s in segs:
                j = cn.find(s, start)
                if j < 0:
                    break
                pos.append(j)
                start = j + len(s)
            if len(pos) != len(segs):
                continue
            matched += 1
            c = Chunk(cid, doc_id, off, title, date, source, txt)
            spans = [(pos[i], pos[i] + len(segs[i])) for i in range(len(segs))]
            span = spans[-1][1] - spans[0][0]
            self._record_hit(
                rep, c, self.snippet_limit, "segments", cn, spans,
                qn, q_marks, probe_sentence, max_hits, flags, need_dq, need_quant,
                extra_hit_fields={
                    "segments": len(segs),
                    "span_ratio": round(span / max(1, len(cn)), 3),
                },
            )
        rep.matched = matched
        rep.dropped_segments = dropped
        return self._seal(rep)

    def verify(self, quote: str, max_hits: int = 10,
               min_len: int = MIN_QUOTE_CHARS) -> list[dict]:
        return self.verify_report(quote, max_hits=max_hits, min_len=min_len).hits

    @staticmethod
    def _seal(rep: ScanResult) -> ScanResult:
        rep.match_kinds = sorted({h.get("match", "") for h in rep.hits})
        spec, gen, frag, n = rep.specificity, rep.generic, rep.fragment, rep.matched
        for h in rep.hits:
            h["block_hits"] = n
            h["specificity"] = spec
            h["generic"] = gen
            h["fragment"] = frag
        return rep

    # ---- 工具 3：来源清单 ----
    def _sqlite_title_docs(self, term: str) -> list[tuple[int, str, str, str, str, int]]:
        con = self._conn()
        if len(term) >= 3:
            try:
                rows = con.execute(
                    "SELECT d.doc_idx, d.doc_id, d.title, d.date, d.source, d.chunk_count "
                    "FROM docs_fts JOIN docs d ON docs_fts.rowid = d.doc_idx "
                    "WHERE docs_fts.title MATCH ?",
                    (_fts5_phrase(term),),
                ).fetchall()
                return [r for r in rows if term in r[2]]
            except sqlite3.OperationalError:
                pass
        rows = con.execute(
            "SELECT doc_idx, doc_id, title, date, source, chunk_count FROM docs WHERE instr(title, ?) > 0",
            (term,),
        ).fetchall()
        return rows

    def _sqlite_term_exists(self, term: str) -> bool:
        if self._sqlite_title_docs(term):
            return True
        tn = normalize(term)
        if len(tn) >= 3:
            cands = self._inv_cands_sqlite([tn])
            if not cands:
                return False
            for _rid, _cid, _did, _off, title, _dt, _src, _fl, zb in self._fetch_sqlite_rows(cands):
                txt = zlib.decompress(zb).decode("utf-8")
                if term in txt or term in title:
                    return True
            return False
        con = self._conn()
        cur = con.execute("SELECT ztext FROM chunks")
        while True:
            batch = cur.fetchmany(500)
            if not batch:
                break
            for (zb,) in batch:
                if term in zlib.decompress(zb).decode("utf-8"):
                    return True
        return False

    def _sqlite_count_sub(self, sub: str, cap: int) -> int:
        n = 0
        title_docs = self._sqlite_title_docs(sub)
        title_doc_idxs = set()
        for didx, _did, _title, _dt, _src, cc in title_docs:
            title_doc_idxs.add(didx)
            n += cc
            if n >= cap:
                return n
        sn = normalize(sub)
        if len(sn) >= 3:
            cands = self._inv_cands_sqlite([sn])
            if not cands:
                return n
            # Cheap upper bound: if even title hits + total trigram cands < cap, still count accurately
            con = self._conn()
            for i in range(0, len(cands), 500):
                batch = cands[i:i + 500]
                ph = ",".join("?" * len(batch))
                for didx, zb in con.execute(f"SELECT doc_idx, ztext FROM chunks WHERE id IN ({ph})", batch).fetchall():
                    if didx in title_doc_idxs:
                        continue
                    if sub in zlib.decompress(zb).decode("utf-8"):
                        n += 1
                        if n >= cap:
                            return n
            return n
        return n

    def _mem_term_exists(self, term: str) -> bool:
        tn = normalize(term)
        if len(tn) >= 3:
            cands = self._inv_cands_mem([tn])
            if cands:
                for idx in cands:
                    c = self._ordered_chunks[idx]
                    if term in c.text or term in c.title:
                        return True
            return any(term in d["title"] for d in self.docs.values())
        return any(term in c.text or term in c.title for c in self._ordered_chunks)

    def _mem_count_sub(self, sub: str, cap: int) -> int:
        n = 0
        seen_ids: set[int] = set()
        sn = normalize(sub)
        if len(sn) >= 3:
            cands = self._inv_cands_mem([sn])
            if cands:
                for idx in cands:
                    c = self._ordered_chunks[idx]
                    if sub in c.text or sub in c.title:
                        n += 1
                        seen_ids.add(idx)
                        if n >= cap:
                            return n
            # Check title-only hits where text did not contain sub
            if any(sub in d["title"] for d in self.docs.values()):
                for idx, c in enumerate(self._ordered_chunks):
                    if idx not in seen_ids and sub in c.title:
                        n += 1
                        if n >= cap:
                            return n
            return n
        for c in self._ordered_chunks:
            if sub in c.text or sub in c.title:
                n += 1
                if n >= cap:
                    break
        return n

    def sources(self, topic: str | None = None, top: int = 30) -> dict:
        top = min(max(0, int(top)), TOP_MAX)
        topic = (topic or "").strip()
        if len(topic) > TOPIC_MAX:
            topic = topic[:TOPIC_MAX]

        if self._db_mode and not topic:
            by_src_all = _json_loads(self._meta.get("by_source_top200") or "{}")
            by_yr = _json_loads(self._meta.get("by_year") or "{}")
            docs_all = _json_loads(self._meta.get("top_docs") or "[]")
            return {
                "topic": None,
                "matched_by": None,
                "matched_chunks": self._total_chunks,
                "matched_docs": self._total_docs,
                "by_source": dict(list(by_src_all.items())[:top]),
                "by_year": by_yr,
                "documents": docs_all[:top],
            }

        matched_by = None
        if topic:
            exists_fn = self._sqlite_term_exists if self._db_mode else self._mem_term_exists
            for term in _topic_terms(topic):
                if exists_fn(term):
                    topic, matched_by = term, term
                    break
            else:
                found = self._best_substring(topic)
                if found:
                    topic, matched_by = found, found

        by_source: dict[str, int] = {}
        by_year: dict[str, int] = {}
        by_doc: dict[str, dict] = {}

        if self._db_mode:
            title_docs = self._sqlite_title_docs(topic)
            title_doc_idxs: set[int] = set()
            for didx, did, title, date, source, cc in title_docs:
                title_doc_idxs.add(didx)
                sk = source or "(未知)"
                by_source[sk] = by_source.get(sk, 0) + cc
                yk = (date or "")[:4] or "(未知)"
                by_year[yk] = by_year.get(yk, 0) + cc
                by_doc[did] = {"doc_id": did, "title": title, "date": date, "source": source, "chunks": cc}

            tn = normalize(topic)
            if len(tn) >= 3:
                cands = self._inv_cands_sqlite([tn]) or []
                con = self._conn()
                for i in range(0, len(cands), 500):
                    batch = cands[i:i + 500]
                    ph = ",".join("?" * len(batch))
                    rows = con.execute(
                        "SELECT d.doc_idx, d.doc_id, d.title, d.date, d.source, c.ztext "
                        f"FROM chunks c JOIN docs d ON c.doc_idx = d.doc_idx WHERE c.id IN ({ph})",
                        batch,
                    ).fetchall()
                    for didx, did, title, date, source, zb in rows:
                        if didx in title_doc_idxs:
                            continue
                        if topic not in zlib.decompress(zb).decode("utf-8"):
                            continue
                        sk = source or "(未知)"
                        by_source[sk] = by_source.get(sk, 0) + 1
                        yk = (date or "")[:4] or "(未知)"
                        by_year[yk] = by_year.get(yk, 0) + 1
                        d = by_doc.setdefault(did, {"doc_id": did, "title": title, "date": date, "source": source, "chunks": 0})
                        d["chunks"] += 1
            else:
                # Short normalized terms have no trigram postings. Stream only
                # the five fields the existing ordered scan actually consumes.
                rows = self._conn().execute(
                    "SELECT d.doc_id, d.title, d.date, d.source, c.ztext "
                    "FROM chunks c JOIN docs d ON c.doc_idx = d.doc_idx ORDER BY c.id"
                )
                for did, title, date, source, zb in rows:
                    if did in by_doc and topic in title:
                        continue
                    if topic not in zlib.decompress(zb).decode("utf-8"):
                        continue
                    sk = source or "(未知)"
                    by_source[sk] = by_source.get(sk, 0) + 1
                    yk = (date or "")[:4] or "(未知)"
                    by_year[yk] = by_year.get(yk, 0) + 1
                    d = by_doc.setdefault(did, {"doc_id": did, "title": title, "date": date, "source": source, "chunks": 0})
                    d["chunks"] += 1
        else:
            if topic:
                tn = normalize(topic)
                if len(tn) >= 3:
                    cands_idx = self._inv_cands_mem([tn]) or []
                    hit_docs = {d["doc_id"] for d in self.docs.values() if topic in d["title"]}
                    if hit_docs:
                        cand_chunks = self._ordered_chunks
                    else:
                        cand_chunks = [self._ordered_chunks[idx] for idx in cands_idx]
                else:
                    cand_chunks = self._ordered_chunks
            else:
                cand_chunks = self._ordered_chunks

            for c in cand_chunks:
                if topic and topic not in c.text and topic not in c.title:
                    continue
                by_source[c.source or "(未知)"] = by_source.get(c.source or "(未知)", 0) + 1
                y = (c.date or "")[:4] or "(未知)"
                by_year[y] = by_year.get(y, 0) + 1
                d = by_doc.setdefault(
                    c.doc_id, {"doc_id": c.doc_id, "title": c.title,
                               "date": c.date, "source": c.source, "chunks": 0}
                )
                d["chunks"] += 1

        n = sum(by_source.values())
        out = {
            "topic": topic or None,
            "matched_by": matched_by,
            "matched_chunks": n,
            "matched_docs": len(by_doc),
            "by_source": dict(sorted(by_source.items(), key=lambda kv: -kv[1])[:top]),
            "by_year": dict(sorted(by_year.items())),
            "documents": sorted(by_doc.values(), key=lambda d: -d["chunks"])[:top],
        }
        if topic and n == 0:
            out["hint"] = ("没匹配到。topic 要传 2-6 字的专名或术语"
                           "（书名号、引号里的名词通常合适），不要传整句问句。")
        return out

    def _best_substring(self, topic: str, min_hits: int | None = None) -> str | None:
        if min_hits is None:
            min_hits = max(5, self._total_chunks // 200)
        if sum(1 for ch in topic if ch.isascii() and ch.isalpha()) * 2 > len(topic):
            return self._best_word_span(topic, min_hits)
        cap = max(50, min_hits)
        count_fn = self._sqlite_count_sub if self._db_mode else self._mem_count_sub
        best, best_n = None, 0
        windows = 0
        for size in (8, 6, 5, 4):
            if len(topic) < size:
                continue
            for i in range(len(topic) - size + 1):
                windows += 1
                if windows > WINDOW_MAX:
                    return best if best_n >= min_hits else None
                sub = topic[i:i + size]
                if not sub.strip() or sub[0] in _STOP_CHARS or sub[-1] in _STOP_CHARS:
                    continue
                n = count_fn(sub, cap)
                if n > best_n:
                    best, best_n = sub, n
                    if n >= cap:
                        return best
            if best_n >= min_hits:
                return best
        return None

    def _best_word_span(self, topic: str, min_hits: int) -> str | None:
        words = [w for w in re.findall(r"[A-Za-z0-9]+", topic) if len(w) >= 4]
        cap = max(50, min_hits)
        count_fn = self._sqlite_count_sub if self._db_mode else self._mem_count_sub
        best, best_n = None, 0
        for span in (2, 3, 1):
            for i in range(len(words) - span + 1):
                sub = " ".join(words[i:i + span])
                n = count_fn(sub, cap)
                if n > best_n:
                    best, best_n = sub, n
                    if n >= cap:
                        return best
            if best_n >= min_hits:
                return best
        return None

    def stats(self) -> dict:
        if self._db_mode:
            dp = self._meta.get("data_path") or os.path.abspath(self._db_path or self.path)
            return {
                "chunks": self._total_chunks,
                "documents": self._total_docs,
                "sources": int(self._meta.get("total_sources") or 0),
                "data_file": os.path.basename(dp),
                "data_path": dp,
                "db_path": os.path.abspath(self._db_path) if self._db_path and not self._db_path.startswith("file:") else self._db_path,
                "backend": "sqlite",
                "year_range": self._meta.get("year_range") or None,
                "top_sources": _json_loads(self._meta.get("top_sources") or "[]"),
            }
        years = sorted({(c.date or "")[:4] for c in self._ordered_chunks if c.date})
        src_count: dict[str, int] = {}
        for c in self._ordered_chunks:
            k = c.source or "(未知)"
            src_count[k] = src_count.get(k, 0) + 1
        return {
            "chunks": self._total_chunks,
            "documents": self._total_docs,
            "sources": len(src_count),
            "data_file": os.path.basename(self.path),
            "data_path": os.path.abspath(self.path),
            "backend": "memory",
            "year_range": f"{years[0]}-{years[-1]}" if years else None,
            "top_sources": [k for k, _ in sorted(src_count.items(),
                                                key=lambda kv: -kv[1])[:3]],
        }


class FastQuoteVerifier:
    """Thread-safe <1ms full-corpus provenance verifier backed by SQLite trigram/FTS5 + LRU cache."""

    def __init__(
        self,
        path: str | None = None,
        *,
        snippet_limit: int = SNIPPET_LIMIT,
        cache_size: int = 4096,
        warmup: bool = True,
    ) -> None:
        resolved = resolve_full_db_path(path)
        self.corpus = Corpus(resolved, snippet_limit=snippet_limit)
        self.path = resolved
        self.cache_size = max(0, int(cache_size))
        self._cache: OrderedDict[tuple[str, int, bool], dict] = OrderedDict()
        self._lock = threading.Lock()
        self._warm_thread: threading.Thread | None = None
        if warmup and self.corpus._db_mode and getattr(self.corpus, "_df_table", "") == "gdf":
            # Non-blocking: stream the compact gram->df directory (~0.4 GB) into the OS page
            # cache so first-touch lookups skip cold random reads. Purely a cache hint.
            self._warm_thread = threading.Thread(target=self._warm, name="track2-gdf-warmup", daemon=True)
            self._warm_thread.start()

    def _warm(self) -> None:
        try:
            con = sqlite3.connect(self.corpus._db_uri(), uri=True, check_same_thread=False)
            try:
                con.execute("SELECT COUNT(*) FROM gdf").fetchone()
            finally:
                con.close()
        except Exception:
            pass

    def wait_warm(self, timeout: float | None = None) -> bool:
        """Block until the background page-cache warmup finishes (True if done)."""
        t = self._warm_thread
        if t is None:
            return True
        t.join(timeout)
        return not t.is_alive()

    @property
    def backend(self) -> str:
        return "sqlite" if self.corpus._db_mode else "memory"

    @property
    def total_chunks(self) -> int:
        return self.corpus._total_chunks

    def stats(self) -> dict:
        return self.corpus.stats()

    def lookup(self, chunk_id: str) -> Chunk | None:
        return self.corpus.lookup(chunk_id)

    @staticmethod
    def verify_span(text: str, start: int, end: int) -> dict:
        """Apply the existing exact-hit risk rules to one specified raw-text span."""
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
            raise ValueError("invalid quote span")
        quote = text[start:end]
        qn = normalize(quote)
        rep = ScanResult(quote=quote, qn=qn, qlen=len(qn), total=1)
        if rep.qlen < MIN_QUOTE_CHARS:
            rep.short = True
        else:
            hit = _risk_fields(text, [(start, end)], qn, _negation_marks(qn))
            _absorb(rep, hit)
            rep.hits = [{"match": "exact", **hit}]
            rep.matched = 1
        return format_verify_result(Corpus._seal(rep))

    def lookup_dict(self, chunk_id: str, *, include_text: bool = True) -> dict | None:
        cid_s = chunk_id if isinstance(chunk_id, str) else ("" if chunk_id is None else str(chunk_id))
        c = self.corpus.lookup(cid_s)
        if c is None:
            return {
                "found": False,
                "chunk_id": cid_s,
                "message": "语料中不存在该 chunk_id，该引用无法核实。",
            }
        out = {"found": True, **c.to_dict(self.corpus.snippet_limit)}
        if include_text:
            out["text"] = c.text
        return out

    def verify_report(self, quote: str, max_hits: int = 10,
                      min_len: int = MIN_QUOTE_CHARS) -> ScanResult:
        return self.corpus.verify_report(quote, max_hits=max_hits, min_len=min_len)

    def verify(self, quote: str, max_hits: int = 10,
               min_len: int = MIN_QUOTE_CHARS) -> list[dict]:
        return self.verify_report(quote, max_hits=max_hits, min_len=min_len).hits

    def verify_quote(self, quote: str, max_hits: int = 10, strict: bool = False) -> dict:
        q = str(quote or "")
        mh = max(0, int(max_hits))
        st = bool(strict)
        key = (q, mh, st)
        if self.cache_size > 0:
            with self._lock:
                cached = self._cache.get(key)
                if cached is not None:
                    self._cache.move_to_end(key)
                    return dict(cached)
        rep = self.corpus.verify_report(q, max_hits=mh)
        payload = format_verify_result(rep, strict=st)
        if self.cache_size > 0:
            with self._lock:
                self._cache[key] = payload
                self._cache.move_to_end(key)
                while len(self._cache) > self.cache_size:
                    self._cache.popitem(last=False)
            return dict(payload)
        return payload

    def sources(self, topic: str | None = None, top: int = 30) -> dict:
        return self.corpus.sources(topic=topic, top=top)

    def close(self) -> None:
        self.corpus.close()

    def __enter__(self) -> FastQuoteVerifier:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


_VERIFIER_LOCK = threading.Lock()
_VERIFIER_CACHE: dict[str | None, FastQuoteVerifier] = {}


def get_fast_verifier(path: str | None = None) -> FastQuoteVerifier:
    """Return a cached thread-safe FastQuoteVerifier instance."""
    key = os.path.abspath(path) if path and not path.startswith("file:") else path
    with _VERIFIER_LOCK:
        v = _VERIFIER_CACHE.get(key)
        if v is None:
            v = FastQuoteVerifier(path)
            _VERIFIER_CACHE[key] = v
        return v


def fast_verify_quote(
    quote: str,
    max_hits: int = 10,
    strict: bool = False,
    path: str | None = None,
) -> dict:
    """One-call full-corpus QuoteVerification-1.0 check (<1ms)."""
    return get_fast_verifier(path).verify_quote(quote, max_hits=max_hits, strict=strict)
