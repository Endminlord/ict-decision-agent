#!/usr/bin/env bash
# 查询 Elasticsearch 文档计数（跳过系统索引，绕过 HTTP 代理，不依赖固定工作目录）。
# 用法:
#   tools/es-count.sh                # 汇总全部用户索引文档数（输出单整数，兼容 replay-full.sh）
#   tools/es-count.sh --index IDX    # 仅查指定索引 _count
#   tools/es-count.sh --detail       # 输出各用户索引明细
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
CORE="$REPO_ROOT/tools/cross-doc-demo.py"
[ -f "$CORE" ] || CORE="/home/endmin/dsh/research/ict-open-source/tools/cross-doc-demo.py"

IDX=""
DETAIL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --index) IDX="${2:-}"; shift 2 ;;
    --detail) DETAIL=1; shift ;;
    *) IDX="$1"; shift ;;
  esac
done

ESB="${ES_URL:-}"
ESK="${ES_API_KEY:-}"

if [ -z "$ESK" ]; then
  for cand in "$HOME/.dsh/es-key.env" "$HOME/.config/ict-demo.env"; do
    if [ -f "$cand" ]; then
      ESK="$(grep -m1 '^ES_API_KEY=' "$cand" | cut -d= -f2- | tr -d '"'"'"' ' || true)"
      [ -n "$ESK" ] && break
    fi
  done
fi

if [ -z "$ESB" ] || [ -z "$ESK" ]; then
  eval "$(python3 - "$CORE" <<'PY'
import importlib.util, shlex, sys
spec = importlib.util.spec_from_file_location("c", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
print(f"ESB_DEFAULT={shlex.quote(m.ES.rstrip('/'))}")
print(f"ESK_DEFAULT={shlex.quote(m.ES_KEY)}")
PY
)"
  ESB="${ESB:-$ESB_DEFAULT}"
  ESK="${ESK:-$ESK_DEFAULT}"
fi

ESB="${ESB%/}"

if [ -n "$IDX" ]; then
  curl -sS --noproxy '*' -m 20 -H "Authorization: ApiKey $ESK" "$ESB/$IDX/_count" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["count"])'
  exit 0
fi

RAW="$(curl -sS --noproxy '*' -m 20 -H "Authorization: ApiKey $ESK" "$ESB/_cat/indices?h=index,docs.count")"
if [ "$DETAIL" -eq 1 ]; then
  printf '%s\n' "$RAW" | awk '$1 !~ /^\./ {print; s+=$2} END {printf "TOTAL\t%d\n", s}'
else
  printf '%s\n' "$RAW" | awk '$1 !~ /^\./ {s+=$2} END {print s+0}'
fi
