"""Offline, case-specific replay of two 2022 notices. No model or external services."""
import argparse
from datetime import date
from importlib.util import module_from_spec, spec_from_file_location
import hashlib
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parents[1]
spec = spec_from_file_location("source_view", CORPUS / "source_view.py")
sv = module_from_spec(spec)
spec.loader.exec_module(sv)

CID = "e60f3d73d68d2781-0001"
NATIONAL = "工信厅联通装函〔2022〕248号"
NATIONAL_URL = "https://www.gov.cn/zhengce/zhengceku/2022-09/27/content_5712996.htm"
LOCAL_URL = "https://www.shanghai.gov.cn/gwk/search/content/841e3d83acf147f585d600b2be57487a"
LOCAL = "沪经信制〔2022〕672号"
APPLICATION = r"申报主体须于(\d{4})年(\d{1,2})月(\d{1,2})日前完成线上申报"
RECOMMENDATION = r"推荐单位应于(\d{4})年(\d{1,2})月(\d{1,2})日前按推荐项目优先顺序填写推荐汇总表"


def match_date(text, pattern):
    hits = list(re.finditer(pattern, text))
    if len(hits) != 1:
        raise ValueError("日期条款缺失或不唯一")
    m = hits[0]
    return date(*map(int, m.groups())), m.group()


def national_evidence():
    matches = [c for c in sv.rows(CORPUS / "chunks.jsonl") if c["chunk_id"] == CID]
    if len(matches) != 1:
        raise ValueError("国家文本块缺失或不唯一")
    chunk = matches[0]
    index = sv.make_index(sv.rows(CORPUS / "docs.jsonl"))
    binding = sv.resolve(chunk, index)
    if binding["source_url"] != NATIONAL_URL or binding["status"] not in {
            "exact_chunk", "document_only_no_unique_raw_span"}:
        raise ValueError("国家文本块与来源文件未对齐")
    raw = index[chunk["doc_id"]][0][0]["text"]
    deadline, quote = match_date(chunk["text"], APPLICATION)
    offset = sv.unique_offset(raw, quote)
    if offset is None or NATIONAL not in raw.splitlines()[:5]:
        raise ValueError("国家原文缺少唯一引句或文号")
    return {"doc_no": NATIONAL, "source_url": binding["source_url"], "chunk_id": CID,
            "whole_chunk_status": binding["status"], "archive_quote_span": [offset, offset + len(quote)],
            "deadline": deadline.isoformat(), "quote": quote}


def replay(national, local, when):
    result = {"as_of": when.isoformat(), "national": national}
    def hold(reason):
        return dict(result, status="insufficient_evidence", reason=reason)
    if not local:
        return hold("缺上海文件，不能用全国日期回答上海企业问题")
    if local.get("source_url") != LOCAL_URL or local.get("doc_no") != LOCAL:
        return hold("上海文件出处不匹配")
    e = local.get("excerpts", {})
    if national["doc_no"] not in e.get("引言", "") or "上海市行政区域内注册" not in e.get("一（一）", ""):
        return hold("缺少同一行动的文号引用或上海适用范围")
    try:
        local_date, local_quote = match_date(e.get("二（一）", ""), APPLICATION)
        rec_date, rec_quote = match_date(e.get("二（二）", ""), RECOMMENDATION)
    except ValueError as exc:
        return hold(str(exc))
    # Verify the fixture against the reviewed official excerpts, including source and clause labels.
    canonical = json.dumps(local, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != "0ea341d31ba1765bb64d538e97892666128b0f3bef2cb514c331ffb210aba998":
        return hold("摘录与核对过的上海原文不同")
    result["shanghai"] = {"doc_no": local["doc_no"], "source_url": local["source_url"],
                          "refers_to": national["doc_no"], "applicant_clause": "二（一）",
                          "applicant_quote": local_quote, "applicant_date": local_date.isoformat(),
                          "recommender_clause": "二（二）", "recommender_quote": rec_quote,
                          "recommender_date": rec_date.isoformat()}
    # Neither source specifies an hour; describe the calendar comparison only.
    return dict(result, status=("after_local_date" if when > local_date else
                                "on_local_date" if when == local_date else "before_local_date"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date(2022, 10, 25))
    parser.add_argument("--national-only", action="store_true")
    args = parser.parse_args()
    local = None if args.national_only else json.loads((HERE / "shanghai.json").read_text(encoding="utf-8"))
    try:
        result = replay(national_evidence(), local, args.date)
    except ValueError as exc:
        result = {"status": "insufficient_evidence", "reason": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result["status"] == "insufficient_evidence" else 0


if __name__ == "__main__":
    raise SystemExit(main())
