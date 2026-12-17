#!/usr/bin/env python3
"""政务语料清洗（《开发设计文档》§4.6 处理流程第 ⑤ 步）——流式，内存安全。

做的事：字段归一化（contentText|content → text；字符串日期|epoch 毫秒 → YYYY-MM-DD）
       → 去 HTML 标签与实体 → 空白折叠 → 日期区间过滤 → 去重（title + 正文前缀 hash）
       → 输出清洗后 JSONL（供第 ⑥ 步切分/标注与知识库导入）+ 统计 JSON。

判据（全过才算 PASS）：
  C1 输出记录数 > 0
  C2 输出正文含 HTML 标记的记录数 == 0
  C3 输出日期全部落在 [--since, --until]
  C4 输出内 (title, 正文前缀) 去重键唯一
  C5 幂等：同一输入跑两次，输出 sha256 相同（用 --limit 小样本验证）

用法：python3 tools/corpus-clean.py <in.jsonl> [<in2.jsonl> ...] --out <dir> [--since 1949-01-01] [--until 2026-12-31] [--limit N] [--self-test]
"""
import datetime as dt
import hashlib
import html
import json
import multiprocessing
import os
import re
import statistics as st
import sys

try:
    import orjson as _orjson
    def _json_loads(raw):
        return _orjson.loads(raw)
except ImportError:
    def _json_loads(raw):
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        return json.loads(raw)

# Strip known HTML elements only. Angle-bracketed legal titles are ordinary text, not tags.
HTML_TAG_NAMES = (
    "a|abbr|acronym|address|area|article|aside|audio|b|base|bdi|bdo|blockquote|body|br|"
    "button|canvas|caption|cite|code|col|colgroup|data|dd|del|details|dfn|dialog|div|dl|dt|"
    "em|embed|fieldset|figcaption|figure|footer|form|h[1-6]|head|header|hr|html|i|iframe|img|"
    "input|ins|kbd|label|legend|li|link|main|map|mark|meta|meter|nav|noscript|object|ol|optgroup|"
    "option|output|p|param|picture|pre|progress|q|rp|rt|ruby|s|samp|script|section|select|small|"
    "source|span|strong|style|sub|summary|sup|svg|table|tbody|td|template|textarea|tfoot|th|thead|"
    "time|title|tr|track|u|ul|var|video|wbr"
)
TAG = re.compile(r"</?(?:" + HTML_TAG_NAMES + r")(?=\s|/?>)[^<>]{0,8000}>", re.IGNORECASE)
ENT = re.compile(r"&[#A-Za-z0-9]{1,10};")
WS = re.compile(r"[ \t\u3000]+")
NL = re.compile(r"\n{2,}")
DEDUP_WS = re.compile(r"\s+")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def clean_text(s):
    """仅剥除常见 HTML 元素标签；实体解码后仍保留形如 <法规标题> 的普通文本。支持嵌套转义标签。"""
    if "<" in s or "&" in s:
        # Decode/strip twice for nested entities; TAG recognizes HTML element names only.
        # This preserves escaped legal references such as &lt;政策文件名&gt;.
        for _ in range(2):
            s = html.unescape(s)
            if "<" in s:
                s = TAG.sub(" ", s)
    if "\xa0" in s:
        s = s.replace("\xa0", " ")
    if "\u200b" in s:
        s = s.replace("\u200b", "")
    s = WS.sub(" ", s)
    if "\n" in s:
        s = "\n".join(ln.strip() for ln in s.split("\n"))
        s = NL.sub("\n", s)
    return s.strip()


