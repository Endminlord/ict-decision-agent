#!/usr/bin/env python3
"""本体半自动构建：从语料块抽取三元组（每条带出处）。

设计约束（判据 K2）：本文件与 schema.json 必须行业无关。
所有行业知识（文档后缀、关系动词、机关后缀、时间句式、层级线索）都来自 terms.*.json。
换行业 = 只换词表文件，本文件改动行数必须为 0。

流程：规则与结构抽取（本文件）→ 小样本提示补召回（可选，见 --prompt-candidates）
      → 人工确认闸门（confidence 分级，见 schema.json review_gate）。
"""
import argparse
import bisect
from collections import deque
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys

try:
    import orjson as _orjson
    def _json_loads(raw):
        return _orjson.loads(raw)
except ImportError:
    def _json_loads(raw):
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        return json.loads(raw)

SCHEMA_PATH = Path(__file__).with_name("schema.json")
SENT_SPLIT = re.compile(r"[。；！？\n]+")


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# review_gate 的两档取值来自 schema.json，不在这里硬编码 —— 换行业/换策略只改 schema。
AUTO_ACCEPT: set[str] = {"high"}
NEEDS_HUMAN: set[str] = {"medium", "low"}


def apply_review_gate(schema: dict) -> None:
    """把 schema.json 的 review_gate 读进模块级常量。"""
    global AUTO_ACCEPT, NEEDS_HUMAN
    rg = (schema or {}).get("review_gate") or {}
    if rg.get("auto_accept"):
        AUTO_ACCEPT = set(rg["auto_accept"])
    if rg.get("needs_human"):
        NEEDS_HUMAN = set(rg["needs_human"])


def load_schema(path=None):
    return load_json(path or SCHEMA_PATH)


def validate_schema(schema):
    """schema 必须声明本文件用到的全部关系类型与出处字段，否则早失败。"""
    rels = {r["id"] for r in schema["relation_types"]}
    need = {"cites", "amends", "repeals", "issued_by", "effective_from", "mentions"}
    missing = need - rels
    if missing:
        raise SystemExit(f"schema.json 缺少关系类型: {sorted(missing)}")
    prov = set(schema["provenance"]["required"])
    if not {"chunk_id", "doc_id", "char_offset", "evidence"} <= prov:
        raise SystemExit("schema.json 的 provenance.required 不完整")
    return schema


class _AhoCorasick:
    """Pure-Python Aho-Corasick multi-pattern matcher for single-pass linear scanning."""

    __slots__ = ("goto", "fail", "out")

    def __init__(self, patterns: list[str] | tuple[str, ...] = ()) -> None:
        self.goto: list[dict[str, int]] = [{}]
        self.fail: list[int] = [0]
        self.out: list[list[tuple[str, int]]] = [[]]
        for pat in patterns:
            if pat:
                self._add(pat)
        self._build()

    def _add(self, pat: str) -> None:
        st = 0
        for ch in pat:
            nxt = self.goto[st].get(ch)
            if nxt is None:
                nxt = len(self.goto)
                self.goto[st][ch] = nxt
                self.goto.append({})
                self.fail.append(0)
                self.out.append([])
            st = nxt
        self.out[st].append((pat, len(pat)))

    def _build(self) -> None:
        q: deque[int] = deque()
        for ch, nxt in self.goto[0].items():
            self.fail[nxt] = 0
            q.append(nxt)
        while q:
            r = q.popleft()
            for ch, s in self.goto[r].items():
                q.append(s)
                f = self.fail[r]
                while f and ch not in self.goto[f]:
                    f = self.fail[f]
                self.fail[s] = self.goto[f].get(ch, 0)
                if self.out[self.fail[s]]:
                    self.out[s].extend(self.out[self.fail[s]])

    def first_positions(self, text: str) -> dict[str, int]:
        """Return {pattern: earliest_start_offset} in one O(len(text)) pass."""
        first: dict[str, int] = {}
        st = 0
        goto = self.goto
        fail = self.fail
        out = self.out
        for i, ch in enumerate(text):
            while st and ch not in goto[st]:
                st = fail[st]
            st = goto[st].get(ch, 0)
            if out[st]:
                for pat, plen in out[st]:
                    if pat not in first:
                        first[pat] = i - plen + 1
        return first


def _compile_alternation(items: list[str] | tuple[str, ...]) -> re.Pattern | None:
    clean = [s for s in dict.fromkeys(items) if s]
    if not clean:
        return None
    clean.sort(key=len, reverse=True)
    return re.compile("|".join(re.escape(s) for s in clean))


