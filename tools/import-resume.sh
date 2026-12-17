#!/usr/bin/env bash
# 动态断点续跑导入器（systemd 用户单元 / 手动续传用）
# 配合 import-corpus.py 的确定性 chunk_id _id（幂等 upsert）+ defer-refresh：
# - 优先读取精确 checkpoint（已成功写入的最后一行偏移）；
# - 无 checkpoint 时按 ES _count 回退小窗口（-200，而非旧版 -10000 制造上万重复文档）。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

IDX="${ES_INDEX:-1-43ce427e8b5447ecad015534f953e084}"
SRC="${CORPUS_SRC:-/home/endmin/dsh/research/ict-corpus-chunks/chunks.jsonl}"
BATCH="${IMPORT_BATCH:-200}"
CKPT="${IMPORT_CHECKPOINT:-/tmp/import-corpus.checkpoint}"
CORE="$REPO_ROOT/tools/cross-doc-demo.py"
IMPORTER="$REPO_ROOT/tools/import-corpus.py"
[ -f "$CORE" ] || CORE="/home/endmin/dsh/research/ict-open-source/tools/cross-doc-demo.py"
[ -f "$IMPORTER" ] || IMPORTER="/home/endmin/dsh/research/ict-open-source/tools/import-corpus.py"

exec 9>/tmp/import-corpus.lock
flock -n 9 || exit 0

KEY="${ES_API_KEY:-}"
BASE="${ES_URL:-}"
if [ -z "$KEY" ]; then
  for cand in "$HOME/.dsh/es-key.env" "$HOME/.config/ict-demo.env"; do
    if [ -f "$cand" ]; then
      KEY="$(grep -m1 '^ES_API_KEY=' "$cand" | cut -d= -f2- | tr -d '"'"'"' ' || true)"
      [ -n "$KEY" ] && break
    fi
  done
fi

if [ -z "$KEY" ] || [ -z "$BASE" ]; then
  eval "$(python3 - "$CORE" <<'PY'
import importlib.util, shlex, sys
spec = importlib.util.spec_from_file_location("c", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
print(f"BASE_DEFAULT={shlex.quote(m.ES.rstrip('/'))}")
print(f"KEY_DEFAULT={shlex.quote(m.ES_KEY)}")
PY
)"
  BASE="${BASE:-$BASE_DEFAULT}"
  KEY="${KEY:-$KEY_DEFAULT}"
fi
BASE="${BASE%/}"

COUNT=""
for i in 1 2 3 4 5; do
  COUNT=$(curl -sS --noproxy '*' -m 30 -H "Authorization: ApiKey $KEY" "$BASE/$IDX/_count" 2>/dev/null \
    | python3 -c 'import json,sys;print(json.load(sys.stdin)["count"])' 2>/dev/null) && [ -n "$COUNT" ] && break
  echo "es count attempt $i failed, retry in 15s" >&2
  sleep 15
done
[ -n "$COUNT" ] || { echo "ES count 持续不可用，交还 systemd 稍后重试"; exit 1; }

OFFSET=""
if [ -f "$CKPT" ]; then
  OFFSET=$(python3 - "$CKPT" "$SRC" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    if d.get("src") == sys.argv[2] and isinstance(d.get("next_offset"), int):
        print(max(0, d["next_offset"]))
except Exception:
    pass
PY
)
fi

if [ -z "$OFFSET" ]; then
  # 幂等 upsert 下只需 1 批（-200）小重叠防边界遗漏，不再 -10000
  OFFSET=$(( (COUNT / BATCH) * BATCH - BATCH ))
  [ "$OFFSET" -lt 0 ] && OFFSET=0
fi

echo "resume: ES count=$COUNT -> offset=$OFFSET batch=$BATCH $(date '+%F %T')"
exec python3 -u "$IMPORTER" \
  --index "$IDX" \
  --src "$SRC" \
  --offset "$OFFSET" \
  --batch "$BATCH" \
  --defer-refresh \
  --checkpoint "$CKPT" \
  --report /tmp/import-full.json
