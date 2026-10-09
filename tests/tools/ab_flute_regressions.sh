#!/usr/bin/env bash
# 修复前/后 A/B 对照（docs/design/flute-adapter.md · 两处回归）
#
# 用**真代码 + 真飞书适配器**跑同一组输入：
#   A（修复前 = HEAD c1cb5b8 的 core.py）
#       · problem1: 牧笛 answer 入站 ⇒ UnboundLocalError
#       · problem2: 牧笛通道 id 当 receive_id ⇒ 飞书 400 / code=230001
#   B（修复后 = 工作树 core.py）
#       · 两者都不出现
#
# 安全：core.py 先备份到备份目录（$BAK_DIR，默认 $HOME/backups）；跑完自动还原并校验 md5。
set -u
REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
STAMP=$(date +%Y%m%d-%H%M%S)
OUT=${OUT:-/tmp/t981b031e-ab-$STAMP}
CORE=$REPO/src/shepherd/gateway/core.py
BAK=${BAK_DIR:-$HOME/backups}/shepherd-flow-core.py.bak-t981b031e-$STAMP
mkdir -p "$OUT"

cp -a "$CORE" "$BAK"
BEFORE=$(md5sum "$CORE" | awk '{print $1}')
echo "[ab] 备份: $BAK  md5=$BEFORE"
echo "[ab] 输出目录: $OUT"

run_case() {
  local tag=$1 profile=$2 msgtype=$3
  echo "===== $tag · profile=$profile · type=$msgtype ====="
  ( cd "$REPO" && SHEPHERD_PROFILE=$profile \
      PROBE_FLUTE_CHAT="dm:shepherd:muyangren:shepherd:agent-b" \
      PROBE_FLUTE_TYPE=$msgtype \
      timeout 180 python3 tests/tools/probe_flute_channel_delivery.py 2>&1 ) \
      | tee "$OUT/$tag-$msgtype.log"
}

restore() {
  cp -a "$BAK" "$CORE"
  find "$REPO/src" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null
  local after; after=$(md5sum "$CORE" | awk '{print $1}')
  if [ "$after" = "$BEFORE" ]; then echo "[ab] ✅ core.py 已还原 md5=$after"; else
    echo "[ab] ❌ 还原失败 expected=$BEFORE got=$after"; fi
}
trap restore EXIT

# ── A：修复前 ────────────────────────────────────────────────────────
find "$REPO/src" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null
git -C "$REPO" show HEAD:src/shepherd/gateway/core.py > "$CORE"
echo "[ab] A) 已置入 HEAD 版 core.py  md5=$(md5sum "$CORE" | awk '{print $1}')"
run_case A-premuyangren muyangren answer
run_case A-pre-peer     agent-b   query

# ── B：修复后（还原工作树）────────────────────────────────────────────
find "$REPO/src" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null
restore
trap - EXIT
echo "[ab] B) 已置入工作树版 core.py  md5=$(md5sum "$CORE" | awk '{print $1}')"
run_case B-postmuyangren muyangren answer
run_case B-post-peer    agent-b   query

echo "[ab] 证据目录: $OUT"
