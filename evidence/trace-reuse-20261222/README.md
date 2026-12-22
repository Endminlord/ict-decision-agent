# 同一次原文回查的重复读取优化

`retrieval_trace_source` 本地命中后复用本次读取的文本块，不跨请求缓存，也不省略全库与块内核验。160 个固定公开文本块，16 组成对 AB/BA，首遍和复访分开，共 10,240 次计时调用。除两个耗时字段外，完整响应完全一致。复访 p95 274→226 微秒，中位 156→132 微秒；首遍未测出稳定改善。范围为离线 SQLite 工具函数，不含网络、Nexent 或模型。

从包含基线提交 `4c9d1946849f3be6c4380b229afb73a9d3916a39` 的 Git 仓库根目录运行：

```sh
python3 -B track2-mcp/scripts/build_fts5.py --src ict-corpus-manufacturing-real/chunks.jsonl --out /tmp/ict-trace-bench.db --workers 1
python3 -B evidence/trace-reuse-20261222/bench.py --repo . --db /tmp/ict-trace-bench.db --receipt /tmp/ict-trace-bench-result.json
```

[运行收据](receipt.json) 给出实际代码指纹、固定样本摘要、批次耗时与核验结果。
