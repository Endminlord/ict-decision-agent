#!/usr/bin/env python3
"""MCP 协议自测：启动 stdio 服务，走一遍 initialize → tools/list → tools/call。

用法：python3 tests/test_mcp_protocol.py
（前置：`uv pip install --python .venv/bin/python -e .`，只为装出
 .venv/bin/ict-track2-mcp 这个 console script。本包 `dependencies = []`，
 **不需要 mcp SDK** —— 测试全程手写 JSON-RPC，从不 import mcp。）

手写 JSON-RPC 而不是用 SDK 客户端，是为了把「外部程序怎么跟本服务说话」这件事
测得更接近 AgentArts 沙箱的真实情形。
"""

from __future__ import annotations

import ast
import gzip
import json
import os
import tempfile
import select
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_BIN = os.path.join(ROOT, ".venv", "bin", "ict-track2-mcp")


def server_cmd(*extra: str) -> list[str]:
    """启动 stdio 服务的命令。

    优先用 console script（`uv pip install -e .` 装出来的）；包内没有 `.venv`
    时回退到 `python -m ict_track2_mcp.server` —— 评委拿到的是 wheel 包，不会
    先建 venv，但 `PYTHONPATH=src` 下模块一定在。
    """
    if os.path.isfile(_BIN):
        return [_BIN, *extra]
    return [sys.executable, "-m", "ict_track2_mcp.server", *extra]


BIN = _BIN  # 兼容旧引用（仅用于报错文案）

def _module_importable() -> bool:
    """`python -m ict_track2_mcp.server` 能不能起来（不真的启动服务）。"""
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import ict_track2_mcp.server"],
            cwd=ROOT, capture_output=True, timeout=30,
        )
        return r.returncode == 0
    except Exception:
        return False

PROTOCOL = "2024-11-05"


def _sample_chunk_id() -> str:
    path = os.environ.get("ICT_TRACK2_DATA") or os.path.join(
        ROOT, "src", "ict_track2_mcp", "data", "chunks.jsonl.gz")
    if path.endswith((".db", ".sqlite", ".sqlite3")):
        import sqlite3
        con = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)
        try:
            return con.execute("SELECT cid FROM chunks ORDER BY id LIMIT 1").fetchone()[0]
        finally:
            con.close()
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        row = json.loads(next(f))
    return row["chunk_id"]


SAMPLE_CHUNK_ID = _sample_chunk_id()


class McpClient:
    """最小 stdio JSON-RPC 客户端（换行分隔）。"""

    def __init__(self, cmd: list[str], timeout: float = 30.0):
        self.p = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        self.timeout = timeout
        self._id = 0

    def _read_msg(self) -> dict:
        deadline = time.time() + self.timeout
        buf = ""
        while time.time() < deadline:
            r, _, _ = select.select([self.p.stdout], [], [], 1.0)
            if not r:
                continue
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError(f"服务端关闭了 stdout；stderr={self.stderr()[:400]}")
            line = line.strip()
            if not line:
                continue
            buf += line
            try:
                return json.loads(buf)
            except json.JSONDecodeError:
                continue  # 可能是分片，继续拼
        raise TimeoutError(f"等待响应超时；stderr={self.stderr()[:400]}")

    def call(self, method: str, params: dict | None = None, notify: bool = False) -> dict:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._id += 1
            msg["id"] = self._id
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if notify:
            return {}
        while True:
            resp = self._read_msg()
            if resp.get("id") == msg["id"]:
                return resp

    def call_raw(self, msg: dict) -> dict:
        """原样发一条 JSON-RPC（用来构造畸形 params 这类正常客户端发不出的请求）。"""
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        while True:
            resp = self._read_msg()
            if resp.get("id") == msg.get("id"):
                return resp

    def send_raw_line(self, line: str) -> dict:
        """发一行**任意文本**（含畸形 JSON），读回下一条响应。"""
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return self._read_msg()

    def alive(self) -> bool:
        return self.p.poll() is None

    def stderr(self) -> str:
        """取服务端 stderr 的**当前**内容。

        不能用 `self.p.stderr.read()`：进程还活着时它会一直等到 EOF，把测试挂死
        （断言失败时 detail 串会无条件求值，哪怕进程健在也会踩到）。
        """
        try:
            if self.p.stderr is None:
                return ""
            out = ""
            while True:
                r, _, _ = select.select([self.p.stderr], [], [], 0)
                if not r:
                    return out
                chunk = os.read(self.p.stderr.fileno(), 4096)
                if not chunk:
                    return out
                out += chunk.decode("utf-8", "replace")
        except Exception:
            return ""

    def close(self) -> None:
        try:
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