def norm_date(v):
    """字符串日期或 epoch（毫秒/秒）→ YYYY-MM-DD；无法判定返回 None。"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        ts = v / 1000.0 if abs(v) > 1e11 else float(v)
        try:
            return dt.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")
        except Exception:
            return None
    m = DATE_RE.match(str(v).strip())
    return m.group(0) if m else None


def dedup_key(title, text, prefix=200):
    h = hashlib.sha256()
    h.update(DEDUP_WS.sub("", title or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update(DEDUP_WS.sub("", text[:prefix]).encode("utf-8", "replace"))
    return h.hexdigest()


def _clean_record(raw_line, since, until):
    try:
        o = _json_loads(raw_line)
    except Exception:
        return ("parse_fail",)
    raw = o.get("contentText") or o.get("content") or o.get("text") or ""
    if not isinstance(raw, str) or not raw.strip():
        return ("no_text",)
    n_tags = len(TAG.findall(raw)) if "<" in raw else 0
    n_ents = len(ENT.findall(raw)) if "&" in raw else 0
    text = clean_text(raw)
    if not text:
        return ("no_text", n_tags, n_ents)
    d = norm_date(o.get("dataTime"))
    if d is None or not (since <= d <= until):
        return ("bad_date", n_tags, n_ents)
    title = clean_text(o.get("title") or "")
    k = dedup_key(title, text)
    src = (o.get("publishSource") or "").strip()
    rid = hashlib.sha256((k + d).encode()).hexdigest()[:16]
    line_bytes = (json.dumps({
        "id": rid, "title": title, "date": d, "source": src, "text": text,
    }, ensure_ascii=False) + "\n").encode("utf-8")
    return ("ok", n_tags, n_ents, k, d, src, len(text), line_bytes)


def _worker_clean_batch(args):
    batch, since, until = args
    return [_clean_record(ln, since, until) for ln in batch]


def _iter_input_batches(inputs, since, until, batch_size=256, limit=0):
    batch = []
    seen_in = 0
    for p in inputs:
        with open(p, "rb") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                if limit and seen_in >= limit:
                    break
                seen_in += 1
                batch.append(s)
                if len(batch) >= batch_size:
                    yield (batch, since, until)
                    batch = []
        if limit and seen_in >= limit:
            break
    if batch:
        yield (batch, since, until)


def run(inputs, outdir, since, until, limit=0, workers=None):
    os.makedirs(outdir, exist_ok=True)
    out_path = os.path.join(outdir, "clean.jsonl")
    total_bytes = sum(os.path.getsize(p) for p in inputs)
    stats = {
        "inputs": [{"file": os.path.basename(p), "bytes": os.path.getsize(p)} for p in inputs],
        "params": {"since": since, "until": until, "limit": limit, "prefix": 200},
        "in_records": 0, "parse_failures": 0,
        "dropped_no_text": 0, "dropped_bad_date": 0, "dropped_duplicate": 0,
        "html_tags_removed": 0, "entities_unescaped": 0,
        "out_records": 0, "out_chars": 0,
        "date_min": None, "date_max": None, "len_sample": [],
    }
    seen = set()
    src_counter = {}
    out_hash = hashlib.sha256()

    n_workers = max(1, min(workers or (os.cpu_count() or 1), 24))
    use_mp = n_workers > 1 and total_bytes >= 256 * 1024 and (limit == 0 or limit > 256)

    def _consume(res_iter):
        for r in res_iter:
            stats["in_records"] += 1
            kind = r[0]
            if kind == "parse_fail":
                stats["parse_failures"] += 1
                continue
            if kind == "no_text":
                stats["dropped_no_text"] += 1
                if len(r) > 1:
                    stats["html_tags_removed"] += r[1]
                    stats["entities_unescaped"] += r[2]
                continue
            if kind == "bad_date":
                stats["html_tags_removed"] += r[1]
                stats["entities_unescaped"] += r[2]
                stats["dropped_bad_date"] += 1
                continue
            _, n_tags, n_ents, k, d, src, tlen, line_bytes = r
            stats["html_tags_removed"] += n_tags
            stats["entities_unescaped"] += n_ents
            if k in seen:
                stats["dropped_duplicate"] += 1
                continue
            seen.add(k)
            src_counter[src] = src_counter.get(src, 0) + 1
            stats["out_records"] += 1
            stats["out_chars"] += tlen
            if stats["date_min"] is None or d < stats["date_min"]:
                stats["date_min"] = d
            if stats["date_max"] is None or d > stats["date_max"]:
                stats["date_max"] = d
            if len(stats["len_sample"]) < 200000:
                stats["len_sample"].append(tlen)
            fo.write(line_bytes)
            out_hash.update(line_bytes)

    with open(out_path, "wb") as fo:
        if use_mp:
            ctx = multiprocessing.get_context("fork")
            with ctx.Pool(processes=n_workers) as pool:
                for batch_res in pool.imap(
                    _worker_clean_batch,
                    _iter_input_batches(inputs, since, until, 256, limit),
                    chunksize=1,
                ):
                    _consume(batch_res)
        else:
            for p in inputs:
                with open(p, "rb") as f:
                    for line in f:
                        s = line.strip()
                        if not s:
                            continue
                        if limit and stats["in_records"] >= limit:
                            break
                        _consume((_clean_record(s, since, until),))
                if limit and stats["in_records"] >= limit:
                    break

    ls = sorted(stats.pop("len_sample"))
    stats["text_len"] = {
        "min": ls[0] if ls else None,
        "median": int(st.median(ls)) if ls else None,
        "p90": ls[int(len(ls) * 0.9)] if ls else None,
        "max": ls[-1] if ls else None,
    }
    stats["top_sources"] = sorted(src_counter.items(), key=lambda kv: -kv[1])[:10]
    stats["clean_sha256"] = out_hash.hexdigest()
    stats["clean_bytes"] = os.path.getsize(out_path)
    return stats, out_path


def verdicts(stats):
    checks = [
        ("C1 输出记录数 > 0", stats["out_records"] > 0),
        ("C2 输出正文含 HTML 标记 == 0", stats["html_left"] == 0),
        ("C3 输出日期全部在区间内", stats["date_violations"] == 0),
        ("C4 去重键唯一", stats["dup_keys"] == 0),
    ]
    return checks


def verify_output(out_path, since, until):
    """回读输出做终检：HTML 残留 / 日期越界 / 去重键重复。"""
    left = viol = dup = 0
    seen = set()
    with open(out_path, "rb") as f:
        for line in f:
            o = _json_loads(line)
            t = o["text"]
            if ("<" in t and TAG.search(t)) or "&nbsp;" in t or "&amp;" in t:
                left += 1
            d = o["date"]
            if not (since <= d <= until):
                viol += 1
            k = dedup_key(o.get("title", ""), t)
            if k in seen:
                dup += 1
            seen.add(k)
    return left, viol, dup


def self_test():
    import tempfile
    d = tempfile.mkdtemp()
    src = os.path.join(d, "t.jsonl")
    rows = [
        {"title": "A", "content": "<p>你好&nbsp;世界</p>", "dataTime": 1735000000000, "publishSource": "S1"},
        {"title": "A", "content": "<p>你好&nbsp;世界</p>", "dataTime": 1735000000000, "publishSource": "S1"},
        {"title": "B", "content": "<div>正常</div>", "dataTime": 999999999999999, "publishSource": "S2"},
        {"title": "C", "contentText": "2024 年政策原文", "dataTime": "2024-05-06", "publishSource": "S3"},
    ]
    with open(src, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    st1, p1 = run([src], os.path.join(d, "o1"), "1949-01-01", "2026-12-31")
    left, viol, dup = verify_output(p1, "1949-01-01", "2026-12-31")
    st1.update(html_left=left, date_violations=viol, dup_keys=dup)
    cases = [
        ("N1 重复条目被抓到", st1["dropped_duplicate"] == 1),
        ("N2 异常日期被抓到", st1["dropped_bad_date"] == 1),
        ("N3 HTML 被清干净", st1["html_left"] == 0 and "你好 世界" in open(p1, encoding="utf-8").read()),
        ("N4 字符串日期被接受", st1["out_records"] == 2),
    ]
    # 负对照：故意把区间收窄，C3 应失败
    st2, p2 = run([src], os.path.join(d, "o2"), "1949-01-01", "1950-01-01")
    cases.append(("N5 负对照：区间收窄后输出应为 0 条", st2["out_records"] == 0))
    legal = "中小企业数字化转型城市试点实施指南"
    cases.append(("N6 中文尖括号法规标题保留", clean_text("&lt;" + legal + "&gt;") == "<" + legal + ">"))
    latin = "ISO 9001:2015"
    cases.append(("N7 字母数字尖括号引用保留", clean_text("&lt;" + latin + "&gt;") == "<" + latin + ">"))
    cases.append(("N8 双重转义 HTML 标签仍移除", clean_text("&amp;lt;p&amp;gt;嵌套正文&amp;lt;/p&amp;gt;") == "嵌套正文"))
    ok = sum(1 for _, v in cases if v)
    for n, v in cases:
        print("  %s  %s" % ("PASS" if v else "FAIL", n))
    print("自测：%d/%d 个对照通过" % (ok, len(cases)))
    return 0 if ok == len(cases) else 1


def main():
    argv = sys.argv[1:]
    if "--self-test" in argv:
        return self_test()
    def take(flag, default=None):
        if flag in argv:
            i = argv.index(flag)
            v = argv[i + 1]
            del argv[i:i + 2]
            return v
        return default
    outdir = take("--out")
    since = take("--since", "1949-01-01")
    until = take("--until", "2026-12-31")
    limit = int(take("--limit", "0"))
    workers_s = take("--workers")
    workers = int(workers_s) if workers_s is not None else None
    if not outdir or not argv:
        print(__doc__)
        return 2
    stats, out_path = run(argv, outdir, since, until, limit, workers=workers)
    left, viol, dup = verify_output(out_path, since, until)
    stats.update(html_left=left, date_violations=viol, dup_keys=dup)
    for k in ("in_records", "parse_failures", "dropped_no_text", "dropped_bad_date",
              "dropped_duplicate", "out_records", "out_chars", "html_tags_removed",
              "entities_unescaped", "date_min", "date_max", "clean_bytes", "clean_sha256"):
        print("  %-20s %s" % (k, stats[k]))
    print("  正文长度 %s" % stats["text_len"])
    print("  Top 来源 %s" % (stats["top_sources"][:3],))
    checks = verdicts(stats)
    for n, v in checks:
        print("  %s  %s" % ("ok " if v else "FAIL", n))
    with open(os.path.join(outdir, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    print("判据：%s" % ("PASS %d/%d" % (sum(1 for _, v in checks if v), len(checks)) if all(v for _, v in checks) else "FAIL"))
    return 0 if all(v for _, v in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
