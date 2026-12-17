# 真实制造业语料（赛题三·跨行业迁移实测数据）
- docs.jsonl：489 篇 gov.cn 制造业政策原文（4,334,944 字节）
- chunks.jsonl：2,109 块（清洗+切块产物，已导入 Nexent KB 4-1965d2f3，bge-m3 1024 维）
- 复现：tools/corpus-clean.py → corpus-chunk.py → import-corpus.py（见 03-场景无关契约与迁移设计.md）
- 验证：evidence/real-corpus/stage3-report.json（术语命中 765/822）+ import-report.json（2,109 indexed / 0 failed）
