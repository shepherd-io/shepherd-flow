#!/usr/bin/env bash
# install-inventory-hook.sh — 安装 inventory git post-commit hook
#
# framework-inventory.md 是「代码的派生物」：每次 commit 后自动重跑生成器，
# 保证库存清单与代码同步（过时窗口 = 提交到下次重跑之间，趋近于零）。
# 设计: docs/design/coding-flow.md（更新机制 1：post-commit hook）
#
# 用法: scripts/install-inventory-hook.sh
# 卸载: rm .git/hooks/post-commit
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOOK="$REPO_ROOT/.git/hooks/post-commit"

cat > "$HOOK" <<'EOF'
#!/usr/bin/env bash
# 自动重跑 inventory 生成器（framework-inventory.md 是代码的派生物，勿手改）
# 由 scripts/install-inventory-hook.sh 安装；卸载: rm .git/hooks/post-commit
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_ROOT"
if command -v shepherd >/dev/null 2>&1; then
    # 失败不阻塞 commit（生成器不可用时不打断开发者）
    shepherd inventory --refresh >/dev/null 2>&1 || true
fi
EOF
chmod +x "$HOOK"
echo "installed post-commit hook: $HOOK"
echo "注：每次 commit 后会自动刷新 framework-inventory.md；若刷新后工作区变脏，把新的 inventory 一并提交即可。"