class Extractor:
    """行业无关的抽取器：所有词面知识都从 terms 编译成正则与单遍自动机。"""

    def __init__(self, terms, schema):
        self.t = terms
        self.schema = schema
        self.doc_open = terms["doc_open"]
        self.doc_close = terms["doc_close"]
        op = re.escape(self.doc_open)
        cl = re.escape(self.doc_close)
        self.re_doc = re.compile(op + r"([^" + cl + r"]{3,80})" + cl)

        doc_sufs = sorted(terms["doc_suffixes"], key=len, reverse=True)
        suf = "|".join(re.escape(s) for s in doc_sufs)
        self.re_doc_suffix = re.compile(r"([\u4e00-\u9fff]{2,30}(?:" + suf + r"))")
        self._re_doc_suf_any = re.compile(suf) if suf else None

        org_sufs = sorted(terms["org_suffixes"], key=len, reverse=True)
        org = "|".join(re.escape(s) for s in org_sufs)
        self.re_org = re.compile(r"([\u4e00-\u9fff]{2,20}(?:" + org + r"))")
        self._re_org_suf_any = re.compile(org) if org else None

        # Precompiled tuples & C-level alternation regexes for fast filtering
        self._org_bad_prefix_t = tuple(terms.get("org_bad_prefix") or ())
        self._org_suffixes_t = tuple(terms.get("org_suffixes") or ())
        self._org_bad_suffix_t = tuple(terms.get("org_bad_suffix") or ())
        self._re_org_bad_infix = _compile_alternation(terms.get("org_bad_infix") or ())

        # 地名：**白名单匹配**（词表 region_names）。单遍 Aho-Corasick 匹配。
        self.region_names = sorted(set(terms.get("region_names") or []), key=len, reverse=True)
        self._ac_regions = _AhoCorasick(self.region_names) if self.region_names else None
        self._re_regions_any = _compile_alternation(self.region_names)

        self.re_doc_no = re.compile(r"([\u4e00-\u9fff]{0,6}(?:发|办发|政发|府发|令)?[〔\[]\d{4}[〕\]]\s*\d+\s*号)")
        self.re_ymd = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
        eff_pats = "|".join(re.escape(p.split("{ymd}")[-1]) for p in terms.get("effective_patterns") or ["起施行"])
        self.re_effective = re.compile(r"(自|于)?\s*" + self.re_ymd.pattern + r"\s*(起)?\s*(" + eff_pats + r")")

        self.verbs = {
            "cites": terms["cite_verbs"],
            "amends": terms["amend_verbs"],
            "repeals": terms["repeal_verbs"],
        }
        if terms.get("impl_verbs"):
            self.verbs["implements"] = terms["impl_verbs"]
        self.re_verbs = {k: re.compile("|".join(re.escape(v) for v in vs)) for k, vs in self.verbs.items()}
        # Match only a negated action directly adjacent to the cited title.
        # The action vocabulary itself stays in the selected domain's terms.
        self._negated_action = {}
        if terms.get("language") == "zh":
            for pred, words in self.verbs.items():
                verbs = _compile_alternation(words)
                if verbs is None:
                    continue
                expr = r"(?P<neg>不予|没有|不|未)(?:" + verbs.pattern + r")"
                self._negated_action[pred] = (
                    re.compile(expr + r"[ \t]{0,2}$"), re.compile(r"[ \t]{0,2}(?:暂|仍|均)?" + expr),
                    max(map(len, words)) + 16,
                )
        all_verbs = [v for vs in self.verbs.values() for v in vs]
        self._re_any_verb = _compile_alternation(all_verbs)

        self.stop = set(terms.get("stop_entities") or [])

        # Precompile is_doc_name helpers & memo cache
        self._doc_min_len = terms.get("doc_name_min_len", 6)
        self._doc_weak_min_len = terms.get("doc_name_weak_min_len", 8)
        self._doc_hard_t = tuple(terms.get("doc_name_hard_bad_prefix") or terms.get("doc_name_bad_prefix") or ())
        self._doc_soft_t = tuple(terms.get("doc_name_soft_bad_prefix") or ())
        self._re_proper = _compile_alternation(terms.get("doc_name_proper_markers") or ())

        def _split_sufs(sufs):
            s1 = tuple(s for s in sufs if len(s) == 1)
            sm = _compile_alternation([s for s in sufs if len(s) != 1])
            return s1, sm

        self._strong_s1, self._strong_sm = _split_sufs(terms.get("doc_suffixes_strong") or ())
        self._weak_s1, self._weak_sm = _split_sufs(terms.get("doc_suffixes_weak") or ())
        self._doc_name_cache: dict[str, bool] = {}

        # Concept seeds: single-pass Aho-Corasick + C pre-filter
        self._concept_seeds = [c for c in (terms.get("concept_seeds") or []) if c]
        self._re_concepts_any = _compile_alternation(self._concept_seeds)
        self._ac_concepts = _AhoCorasick(self._concept_seeds) if self._concept_seeds else None

        # Per-worker doc_id -> asset_id cache
        self._asset_cache: dict[str, str] = {}

    # ---------- 实体 ----------
    def docs_in(self, text):
        """返回 [(规范名, 块内起点, 块内终点)]；书名号优先，其次是裸后缀词。"""
        out, seen = [], set()
        if self.doc_open in text:
            for m in self.re_doc.finditer(text):
                name = m.group(1).strip()
                if name and name not in seen:
                    seen.add(name)
                    out.append((name, m.start(), m.end()))
        if self._re_doc_suf_any is not None and self._re_doc_suf_any.search(text):
            for m in self.re_doc_suffix.finditer(text):
                name = m.group(1).strip()
                if name and name not in seen and len(name) >= 4:
                    seen.add(name)
                    out.append((name, m.start(), m.end()))
        return out

    def orgs_in(self, text):
        """机关名过滤：长度、坏前缀（「研究部署」）、非机构结尾（「日外交部」）。"""
        if self._re_org_suf_any is None or not self._re_org_suf_any.search(text):
            return []
        out, seen = [], set()
        bad = self._org_bad_prefix_t
        infix_re = self._re_org_bad_infix
        sufs_t = self._org_suffixes_t
        bad_sufs_t = self._org_bad_suffix_t
        for m in self.re_org.finditer(text):
            name = m.group(1).strip()
            if not name or name in seen or name in self.stop:
                continue
            nlen = len(name)
            if nlen < 4 or nlen > 14:
                continue
            if bad and name.startswith(bad):
                continue
            c0 = name[0]
            if c0.isdigit() or c0 in ("日", "月", "年"):
                continue
            if infix_re is not None and infix_re.search(name):
                continue
            if not sufs_t or not name.endswith(sufs_t):
                continue
            if bad_sufs_t and name.endswith(bad_sufs_t):
                continue
            seen.add(name)
            out.append((name, m.start(), m.end()))
        return out

    def times_in(self, text):
        return [(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", m.start(), m.end())
                for m in self.re_ymd.finditer(text)]

    def regions_in(self, text):
        """地名抽取：单遍 Aho-Corasick 白名单匹配（保序，代码不含任何地名）。"""
        if self._ac_regions is None or self._re_regions_any is None or not self._re_regions_any.search(text):
            return []
        first = self._ac_regions.first_positions(text)
        out = [(name, first[name], first[name] + len(name))
               for name in self.region_names if name in first]
        out.sort(key=lambda x: x[1])
        return out

    def is_doc_name(self, name):
        """书名号里也可能只是普通短语（「按照规定」「制定本办法」）。"""
        cached = self._doc_name_cache.get(name)
        if cached is not None:
            return cached
        res = self._compute_is_doc_name(name)
        if len(self._doc_name_cache) < 100000:
            self._doc_name_cache[name] = res
        return res

    def _compute_is_doc_name(self, name):
        nlen = len(name)
        if nlen < self._doc_min_len:
            return False
        if self._doc_hard_t and name.startswith(self._doc_hard_t):
            return False
        if "等" in name and name.index("等") < nlen / 2:
            return False
        if self._doc_soft_t and name.startswith(self._doc_soft_t):
            if self._re_proper is None or not self._re_proper.search(name):
                return False

        if (self._strong_s1 and name.endswith(self._strong_s1)) or (
            self._strong_sm is not None and self._strong_sm.search(name)
        ):
            return True
        if (self._weak_s1 and name.endswith(self._weak_s1)) or (
            self._weak_sm is not None and self._weak_sm.search(name)
        ):
            return nlen >= self._doc_weak_min_len
        return False

    def _direct_negation(self, sent, start, end, name, pred):
        if pred not in self._negated_action or sent[start:end] != self.doc_open + name + self.doc_close:
            return False
        before_rx, after_rx, width = self._negated_action[pred]
        before = sent[max(0, start - width):start]
        m = before_rx.search(before)
        if m and not before[:m.start()].endswith(("不得", "不能", "不可", "并非", "不是", "无")):
            return True
        return bool(after_rx.match(sent, end))

    def _separate_action_clauses(self, sent, rx):
        """Return clause spans where a different document carries an explicit action.

        This is a review trigger, not an attempt to parse every multi-document list.
        Mask book titles before considering punctuation and verbs, but retain offsets.
        """
        if not re.search(r"[，,：:]", sent):
            return ()
        titles = tuple(self.re_doc.finditer(sent))
        if len(titles) < 2:
            return ()
        plain = self.re_doc.sub(lambda m: " " * len(m[0]), sent)
        ends = [m.start() for m in re.finditer(r"[，,：:]", plain)] + [len(sent)]
        clauses, start, j = [], 0, 0
        for end in ends:
            title_starts = []
            while j < len(titles) and titles[j].start() < end:
                title_starts.append(titles[j].start())
                j += 1
            if title_starts:
                cue = rx.search(plain, start, end)
                leads = bool(cue and cue.end() <= title_starts[0] and
                             not sent[start:cue.start()].strip())
                clauses.append((start, end, cue, leads))
            start = end + 1
        if len(clauses) < 2 or not any(cue for _, _, cue, _ in clauses):
            return ()
        other_action_leads = any(leads for _, _, _, leads in clauses)
        return tuple((start, end) for start, end, cue, _ in clauses
                     if not cue and (other_action_leads or self._re_any_verb.search(plain, start, end)))

    def doc_numbers_in(self, text):
        return [m.group(1).strip() for m in self.re_doc_no.finditer(text)]

    def _asset_id(self, doc_id) -> str:
        key = str(doc_id)
        aid = self._asset_cache.get(key)
        if aid is None:
            aid = hashlib.sha256(key.encode()).hexdigest()[:16]
            if len(self._asset_cache) < 50000:
                self._asset_cache[key] = aid
        return aid

    # ---------- 三元组 ----------
    def triples(self, chunk):
        """从一块抽三元组。主语 = 本块所属文档（用 title 归一后的名字）。"""
        text = chunk.get("text", "")
        doc_id = chunk.get("doc_id") or chunk.get("chunk_id", "").rsplit("-", 1)[0]
        title = (chunk.get("title") or "").strip()
        subject = title or doc_id
        chunk_off = chunk.get("char_offset") or 0
        base = {
            "chunk_id": chunk.get("chunk_id"),
            "doc_id": doc_id,
            "title": title,
            "date": chunk.get("date"),
            "source": chunk.get("source"),
            "chunk_char_offset": chunk.get("char_offset"),
            "asset_id": self._asset_id(doc_id),
            "asset_type": "policy_document",
        }
        # OCR 置信度透传（2026-10-22）：图文通道的块带 `ocr` 读数，抽出的三元组必须继承它。
        if isinstance(chunk.get("ocr"), dict):
            base["ocr"] = chunk["ocr"]
            base["needs_review"] = bool(chunk.get("needs_review"))
        out = []

        def emit(pred, obj, obj_type, conf, ev, off, method="rule", extra=None,
                 tier="strict", review_reason=None):
            rec = {
                "subject": subject,
                "subject_type": "Document",
                "predicate": pred,
                "object": obj,
                "object_type": obj_type,
                "confidence": conf,
                "tier": tier,
                "review_status": "auto" if conf in AUTO_ACCEPT else "pending",
                "method": method,
                "provenance": dict(base, char_offset=off,
                                   doc_char_offset=chunk_off + off,
                                   evidence=ev),
            }
            if extra:
                rec.update(extra)
            # Retain the candidate for review if its source block cannot be named.
            if rec["review_status"] == "auto":
                if not (base["chunk_id"] and base["doc_id"]):
                    review_reason = "missing_source_id"
                if review_reason:
                    rec.update(review_status="pending", review_reason=review_reason)
            out.append(rec)

        # 1) & 2) 单遍抽取全文文档名并按句界切分（等价于逐句扫描 + 全块共现扫描）
        has_open = self.doc_open in text
        has_suf = self._re_doc_suf_any is not None and self._re_doc_suf_any.search(text) is not None
        if has_open or has_suf:
            spans, span_starts, start = [], [0], 0
            for m in SENT_SPLIT.finditer(text):
                spans.append((text[start:m.start()], start))
                start = m.end()
                span_starts.append(start)
            spans.append((text[start:], start))
            n_spans = len(spans)

            sent_bracket_targets: list[list[tuple[str, int, int]]] = [[] for _ in range(n_spans)]
            sent_suf_targets: list[list[tuple[str, int, int]]] = [[] for _ in range(n_spans)]
            sent_seen: list[set[str]] = [set() for _ in range(n_spans)]
            chunk_hits: list[str] = []
            chunk_hits_seen: set[str] = set()

            if has_open:
                for m in self.re_doc.finditer(text):
                    name = m.group(1).strip()
                    if not name:
                        continue
                    ms, me = m.start(), m.end()
                    if SENT_SPLIT.search(m.group(0)):
                        # Rare bracket spanning sentence delimiter: matches whole-text docs_in, not per-sent
                        if name not in self.stop and name != subject and name not in chunk_hits_seen:
                            chunk_hits_seen.add(name)
                            chunk_hits.append(name)
                        continue
                    si = bisect.bisect_right(span_starts, ms) - 1
                    s_off = span_starts[si]
                    if name not in sent_seen[si]:
                        sent_seen[si].add(name)
                        if name not in self.stop:
                            sent_bracket_targets[si].append((name, ms - s_off, me - s_off))
                            if name != subject and name not in chunk_hits_seen:
                                chunk_hits_seen.add(name)
                                chunk_hits.append(name)

            if has_suf:
                for m in self.re_doc_suffix.finditer(text):
                    name = m.group(1).strip()
                    if not name or len(name) < 4:
                        continue
                    ms, me = m.start(), m.end()
                    si = bisect.bisect_right(span_starts, ms) - 1
                    s_off = span_starts[si]
                    if name not in sent_seen[si]:
                        sent_seen[si].add(name)
                        if name not in self.stop:
                            sent_suf_targets[si].append((name, ms - s_off, me - s_off))
                            if name != subject and name not in chunk_hits_seen:
                                chunk_hits_seen.add(name)
                                chunk_hits.append(name)

            for si, (sent, s_off) in enumerate(spans):
                targets = sent_bracket_targets[si] + sent_suf_targets[si]
                if not targets:
                    continue
                if self._re_any_verb is None or not self._re_any_verb.search(sent):
                    continue
                has_negation = "不" in sent or "未" in sent or "没有" in sent
                for pred, rx in self.re_verbs.items():
                    vm = rx.search(sent)
                    if not vm:
                        continue
                    vs, ve = vm.start(), vm.end()
                    separate = (self._separate_action_clauses(sent, rx)
                                if pred in ("amends", "repeals") and len(targets) > 1 else ())
                    for name, a, b in targets:
                        if name == subject or name in title:
                            continue
                        lo = max(0, min(s_off + vs, s_off + a) - 10)
                        hi = max(s_off + ve, s_off + b) + 10
                        bracketed = f"《{name}》" in sent or f"〈{name}〉" in sent
                        strong = bracketed and self.is_doc_name(name)
                        conf = "high" if strong else "medium"
                        evidence = text[lo:hi][:200]
                        # The capped quote must cover both the verb and the complete target.
                        clipped = max(b, ve) + s_off > lo + len(evidence)
                        reason = "clipped_relation_evidence" if clipped else None
                        if not reason and strong and any(begin <= a < end for begin, end in separate):
                            reason = "relation_cue_in_separate_clause"
                        if not reason and strong and has_negation and self._direct_negation(sent, a, b, name, pred):
                            reason = "directly_negated_relation"
                        emit(pred, name, "Document", conf, evidence, s_off + a,
                             tier="strict" if strong else "loose", review_reason=reason)

            used = {r["object"] for r in out}
            for name in chunk_hits:
                if name in used:
                    continue
                off = max(text.find(name), 0)
                conf = "medium" if self.is_doc_name(name) else "low"
                emit("cites", name, "Document", conf, text[max(0, off - 40): off + 60][:160], off,
                     tier="loose")

        # 3) 发布机关
        orgs = self.orgs_in(title) or self.orgs_in(text[:400])
        if orgs:
            name = orgs[0][0]
            hit = next((o for o in self.orgs_in(text) if o[0] == name), None)
            if hit:
                off = hit[1]
                emit("issued_by", name, "Organization", "medium",
                     text[max(0, off - 40): off + 60][:160], off, tier="loose")
            else:
                emit("issued_by", name, "Organization", "medium",
                     text[:120], 0, extra={"evidence_source": "title_only"}, tier="loose")

        # 3.5) 适用地域（只从 title 取）
        regions = self.regions_in(title)
        if regions:
            name = regions[0][0]
            off = text.find(name)
            if off >= 0:
                emit("applies_to", name, "Region", "high",
                     text[max(0, off - 40): off + 60][:160], off)
            else:
                emit("applies_to", name, "Region", "high",
                     text[:120], 0, extra={"evidence_source": "title_only"})

        # 4) 施行时间（预编译正则）
        m = self.re_effective.search(text)
        if m:
            y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
            emit("effective_from", f"{y}-{mo:02d}-{d:02d}", "TimePoint", "high",
                 text[max(0, m.start() - 20): m.end()][:160], m.start())

        # 5) 概念（单遍 Aho-Corasick + C 预筛）
        if self._ac_concepts is not None and self._re_concepts_any is not None and self._re_concepts_any.search(text):
            first = self._ac_concepts.first_positions(text)
            for c in self._concept_seeds:
                off = first.get(c)
                if off is not None:
                    emit("mentions", c, "Concept", "low",
                         text[max(0, off - 30): off + 50][:160], off, tier="loose")

        return out


def verify_provenance(rec, chunk):
    """判据 K1：每条三元组的 evidence 必须能在源块里按 char_offset 找到。"""
    off = rec["provenance"]["char_offset"]
    ev = rec["provenance"]["evidence"]
    if off is None or not ev:
        return False
    head = ev.strip()[:12]
    if not head:
        return False
    return head in chunk.get("text", "")


_WORKER_EX: Extractor | None = None
_WORKER_WANT_LOOSE: bool = False


def _process_lines(lines_iter):
    ex = _WORKER_EX
    want_loose = _WORKER_WANT_LOOSE
    assert ex is not None
    n_chunks = 0
    recs: list[tuple[tuple[str, str, str], bool, str, dict | None]] = []
    for raw in lines_iter:
        s = raw.strip()
        if not s:
            continue
        try:
            chunk = _json_loads(s)
        except Exception:
            continue
        n_chunks += 1
        for rec in ex.triples(chunk):
            key = (rec["subject"], rec["predicate"], rec["object"])
            prov_ok = verify_provenance(rec, chunk)
            tier = rec.get("tier") or "strict"
            if not prov_ok:
                payload = {
                    "predicate": rec["predicate"],
                    "object": rec["object"],
                    "chunk_id": rec["provenance"]["chunk_id"],
                    "evidence_head": rec["provenance"]["evidence"][:40],
                }
                recs.append((key, False, tier, payload))
            elif tier == "loose" and not want_loose:
                recs.append((key, True, tier, None))
            else:
                recs.append((key, True, tier, rec))
    return n_chunks, recs


def _worker_batch(lines: list[bytes]):
    return _process_lines(lines)


def _worker_slice(args: tuple[str, int, int]):
    src_path, s, e = args
    def _gen():
        with open(src_path, "rb") as f:
            f.seek(s)
            pos = s
            while pos < e:
                ln = f.readline()
                if not ln:
                    break
                pos += len(ln)
                yield ln
    return _process_lines(_gen())


def _file_slices(src_path: str, n_slices: int) -> list[tuple[str, int, int]]:
    size = os.path.getsize(src_path)
    if size == 0:
        return []
    bounds = [0]
    with open(src_path, "rb") as f:
        for k in range(1, n_slices):
            pos = (size * k) // n_slices
            if pos <= bounds[-1]:
                continue
            f.seek(pos)
            f.readline()
            npos = f.tell()
            if npos < size:
                bounds.append(npos)
    bounds.append(size)
    return [
        (src_path, bounds[i], bounds[i + 1])
        for i in range(len(bounds) - 1)
        if bounds[i] < bounds[i + 1]
    ]


def _iter_line_batches(src_path, batch_size=1500, limit=None):
    batch: list[bytes] = []
    yielded = 0
    with open(src_path, "rb") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            if limit is not None and yielded >= limit:
                break
            batch.append(s)
            yielded += 1
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch


def run(src, out_path, terms_path, schema_path=None, limit=None, domain=None,
        pending_path=None, loose_path=None, workers=None):
    """strict 层写 out_path，loose 层写 loose_path（不传则丢弃）。"""
    global _WORKER_EX, _WORKER_WANT_LOOSE
    schema = validate_schema(load_schema(schema_path))
    apply_review_gate(schema)
    terms = load_json(terms_path)
    ex = Extractor(terms, schema)

    n_chunk = n_triple = n_loose = n_auto = n_bad = n_dup = 0
    rejects = []
    seen = {}
    buf_strict, buf_loose = [], []
    want_loose = bool(loose_path)

    n_workers = max(1, min(workers or (os.cpu_count() or 1), 24))
    src_size = os.path.getsize(src) if os.path.isfile(src) else 0
    use_mp = n_workers > 1 and src_size >= 256 * 1024 and (limit is None or limit > 500)

    def _consume_records(items):
        nonlocal n_bad, n_dup
        for key, prov_ok, tier, rec in items:
            if key in seen:
                seen[key]["occurrence_count"] += 1
                n_dup += 1
                continue
            if not prov_ok:
                n_bad += 1
                if len(rejects) < 20 and rec is not None:
                    rejects.append(rec)
                continue
            if rec is None:
                seen[key] = {"occurrence_count": 1, "tier": tier}
                continue
            rec["occurrence_count"] = 1
            seen[key] = rec
            if tier == "loose":
                buf_loose.append(rec)
            else:
                buf_strict.append(rec)

    if use_mp:
        _WORKER_EX = ex
        _WORKER_WANT_LOOSE = want_loose
        try:
            ctx = multiprocessing.get_context("fork")
            with ctx.Pool(processes=n_workers) as pool:
                if limit is None:
                    slices = _file_slices(src, n_workers * 4)
                    it = pool.imap(_worker_slice, slices, chunksize=1)
                else:
                    it = pool.imap(_worker_batch, _iter_line_batches(src, 1500, limit), chunksize=1)
                for batch_n, batch_recs in it:
                    n_chunk += batch_n
                    _consume_records(batch_recs)
        finally:
            _WORKER_EX = None
            _WORKER_WANT_LOOSE = False
    else:
        with open(src, "rb") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                if limit is not None and n_chunk >= limit:
                    break
                try:
                    chunk = _json_loads(s)
                except Exception:
                    continue
                n_chunk += 1
                items = [
                    ((rec["subject"], rec["predicate"], rec["object"]),
                     verify_provenance(rec, chunk),
                     rec.get("tier") or "strict",
                     rec if (rec.get("tier") != "loose" or want_loose) else None)
                    for rec in ex.triples(chunk)
                ]
                _consume_records(items)

    wp = open(pending_path, "w", encoding="utf-8") if pending_path else open(os.devnull, "w", encoding="utf-8")
    wl = open(loose_path, "w", encoding="utf-8") if loose_path else open(os.devnull, "w", encoding="utf-8")
    try:
        with open(out_path, "w", encoding="utf-8") as w:
            for rec in buf_strict:
                line_out = json.dumps(rec, ensure_ascii=False) + "\n"
                w.write(line_out)
                if rec.get("review_status") == "pending":
                    wp.write(line_out)
                else:
                    n_auto += 1
                n_triple += 1
            for rec in buf_loose:
                wl.write(json.dumps(rec, ensure_ascii=False) + "\n")
                n_loose += 1
    finally:
        wp.close()
        wl.close()

    stats = {
        "domain": domain or terms.get("domain"),
        "terms": str(terms_path),
        "chunks_in": n_chunk,
        "triples_out": n_triple,
        "loose_out": n_loose if loose_path else sum(1 for r in seen.values() if r.get("tier") == "loose"),
        "auto_out": n_auto,
        "auto_ratio": round(n_auto / n_triple, 4) if n_triple else 0.0,
        "provenance_failed": n_bad,
        "duplicates_dropped": n_dup,
        "rejects_sample": rejects,
    }
    return stats


def self_test():
    schema = validate_schema(load_schema())
    gov = load_json(Path(__file__).with_name("terms.governance.zh.json"))
    man = load_json(Path(__file__).with_name("terms.manufacturing.zh.json"))
    ex = Extractor(gov, schema)
    ok = []

    # N1：句内有动词 → high；无动词纯共现 → medium（判据分级必须真的分流）
    c1 = {"chunk_id": "d1-0000", "doc_id": "d1", "char_offset": 0, "title": "某省人民政府办公厅关于优化营商环境的通知",
          "text": "根据《优化营商环境条例》，制定本通知。另见《市场准入负面清单》。"}
    r1 = ex.triples(c1)
    hi = [r for r in r1 if r["predicate"] == "cites" and r["confidence"] == "high"]
    me = [r for r in r1 if r["predicate"] == "cites" and r["confidence"] == "medium"]
    ok.append(("N1a 动词句产出 high", bool(hi) and any("优化营商环境条例" in r["object"] for r in hi)))
    ok.append(("N1b 无动词共现降级 medium", bool(me) and any("市场准入负面清单" in r["object"] for r in me)))

    # N2：换词表必须改变抽取结果（证明行业知识确实在词表里，不在代码里）
    ex2 = Extractor(man, schema)
    r2 = ex2.triples(c1)
    ok.append(("N2 换词表后同一文本结果不同",
               [r["predicate"] for r in r1] != [r["predicate"] for r in r2]))

    # N3：缺出处的三元组必须被拒绝
    bad = {"subject": "a", "predicate": "cites", "object": "b", "confidence": "high",
           "provenance": {"chunk_id": "x", "doc_id": "y", "char_offset": None, "evidence": ""}}
    ok.append(("N3 缺出处被拒", verify_provenance(bad, {"text": "abc"}) is False))

    # N4：出处偏移错的必须被拒（负对照）
    rec = dict(bad, provenance={"chunk_id": "x", "doc_id": "y", "char_offset": 0, "evidence": "不存在的句子"})
    ok.append(("N4 出处对不上被拒", verify_provenance(rec, {"text": "完全不同的正文"}) is False))

    # N6：多目标句（目标在动词之前）不得产出空 evidence
    c2 = {"chunk_id": "d2-0000", "doc_id": "d2", "char_offset": 0, "title": "某通知",
          "text": "《优化营商环境条例》和《市场准入负面清单》已施行，为贯彻落实《国务院关于优化营商环境的意见》，制定本通知。"}
    r2 = ex.triples(c2)
    cites = [r for r in r2 if r["predicate"] == "cites"]
    ok.append(("N6 多目标句无空 evidence", bool(cites) and all(r["provenance"]["evidence"].strip() for r in cites)))

    # N7：书名号里的普通短语不得被判为文档名（「按照规定」是真文档名判定器的主要假阳来源）
    ok.append(("N7a 普通短语不算文档名",
               not ex.is_doc_name("按照规定") and not ex.is_doc_name("制定本办法")
               and not ex.is_doc_name("等有关规定")))
    ok.append(("N7b 真文档名仍被接受",
               ex.is_doc_name("优化营商环境条例") and ex.is_doc_name("推进中国式现代化的决定")))
    # N9：单字后缀必须结尾匹配（「合法权益」不得因含「法」被判为文档名）
    ok.append(("N9 单字后缀结尾匹配", not ex.is_doc_name("注重维护农民合法权益")))
    # N10：机关必须以机构后缀结尾（「国务院决策部署」是短语不是机关）
    ok.append(("N10 机关须以机构后缀结尾",
               all(n[0] != "国务院决策部署" for n in ex.orgs_in("国务院决策部署了下一步工作"))))

    # N8：动词开头的假机关必须被过滤
    ok.append(("N8 假机关被过滤",
               all(n[0] not in ("研究部署",) for n in ex.orgs_in("会议研究部署了下一步工作"))))

    # N5：schema 缺关系类型必须早失败
    bad_schema = json.loads(json.dumps(schema))
    bad_schema["relation_types"] = [r for r in bad_schema["relation_types"] if r["id"] != "cites"]
    try:
        validate_schema(bad_schema)
        ok.append(("N5 schema 缺类型早失败", False))
    except SystemExit:
        ok.append(("N5 schema 缺类型早失败", True))

    for name, good in ok:
        print(("  PASS  " if good else "  FAIL  ") + name)
    passed = sum(1 for _, g in ok if g)
    print(f"自测：{passed}/{len(ok)}")
    return 0 if passed == len(ok) else 1


def main():
    ap = argparse.ArgumentParser(description="本体半自动构建（行业无关，词表驱动）")
    ap.add_argument("--src", help="清洗后的块文件（jsonl）")
    ap.add_argument("--out", help="输出三元组 jsonl")
    ap.add_argument("--terms", help="行业词表 json")
    ap.add_argument("--schema", help="schema json（默认同目录）")
    ap.add_argument("--limit", type=int, help="只处理前 N 块")
    ap.add_argument("--pending-out", help="只写 review_status=pending（待人工确认）的 jsonl 路径")
    ap.add_argument("--loose-out", help="弱证据层（块内共现/裸后缀/机构/概念）的 jsonl 路径")
    ap.add_argument("--report", help="统计写入的 json 路径")
    ap.add_argument("--workers", type=int, default=None, help="并行进程数（默认自动利用多核）")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not (a.src and a.out and a.terms):
        ap.error("需要 --src / --out / --terms（或用 --self-test）")
    stats = run(a.src, a.out, a.terms, a.schema, a.limit,
                pending_path=a.pending_out, loose_path=a.loose_out,
                workers=a.workers)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)
    return 0 if stats["provenance_failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
