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
# 与 `core.hooksPath` 保持一致：设了 .githooks 就写在那里，否则写在 .git/hooks。
# （设了 hooksPath 之后 .git/hooks 下的 hook **不会**被执行 —— 写错地方 = 静默失效。）
if [ "$(git -C "$REPO_ROOT" config --get core.hooksPath 2>/dev/null || true)" = ".githooks" ]; then
    mkdir -p "$REPO_ROOT/.githooks"
    HOOK="$REPO_ROOT/.githooks/post-commit"
else
    HOOK="$REPO_ROOT/.git/hooks/post-commit"
fi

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
