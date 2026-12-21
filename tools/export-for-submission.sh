#!/usr/bin/env bash
# 公开 Git 仓库源码归档（tar.gz）。比赛材料请使用另行核验的比赛提交 ZIP。
# 本工具保留历史命令名，只按当前 MANIFEST 打包源码与公开复验资产。
#
# 用法：
#   bash tools/export-for-submission.sh              # 校验 → 打包到上级目录
#   bash tools/export-for-submission.sh --out /tmp   # 指定输出目录
#   bash tools/export-for-submission.sh --no-verify  # 跳过校验（仅调试用，不推荐）
set -euo pipefail

PKG="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="$(dirname "$PKG")"
VERIFY=1

while [ $# -gt 0 ]; do
  case "$1" in
    --out) [ "$#" -ge 2 ] || { echo "--out 需要一个输出目录" >&2; exit 2; }; OUT_DIR="$2"; shift 2 ;;
    --no-verify) VERIFY=0; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

[ -d "$OUT_DIR" ] || { echo "输出目录不存在：$OUT_DIR" >&2; exit 2; }
OUT_DIR=$(cd "$OUT_DIR" && pwd)
cd "$PKG"

VERIFY_LOG=$(mktemp)
LIST_FILE=$(mktemp) || { rm -f "$VERIFY_LOG"; exit 1; }
trap 'rm -f -- "$LIST_FILE" "$VERIFY_LOG"' EXIT
if [ "$VERIFY" = 1 ]; then
  echo "[1/3] 校验公开源码归档清单"
  if ! sha256sum -c MANIFEST.sha256 >"$VERIFY_LOG" 2>&1; then
    echo "✗ MANIFEST 校验失败，拒绝导出：" >&2
    grep -v ': OK' "$VERIFY_LOG" | head -10 >&2
    exit 1
  fi
  OK=$(grep -c ': OK' "$VERIFY_LOG")
  echo "    ✓ ${OK} 个文件全部匹配"
else
  echo "[1/3] 跳过校验（--no-verify）"
fi

STAMP=$(date +%Y%m%d-%H%M%S)
NAME="ict-public-source-${STAMP}"
TARBALL="${OUT_DIR}/${NAME}.tar.gz"

if [ -e "$TARBALL" ]; then
  echo "输出已存在，请换输出目录或稍后再试：$TARBALL" >&2; exit 1
fi
echo "[2/3] 打包清单中的公开仓库文件"
BASE=$(basename "$PKG")
{
  printf '%s\n' "$BASE/MANIFEST.sha256"
  sed -E 's/^[0-9a-f]{64}  //' "$PKG/MANIFEST.sha256" | sed "s|^|$BASE/|"
} > "$LIST_FILE"
EXPECTED=$(( $(wc -l < "$PKG/MANIFEST.sha256") + 1 ))
ACTUAL=$(wc -l < "$LIST_FILE")
[ "$ACTUAL" -eq "$EXPECTED" ] || { echo "文件清单构造失败：$ACTUAL != $EXPECTED" >&2; exit 1; }
tar czf "$TARBALL" -C "$(dirname "$PKG")" -T "$LIST_FILE"

echo "[3/3] 核对产物"
SIZE=$(du -h "$TARBALL" | cut -f1)
NFILE=$(tar tzf "$TARBALL" | grep -vc '/$' || true)
[ "$NFILE" -eq "$EXPECTED" ] || { echo "归档收录条数异常：$NFILE != $EXPECTED" >&2; exit 1; }
echo "    $TARBALL"
echo "    ${SIZE} · ${NFILE} 个文件"

echo
echo "这是源码归档；参赛上传使用正式评测 ZIP，公开复跑入口见 release/december/README.md。"
echo "清单之外的本地文件和未分发的大型数据不会加入归档。"
