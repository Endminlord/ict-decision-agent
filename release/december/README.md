# 12 月公开离线复验附件

这些 ZIP 是冻结样例。复验原交付时请用压缩包内的代码；验收当前 Git 代码时请按[源码复跑指南](../../docs/reproduce.md)操作。桌面端或服务器上的 Nexent 升级状态需另查发布详情。

这三个小包与 12 月评测包内的对应组件内容一致，可以分别下载并解压。只需要 Python 3.10 或更高版本，无需启动 Nexent 或连接模型。

| 附件 | 在解压目录运行 | 会看到什么 |
| --- | --- | --- |
| [出处与图谱示例](ICT-source-runtime-core.zip) | `python -X utf8 run.py` | 从公开政策中核对 3000 字原句，并显示出处和字符位置。加 `--ontology`，会在 25 个合成文本块上生成 5 条制造业严格候选。 |
| [公开知识库示例](public-kb-demo.zip) | `python -I -B check.py` | 1 个正例和 3 个负例的核验结果。若只想查看导入样本，打开包内 `ingest/`。 |
| [MCP/Skill 引文示例](mcp-skill-citation-demo.zip) | `python -I -B smoke.py` | 对预先固定的公开 RFC 样例执行 6 项核验；先进入解压后的 `mcp-skill-runnable/` 目录；该目录的 README 说明 MCP 启动方式。 |

如需核对下载件，借助仓库根目录 [MANIFEST.sha256](../../MANIFEST.sha256) 中对应 ZIP 的摘要。测量日期、数据规模与 p95 的口径见[12 月实测](../../docs/december-validation.md)。
