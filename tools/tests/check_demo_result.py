"""Check the outcome of one cross-doc CLI case, without calling services."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


# cross-doc-demo.py prints these *terminal* messages before returning success in
# non-strict mode. A refusal keyword in a question, passage, or traceback is not a verdict.
REFUSALS = frozenset({
    "⚠ 证据不足：库内语料未覆盖该主题，不做推断（C4/C5 拦截）。",
    "⚠ 证据不足：库内语料尚未覆盖该主题，不做推断（C4）。",
})


def check(expected: str, query: str, exit_code: int, log: Path, payload: Path) -> tuple[bool, str]:
    if expected not in ("answer", "refuse"):
        return False, "未配置预期结果"
    if exit_code != 0:
        return False, f"演示命令失败（退出码 {exit_code}）"
    try:
        lines = [line.strip() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeError):
        return False, "缺少有效运行记录"
    if not lines:
        return False, "演示没有输出"
    if lines[-1] in REFUSALS:
        if payload.exists():
            return False, "拒答与答复记录互相冲突"
        return (True, "按预期拒答") if expected == "refuse" else (False, "应给出出处，却返回拒答")
    if not payload.is_file():
        return False, "缺少明确的拒答终态或答复文件"
    if lines[-1] != f"已写入 {payload}":
        return False, "演示未确认写出本次答复"
    try:
        obj = json.loads(payload.read_text(encoding="utf-8"))
    except (ValueError, OSError, UnicodeError):
        return False, "答复文件读取失败"
    if not isinstance(obj, dict) or obj.get("query") != query:
        return False, "答复没有对应本题"
    hops = obj.get("hops")
    if not isinstance(hops, list) or not hops:
        return False, "答复没有检索记录"
    count = 0
    for hop in hops:
        if not isinstance(hop, dict) or not isinstance(hop.get("hits"), list):
            return False, "检索记录格式不符"
        for hit in hop["hits"]:
            if not isinstance(hit, dict) or not all(isinstance(hit.get(k), str) and hit[k].strip() for k in ("chunk_id", "title")):
                return False, "候选段落缺少出处标识或标题"
            count += 1
    if not count:
        return False, "没有带出处的候选段落"
    if expected == "refuse":
        return False, "应拒答，却返回了候选段落"
    return True, f"按预期返回 {count} 个带出处的候选段落"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("expected", choices=["answer", "refuse"])
    p.add_argument("query")
    p.add_argument("exit_code", type=int)
    p.add_argument("log", type=Path)
    p.add_argument("payload", type=Path)
    args = p.parse_args()
    ok, message = check(**vars(args))
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
