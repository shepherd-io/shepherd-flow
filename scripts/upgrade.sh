#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  shepherd-flow 升级 · 只更新代码，不重放配置
#
#  两条路，别混：
#    · 本脚本   —— 拉快进 → 依赖变了才装 → 重启在跑的服务。不需要 --profile，
#                  不改配置、不碰单元定义。日常更新服务用这条。
#    · install.sh —— 开头会 self_update（默认 --update latest）快进代码，然后
#                  用新代码重跑整个安装（重放配置与单元），需要 --profile。
#                  改了配置 / 加了扩展时才用它。
#
#  用法:
#    bash scripts/upgrade.sh --check        # 只看落后多少，不动手
#    bash scripts/upgrade.sh                # 拉代码 + 依赖 + 重启
#    bash scripts/upgrade.sh --no-restart   # 只更新文件，重启自己来
#    bash scripts/upgrade.sh --dry-run      # 打印将要做什么
#
#  纪律:
#    · 工作区不干净 ⇒ 拒绝（升级会动你的文件，先自己收好）
#    · 只做 `--ff-only`：有分叉就停，不替你合并
#    · `uv.lock` 变了才装依赖；没变不重装
#    · 只 try-restart **已在跑的**单元，不替你 enable 新单元
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHECK=0
DRY_RUN=0
RESTART=1
UNITS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)        DIR="${2:?--dir 需要值}"; shift 2 ;;
    --check)      CHECK=1; shift ;;
    --dry-run)    DRY_RUN=1; shift ;;
    --no-restart) RESTART=0; shift ;;
    --units)      IFS=', ' read -r -a UNITS <<<"${2:?--units 需要值}"; shift 2 ;;
    -h|--help)    sed -n '2,22p' "$0" | sed 's/^#  \{0,2\}//'; exit 0 ;;
    *) printf '未知参数: %s（-h 看用法）\n' "$1" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
step() { printf '\n▸ %s\n' "$*"; }
die()  { printf '⛔ %s\n' "$*" >&2; exit 1; }

# ── 0 前提 ─────────────────────────────────────────────
[ -d "$DIR/.git" ] || die "$DIR 不是 git 检出（装的时候用了别的落点？用 --dir 指过去）"
cd "$DIR"

if [ -n "$(git status --porcelain)" ]; then
  die "工作区有未提交改动 —— 升级会动这些文件，先自己收好：
$(git status --short | head -10)
   处理：git stash  /  git commit  /  git checkout -- <文件>"
fi

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
[ "$BRANCH" = "main" ] || die "当前不在 main（$BRANCH）—— 升级只认 main，先切回去"

OLD="$(git rev-parse HEAD)"
say "仓库: $DIR"
say "当前: $OLD ($(git log -1 --format=%s | cut -c1-50))"

# ── 1 取回远程 ─────────────────────────────────────────
step "取回 origin/main"
if [ "$DRY_RUN" -eq 1 ]; then
  say "  （dry-run）git fetch --quiet origin main"
else
  git fetch --quiet origin main || die "取不回来（网络 / 权限）—— 没动本地任何东西"
fi
TARGET="$(git rev-parse origin/main)"
BEHIND="$(git rev-list --count "$OLD..$TARGET")"

if [ "$BEHIND" -eq 0 ]; then
  say "✅ 已是最新（$OLD）"
  exit 0
fi

step "落后 $BEHIND 个提交"
git log --oneline --no-decorate "$OLD..$TARGET" | head -20 | sed 's/^/  /'
[ "$BEHIND" -le 20 ] || say "  … 另有 $((BEHIND - 20)) 个"

if [ "$CHECK" -eq 1 ]; then
  say ""
  say "（--check：只看不动。要去掉这个参数才会真的升级）"
  exit 0
fi

# 分叉检测：落后 ≠ 可以直接快进（本地可能有自己的提交）
if ! git merge-base --is-ancestor "$OLD" "$TARGET"; then
  die "本地有 $TARGET 里没有的提交（分叉）—— 不替你合并，先自己 rebase/merge"
fi

# ── 2 依赖：只在 uv.lock 变了才装 ──────────────────────
DEPS_CHANGED=0
if git diff --name-only "$OLD" "$TARGET" | grep -qx "uv.lock"; then
  DEPS_CHANGED=1
fi

# ── 3 快进 ─────────────────────────────────────────────
step "快进到 $TARGET"
if [ "$DRY_RUN" -eq 1 ]; then
  say "  （dry-run）git merge --ff-only $TARGET"
else
  git merge --ff-only --quiet "$TARGET" || die "快进失败 —— 工作区没被改动，HEAD 仍在 $OLD"
fi

if [ "$DEPS_CHANGED" -eq 1 ]; then
  step "uv.lock 变了 ⇒ 同步依赖"
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  （dry-run）uv sync --frozen"
  elif command -v uv >/dev/null 2>&1; then
    uv sync --frozen || die "依赖同步失败 —— 代码已更新但依赖没对齐，先别重启；修好后重跑本脚本"
  else
    die "uv.lock 变了但本机没有 uv —— 装 uv 后重跑，或手动 uv sync --frozen"
  fi
else
  say "  uv.lock 没变 ⇒ 不重装依赖"
fi

# ── 4 重启（只重启在跑的）──────────────────────────────
if [ "$RESTART" -eq 0 ]; then
  step "跳过重启（--no-restart）"
  say "  自己来：systemctl --user try-restart shepherd-*-gateway.service shepherd-listener.service shepherd-web.service"
  exit 0
fi

step "重启服务"
if [ "${#UNITS[@]}" -eq 0 ]; then
  mapfile -t UNITS < <(systemctl --user list-unit-files --no-legend 'shepherd-*.service' 2>/dev/null | awk '{print $1}' | sort -u)
fi
[ "${#UNITS[@]}" -gt 0 ] || say "  （没找到 shepherd-*.service —— 换 --units 指定）"

FAILED=()
for u in "${UNITS[@]}"; do
  if ! systemctl --user is-active --quiet "$u"; then
    say "  · $u 未在运行 ⇒ 不动"
    continue
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  （dry-run）systemctl --user try-restart $u"
    continue
  fi
  if systemctl --user try-restart "$u"; then
    say "  ✓ $u"
  else
    say "  ✗ $u"
    FAILED+=("$u")
  fi
done

# ── 5 验收 / 回滚 ──────────────────────────────────────
step "验收"
for u in "${UNITS[@]}"; do
  systemctl --user is-active --quiet "$u" && say "  ✓ $u active" || say "  ✗ $u 不是 active"
done

if [ "${#FAILED[@]}" -gt 0 ]; then
  say ""
  say "⛔ 有单元没起来：${FAILED[*]}"
  say "   回滚：git -C $DIR reset --hard $OLD && systemctl --user try-restart ${FAILED[*]}"
  exit 1
fi

say ""
say "升级完成: $OLD → $(git rev-parse --short HEAD)"
say "体检（推荐跑一次）："
say "  bash $DIR/scripts/install.sh doctor --dir $DIR --profile <profile>"
say "回滚："
say "  git -C $DIR reset --hard $OLD && systemctl --user try-restart shepherd-*-gateway.service shepherd-listener.service shepherd-web.service"
