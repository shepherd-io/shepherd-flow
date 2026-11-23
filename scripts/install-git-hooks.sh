#!/usr/bin/env bash
# install-git-hooks.sh — 一键安装本仓库的 git hook（.githooks/）
#
# 为什么需要这一步：hook 文件跟着仓库走，但 `core.hooksPath` 是**本地**配置，
# 克隆下来不会自动生效。跑一次这个脚本，之后 commit / push 的门禁就在了。
#
# 用法: scripts/install-git-hooks.sh
# 卸载: git config --unset core.hooksPath
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

HOOK_DIR="$REPO_ROOT/.githooks"
if [ ! -d "$HOOK_DIR" ]; then
    echo "⛔ 没有 $HOOK_DIR —— 这个仓库不提供 hook" >&2
    exit 1
fi

chmod +x "$HOOK_DIR"/* 2>/dev/null || true
git config core.hooksPath .githooks

echo "✅ 已安装 git hook：core.hooksPath=.githooks"
for f in "$HOOK_DIR"/*; do
    [ -f "$f" ] && echo "   · $(basename "$f")"
done
echo
echo "验证: git config --get core.hooksPath   # => .githooks"
echo "临时绕过: git push --no-verify（会绕过所有 hook，慎用）"

# 私有词表：不进仓库，但缺了会让红线检查**静默降级**成只跑通用规则 —— 必须说出来
PRIV="$REPO_ROOT/scripts/redline-private.patterns"
if [ -n "${REDLINE_PRIVATE_PATTERNS:-}" ] && [ -f "${REDLINE_PRIVATE_PATTERNS}" ]; then
    echo "✅ 私有词表: ${REDLINE_PRIVATE_PATTERNS}"
elif [ -e "$PRIV" ]; then
    echo "✅ 私有词表: $PRIV"
else
    echo "⚠️ 未发现私有词表 —— 红线检查只会跑通用规则（凭据 / 长 ID / 绝对路径）"
    echo "   配置: export REDLINE_PRIVATE_PATTERNS=/path/to/patterns，"
    echo "   或 ln -s /path/to/patterns $PRIV"
fi