def main() -> int:
    ok = total = 0

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok, total
        total += 1
        if cond:
            ok += 1
            print(f"  ✓ {name}")
        else:
            print(f"  ✗ {name} {detail}")

    if not os.path.isfile(BIN) and not _module_importable():
        print(f"找不到 {BIN}，且 `python -m ict_track2_mcp.server` 也起不来；"
              f"先跑：uv pip install --python .venv/bin/python -e .")
        return 1

    c = McpClient(server_cmd())
    try:
        # M1 initialize
        r = c.call("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "selftest", "version": "0.1"},
        })
        info = r.get("result", {}).get("serverInfo", {})
        check("M1 initialize 返回 serverInfo", info.get("name") == "ict-track2-mcp",
              f"got {info}")

        c.call("notifications/initialized", {}, notify=True)

        # M2 tools/list
        r = c.call("tools/list")
        tools = r.get("result", {}).get("tools", [])
        names = sorted(t["name"] for t in tools)
        check("M2 tools/list 返回 3 个工具", len(tools) == 3, f"got {names}")
        check("M3 工具名符合预期",
              names == ["list_sources", "lookup_chunk", "verify_quote"], f"got {names}")
        check("M4 每个工具都有 inputSchema",
              all("inputSchema" in t for t in tools))

        # M5 lookup_chunk 命中
        r = c.call("tools/call", {"name": "lookup_chunk",
                                  "arguments": {"chunk_id": SAMPLE_CHUNK_ID}})
        text = r.get("result", {}).get("content", [{}])[0].get("text", "")
        payload = json.loads(text)
        check("M5 lookup_chunk 命中真实 chunk_id", payload.get("found") is True,
              f"got {payload.get('message') or payload}")
        check("M6 返回标题与来源字段",
              bool(payload.get("title")) and "source" in payload,
              f"got title={payload.get('title')!r}, keys={sorted(payload)}")

        # M7 lookup_chunk 未命中
        r = c.call("tools/call", {"name": "lookup_chunk",
                                  "arguments": {"chunk_id": "does-not-exist-0001"}})
        payload = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M7 未命中返回 found=false", payload.get("found") is False)

        # M8 verify_quote 能验证真实引用
        # 用一条全量扫描下也干净的引用。原先这里用「优化营商环境」断言
        # verified=True，那其实是 B1 的产物：风险扫描只跑了前 max_hits 条，
        # 排在后面的「不利于优化营商环境」没被看见。全量扫描后它必须报风险
        # （见 M12），所以正例换成语料里没有边界否定的专名。
        r = c.call("tools/call", {"name": "verify_quote",
                                  "arguments": {"quote": "市场准入负面清单"}})
        payload = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M8 verify_quote 命中真实引用",
              payload.get("verified") is True and payload.get("hit_count", 0) > 0,
              f"got {payload.get('message')}")

        # M12 B1：风险扫描与返回列表解耦 —— 同一引用、同一语料，换 max_hits
        # 不得改判。修复前 max_hits=10 → verified=True/risk=[]，
        # max_hits=500 → verified=False/risk=['omitted_negation']。
        # 引用原先用「优化营商环境」：它当时靠「不利于/驰而不息」里的「不」
        # 触发 omitted_negation。R2 改成「否定词必须是独立语义单元」后那条
        # 引用变成干净引用（正例，见 M8 的同族断言），故换用「营商环境」——
        # 它由真否定算子「不得」触发，B1 的判据不受影响。
        seen = []
        for mh in (10, 500):
            r = c.call("tools/call", {"name": "verify_quote",
                                      "arguments": {"quote": "营商环境",
                                                    "max_hits": mh}})
            p = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
            seen.append((p.get("verified"), tuple(p.get("risk_flags") or ()),
                         p.get("hit_count"), p.get("returned_hits")))
        check("M12 max_hits 不改变判定、风险与总命中数",
              seen[0][:3] == seen[1][:3],
              f"got max_hits=10 → {seen[0]}, max_hits=500 → {seen[1]}")
        check("M13 max_hits 仅限制实际返回数",
              seen[0][3] == min(10, seen[0][2])
              and seen[1][3] == min(500, seen[1][2]),
              f"got returned_hits {seen[0][3]} / {seen[1][3]}")

        # M9 verify_quote 拒绝编造引用
        r = c.call("tools/call", {"name": "verify_quote",
                                  "arguments": {"quote": "这段话在语料里绝对不存在xyz123"}})
        payload = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M9 verify_quote 拒绝编造引用",
              payload.get("verified") is False and payload.get("hit_count") == 0)

        # M10 list_sources
        r = c.call("tools/call", {"name": "list_sources",
                                  "arguments": {"topic": "营商环境", "top": 3}})
        payload = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M10 list_sources 返回统计",
              payload.get("matched_chunks", 0) > 0 and "by_source" in payload,
              f"got {payload.get('matched_chunks')}")

        # M11 未知工具：MCP 规范要求协议级错误（-32602），不是 result.isError。
        # 回 isError 会让客户端把「方法/参数错误」当成「工具执行失败」去重试，
        # 而那个工具根本不存在 —— 重试永远不会成功。
        r = c.call("tools/call", {"name": "no_such_tool", "arguments": {}})
        err = r.get("error") or {}
        check("M11 未知工具返回 -32602（协议级错误）",
              err.get("code") == -32602 and "result" not in r, f"got {r}")

        # M14 B2：params 不是对象时回 -32602，而不是抛 AttributeError 把进程带走。
        # 修复前：`'list' object has no attribute 'get'` → rc=1，之后所有请求丢失。
        bad = c.call_raw({"jsonrpc": "2.0", "id": 9001, "method": "tools/call",
                          "params": [1, 2]})
        err = bad.get("error") or {}
        check("M14 params 非对象回 -32602",
              err.get("code") == -32602 and "result" not in bad, f"got {bad}")
        # M15 畸形请求之后进程仍能服务
        r = c.call("tools/list")
        check("M15 畸形 params 之后进程存活",
              c.alive() and len(r.get("result", {}).get("tools", [])) == 3,
              f"alive={c.alive()} stderr={c.stderr()[:300]}")
        # M16 tools/list 与 initialize 同样校验 params
        bad2 = c.call_raw({"jsonrpc": "2.0", "id": 9002, "method": "tools/list",
                           "params": "oops"})
        check("M16 tools/list 的 params 非对象回 -32602",
              (bad2.get("error") or {}).get("code") == -32602, f"got {bad2}")
        # M17 未知工具（-32602）不得带走会话，也不得污染后续调用
        r = c.call("tools/call", {"name": "lookup_chunk",
                                  "arguments": {"chunk_id": SAMPLE_CHUNK_ID}})
        p = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M17 未知工具之后会话存活且工具正常",
              c.alive() and p.get("found") is True,
              f"alive={c.alive()} got {p.get('message') or p}")

        # M18 isError 由调用层显式决定，不由 payload 里有没有 "error" 键推断。
        # 修复前：一个正常返回 {"error_count": 0} 的工具会被标成失败。
        sys.path.insert(0, os.path.join(ROOT, "src"))
        from ict_track2_mcp.server import _result_text
        ok_payload = _result_text({"error_count": 0, "matched_chunks": 3}, False)
        bad_payload = _result_text({"error": "boom"}, True)
        check("M18 含 error 键的成功响应不标 isError",
              ok_payload["isError"] is False and bad_payload["isError"] is True,
              f"got ok={ok_payload['isError']} err={bad_payload['isError']}")

        # M19 畸形 JSON 必须回 -32700（Parse error），不能静默丢弃。
        # 修复前坏行被 continue 吃掉，客户端永远等不到响应，也分不清是谁的错。
        bad_json = c.send_raw_line('{"jsonrpc":"2.0","id":2,"method":')
        check("M19 畸形 JSON 回 -32700 Parse error",
              (bad_json.get("error") or {}).get("code") == -32700
              and bad_json.get("id") is None,
              f"got {bad_json}")
        # M20 合法 JSON 但不是对象（数组）回 -32600，同样不静默丢弃
        not_obj = c.send_raw_line('[1, 2]')
        check("M20 非对象 JSON 回 -32600 Invalid Request",
              (not_obj.get("error") or {}).get("code") == -32600
              and c.alive(),
              f"got {not_obj} alive={c.alive()}")

        # M21 list_sources 的 top 有上限。修复前 top=10**6 → documents=12250，
        # JSON 1.48 MB，5 ms 内就能把整个语料库的文档清单塞进上下文。
        r = c.call("tools/call", {"name": "list_sources",
                                  "arguments": {"top": 10**6}})
        raw = r.get("result", {}).get("content", [{}])[0].get("text", "")
        p = json.loads(raw)
        check("M21 list_sources 的 top 有上限",
              len(p.get("documents") or []) <= 200 and len(raw) < 200_000,
              f"docs={len(p.get('documents') or [])} bytes={len(raw)}")

        # M22 省略号短段：命中成立（不判「查不到」），但短段没核验过 ⇒ partial。
        # 修复前 "优化营商环境……好" 只剩 1 段 → return [] → 整条「未找到」。
        r = c.call("tools/call", {"name": "verify_quote",
                                  "arguments": {"quote": "优化营商环境……好"}})
        p = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M22 省略号短段不判「查不到」，但标 partial",
              p.get("hit_count", 0) > 0 and p.get("verified") is False
              and p.get("partial") is True
              and "unverified_segment" in (p.get("risk_flags") or [])
              and p.get("dropped_segments") == ["好"],
              f"hit_count={p.get('hit_count')} risk={p.get('risk_flags')} "
              f"dropped={p.get('dropped_segments')}")

        # M23 chunk_id 非字符串时返回体仍是 string（M8）：schema 声明 string，
        # 修复前把原值（数组 / null）原样回传，调用方按 schema 解析会失败。
        r = c.call("tools/call", {"name": "lookup_chunk",
                                  "arguments": {"chunk_id": ["a"]}})
        p = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M23 chunk_id 非字符串时返回体仍为 string",
              isinstance(p.get("chunk_id"), str),
              f"got {type(p.get('chunk_id')).__name__} {p}")

        # M24 top=0 真的到达 sources()（M5）：修复前 server 的 `or 30` 把 0
        # 变成 30，lookup 里对 top=0 的处理是死代码。现在 0 = 只要统计不要明细。
        r = c.call("tools/call", {"name": "list_sources",
                                  "arguments": {"topic": "营商环境", "top": 0}})
        p = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
        check("M24 top=0 只要统计、不要明细",
              p.get("matched_chunks", 0) > 0
              and p.get("documents") == [] and p.get("by_source") == {}
              and bool(p.get("by_year")),
              f"docs={len(p.get('documents') or [])} "
              f"by_source={p.get('by_source')} by_year={bool(p.get('by_year'))}")

        # M25 `"id": null` 是合法 id，不是通知（L9）。修复前 is_notification
        # 用 `mid is None` 判断，未知方法 + id:null 被当通知静默丢弃，
        # 客户端永远等不到响应（只能超时）。
        r = c.call_raw({"jsonrpc": "2.0", "id": None,
                        "method": "no/such/method"})
        check("M25 id:null 也回响应（-32601）",
              "id" in r and r.get("id") is None
              and (r.get("error") or {}).get("code") == -32601,
              f"got {r}")

        # L31 本包零依赖、测试不 import mcp SDK（L4）。修复前 docstring 说
        # 「需要先 uv pip install -e . 装好 mcp SDK」，把「装本包」错记成
        # 「装 SDK」，维护者会去找一个根本不存在的依赖。
        tree = ast.parse(open(__file__, encoding="utf-8").read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        check("L31 测试不依赖 mcp SDK", "mcp" not in imported,
              f"imported={sorted(imported)}")

        # ---- 第二轮对抗（round2）：两条 server 层判据，要独立语料 ----
        # L37 R1/A2：整句含否定框架而引用不含 ⇒ 升为 `context_negation` 风险。
        # 修复前 `sentence_negation` 是死字段（只在 fragment 时算、只进 message），
        # 非 fragment 的引用把禁止条款引成陈述句时静默通过。
        d37 = tempfile.mkdtemp(prefix="corpus_m37_")
        fp37 = os.path.join(d37, "chunks.jsonl.gz")
        with gzip.open(fp37, "wt", encoding="utf-8") as f:
            f.write(json.dumps({
                "chunk_id": "m37-0001", "doc_id": "m37", "char_offset": 0,
                "title": "列举式禁止条款", "date": "2026-01-01", "source": "自测",
                "text": "在政府采购活动中，重点避免出现以下行为：（1）不得将"
                        "供应商的注册资本、资产总额、营业收入、从业人员、利润、"
                        "纳税额等规模条件作为资格要求；（2）不得以特定行政区域"
                        "业绩作为加分条件。",
            }, ensure_ascii=False) + "\n")
        c37 = McpClient(server_cmd("--data", fp37))
        try:
            r = c37.call("tools/call", {
                "name": "verify_quote",
                "arguments": {"quote": "将供应商的注册资本、资产总额、营业收入、"
                                       "从业人员、利润、纳税额等规模条件作为资格要求"}})
            p37 = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
            check("L37 整句否定框架升为 context_negation",
                  p37.get("verified") is False and p37.get("partial") is True
                  and "context_negation" in (p37.get("risk_flags") or []),
                  f"verified={p37.get('verified')} risk={p37.get('risk_flags')}")
        finally:
            c37.close()

        # L38 R1/A5：引用停在「不得少于」上、原文紧接着数字 ⇒ `dangling_comparison`。
        # 数量是这句话的全部信息量；截掉后只剩「要求至少/至多」的骨架，模型可以
        # 任意补数而仍显示「逐字可核实」（A5：17 字，连 fragment 标记都不给）。
        d38 = tempfile.mkdtemp(prefix="corpus_m38_")
        fp38 = os.path.join(d38, "chunks.jsonl.gz")
        with gzip.open(fp38, "wt", encoding="utf-8") as f:
            f.write(json.dumps({
                "chunk_id": "m38-0001", "doc_id": "m38", "char_offset": 0,
                "title": "网络交易平台义务", "date": "2026-01-01", "source": "自测",
                "text": "网络交易平台经营者应当保证平台交易信息的完整性，"
                        "登记内容和记录备份保存时间不得少于60日。",
            }, ensure_ascii=False) + "\n")
        c38 = McpClient(server_cmd("--data", fp38))
        try:
            r = c38.call("tools/call", {
                "name": "verify_quote",
                "arguments": {"quote": "登记内容和记录备份保存时间不得少于"}})
            p38 = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", ""))
            check("L38 悬空量词比较句升为 dangling_comparison",
                  p38.get("verified") is False and p38.get("partial") is True
                  and "dangling_comparison" in (p38.get("risk_flags") or []),
                  f"verified={p38.get('verified')} risk={p38.get('risk_flags')}")
        finally:
            c38.close()
    finally:
        c.close()

    print(f"\n[test_mcp_protocol] {ok}/{total}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
