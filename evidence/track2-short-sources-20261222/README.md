# Track2：将 SQLite 短主题来源清单改为流式读取

实测使用 `7e70bd1cefa7beb6ba2271d246b2b1ddbfd8ad9f` 的基线。公开提交 `4c9d194` 中的 `lookup.py` 与该补丁记录的旧文件相同（Git blob `bc077c9`、SHA-256 见下方命令）。公共制造业输入 `chunks.jsonl` 的 SHA-256 是 `d80df33596c70bbef5d5db07163a9f5f97c2eb19e4c45cba4d0a4ea1c9f67c05`（2,109 块，489 篇）。本补丁只改短主题的 SQLite `sources` 分支，按 `c.id` 逐行返回实际使用的 5 列；原来按 500 行读取 9 列。标题、正文子串、去重、计数和并列顺序的判断保留在原 Python 代码。无新索引、常驻缓存或依赖。

## 避免的实际工作

同一只读库、同一 CPU 核；操作系统文件缓存热、每次重新建 SQLite 连接并在初始化之后单独测查询。12 个短主题每题每臂 8 次轮换测时，另 4 次单独测 Python 分配峰值。每题中位数再取中位数：

|指标|原实现|候选|
|---|---:|---:|
|分配峰值|1,653,186.5 B|145,807.5 B|
|查询墙钟|31.83 ms|30.33 ms|

热态逐题候选/原耗时 0.934–1.022，数据主要支持减少内存分配。对 15 个主题的每次返回都核对了 JSON 编码及字段顺序。附加测试对两个库各 22 种输入 × 3 个 top 共 132 项，返回逐字一致或原异常类型和消息一致；包括大小写、嵌 NUL、NULL 标题、相同正文/标题、多字、未命中与非法 Unicode。另有定向回归与原 lookup 自测（55/55）。

冷态对 5 题 × 2 臂 × 6 次各启一个新进程；仅对独立临时库执行 POSIX_FADV_DONTNEED，每次核对 Linux mincore 均为 0/4922 页驻留。计时包含构造 Corpus、调用 sources 和关闭。冷读每次每臂都是 20,160,512 B（/proc/self/io），包含系统预读；不能解释为 SQL 逐页触及量。以下为每臂 6 次中位数：

|主题|冷墙钟 ms 原/候选|进程 CPU ms 原/候选|进程峰值 RSS KiB 原/候选|
|---|---:|---:|---:|
|制造|38.22 / 36.28|35.79 / 33.14|23128 / 22738|
|标准|42.24 / 41.25|39.53 / 38.36|23126 / 22686|
|工厂|42.10 / 41.75|38.34 / 38.45|23000 / 22730|
|龘龘（未命中）|40.65 / 39.90|38.60 / 36.39|22994 / 22730|
|制造业（长分支对照）|16.09 / 16.01|10.74 / 10.49|22970 / 22960|

每臂数据库物理大小相同，短词查询计划仍是扫描 chunks、按整数主键取 docs。工厂：两臂都解压 2107 次/2,307,928 B；未命中短词为 2109 次/2,310,529 B。壁钟最大值有抖动（未命中候选出现 66.6 ms）；CPU 单题有升有降，不宜对加速或 p95 作保证。以上为本地 SQLite 来源清单，不涉及 Nexent、整套问答、在线 API 或评审正确率。

## 本地重放（Linux）

从已包含这项优化的仓库根目录运行。新代码取当前工作树，旧代码由公开提交按文件导出；随附补丁保留作变更对照。需要能使用 SQLite FTS5 trigram、Linux 的 /proc、mincore 与 posix_fadvise。务必只用**单独构建的临时测试数据库**，避免影响其他任务的 OS 文件缓存。CPU 3 若不可用，可换成一颗空闲允许使用的 CPU 并注明。严格比对时保持相同 Python/SQLite 和 CPU 设置；秒数允许随机器变化。

```bash
set -eu
BASE=4c9d1946849f3be6c4380b229afb73a9d3916a39
HERE="$PWD/evidence/track2-short-sources-20261222"
export OUT="$(mktemp -d)"
export DB="$OUT/bench.db" OLD="$OUT/original.py"
export NEW="$PWD/track2-mcp/src/ict_track2_mcp/lookup.py"
git show "$BASE":track2-mcp/src/ict_track2_mcp/lookup.py > "$OLD"
printf '%s  %s\n' 58f2b04d5151ee342d3862605ee7e9d3ba4c6b06336d9ddbc06e19e11ef8851e "$OLD" | sha256sum -c -
printf '%s  %s\n' 17588f4f1e6d58e8b5d1a2ef604792dbef1b353f08df97ee232da4232dbb379d "$NEW" | sha256sum -c -
python3 -B track2-mcp/scripts/build_fts5.py --src ict-corpus-manufacturing-real/chunks.jsonl --out "$DB" --workers 1
python3 -B track2-mcp/tests/test_sqlite_short_sources.py
python3 -B track2-mcp/tests/test_lookup.py
for run in warm edge diag cold; do taskset -c 3 python3 -B "$HERE/$run.py"; done
```

`bench.json` 保存热态逐题汇总和结果 SHA；`cold.json` 每条原始记录依次为墙钟 ms、CPU ms、RSS KiB、物理读字节、[存驻页数,总页数]、输出 SHA。`edge-and-plan.json` 保存边界对比结果与查询计划；`sql-decode-counts.json` 为同题两臂一致的查询条数/解压次数。回放会在 `$OUT` 写新记录；无网络、凭据、模型或工作区服务依赖。
