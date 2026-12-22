"""Controlled response replay. The production implementation is read from a fixed public revision."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
BASE = "4c9d1946849f3be6c4380b229afb73a9d3916a39"
words = "工业互联网 智能制造 工厂示范 产业转型 绿色低碳 数据互联 标准规范 申报材料 资金支持 重点项目 安全生产 设备更新 能源利用 质量管理 区域协同".split()
query = "、".join(words)
body = "、".join(words[:9])

def replay():
    source = subprocess.check_output(["git", "-C", str(ROOT), "show", BASE + ":tools/cross-doc-demo.py"])
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home, "ES_API_KEY": ""}):
        path = Path(home) / "cross-doc-demo.py"
        path.write_bytes(source)
        core = runpy.run_path(str(path))
    score = core["idf_lexical_coverage"]
    batches = []
    def respond(*args, raw_body, **kwargs):
        count = len(raw_body.splitlines()[1::2])
        batches.append(count)
        return {"responses": [{"hits": {"total": {"value": 500, "relation": "eq"}}} for _ in range(count)]}
    with patch.dict(score.__globals__, {"_get_index_doc_count": lambda _: 1000, "http_request_json": respond}):
        outputs = [score(query, body, "fixture") for _ in range(3)]
    assert batches == [24, 19] and outputs == [0.2416, 0.6271, 0.6271], (batches, outputs)
    return {"revision": BASE, "frozen_query": query, "frozen_text": body, "count_per_term": 500,
            "document_count": 1000, "batch_sizes": batches, "same_text_coverage": outputs,
            "scope": "injected successful exact counts; no live search, model or quality labels"}

if __name__ == "__main__":
    print(json.dumps(replay(), ensure_ascii=False, indent=2))
