#!/usr/bin/env bash
# self_update.sh — 框架自更新（**纯 bash**，不依赖 venv / python）
#
# 为什么必须是**独立脚本**：`install.sh` 正在被执行时被 `git` 改写，bash 会按旧偏移量
# 继续读**新文件**的字节 ⇒ 读到错位的内容。所以更新动作必须发生在「另一个进程」里，
# 由它把目录快进到上游，再由调用方 `exec` 一份**新的** bash 重跑安装器。
#
# 用法
#   bash scripts/self_update.sh --dir <检出> [--source <远端>] [--ref <引用>] \
#                               [--mode latest|keep] [--dry-run]
#
# 三条守卫（缺一不可；任何一条不满足 ⇒ **跳过**，不猜、不强行）
#   1) 是 git 检出 —— 不是（tarball / 手工拷贝）⇒ `skip`
#   2) 已跟踪文件干净 —— `git status --porcelain --untracked-files=no` 非空 ⇒
#      跳过并报「有 N 处已跟踪文件改动」；未跟踪文件**不阻塞**快进（原样保留），
#      若快进会覆盖它们，git 自己会拒绝并原样报错。**不 stash、不 reset、不 clean**
#   3) 只做快进 —— `git merge --ff-only`（先 `git fetch --prune`）；分叉（本地有自己的
#      提交）⇒ `diverged` 并给一条可复制的命令，**不 rebase、不重置**
#
# 退出码（与设计文档一致，供调用方做控制流，**不靠解析文案**）
#   0  已更新（快进成功）
#   10 已是最新（HEAD == 上游目标，一个字节不动）
#   11 跳过（keep / dry-run 只报计划 / 非 git / 工作区脏 / 检出无提交），原因见输出
#   12 分叉（本地与上游各走各的），不自动合并
#   2  真错误（参数错 / 目录不存在 / fetch 失败 / 快进失败）
#
# 输出格式与「所有安装物统一更新策略」一致（框架这一行只有一个出处，就在这里）：
#   🔄 框架 edffe37 → 4a1b2c3（已快进）
#   ✅ 框架 已是最新（edffe37），未改动
#   ⏭ 框架 保持 edffe37（未更新）
#   ⚠️ 框架 未更新：工作区有 3 处已跟踪文件改动
#   ⛔ 框架 未更新：本地与上游已分叉（本地 2 个提交），不自动合并
#
# 这一层是**框架专用**的：扩展（web / game）的更新走 `shepherd.deploy.extensions`
# （账本 + digest 冲突语义），二者共用的是「决策 / 守卫口径 / 输出形状」，不是同一段代码。
set -uo pipefail

DIR=""
SOURCE=""
REF=""
MODE="latest"
DRY_RUN=0

usage() {
  awk '/^# >>> HELP$/ { on = 1; next } /^# <<< HELP$/ { exit } on { sub(/^# ?/, ""); print }' "$0"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)     DIR="${2:-}"; shift 2 ;;
    --source)  SOURCE="${2:-}"; shift 2 ;;
    --ref)     REF="${2:-}"; shift 2 ;;
    --mode)    MODE="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf '⛔ 未知参数: %s（-h 看用法）\n' "$1" >&2; exit 2 ;;
  esac
done

# 短 sha：与设计文档一致，7 位（`edffe37` / `4a1b2c3`）
short() { printf '%s' "${1:0:7}"; }

fail() {  # <一句话>
  printf '⛔ 框架 更新失败：%s\n' "$1" >&2
  exit 2
}

case "$MODE" in
  latest|keep) ;;
  *) printf '⛔ --mode 的值不认识：%s（可用 latest, keep）\n' "$MODE" >&2; exit 2 ;;
esac
[ -n "$DIR" ] || { printf '⛔ 缺 --dir <检出>\n' >&2; exit 2; }
[ -d "$DIR" ] || { printf '⛔ 目录不存在：%s\n' "$DIR" >&2; exit 2; }
if [ -n "$SOURCE" ] && [ -z "$REF" ]; then
  # 远端没给引用 ⇒ 不知道该取哪个分支（不去猜 HEAD，那在不同远端上含义不同）
  printf '⛔ 给了 --source 就必须同时给 --ref（否则不知道该取哪个引用）\n' >&2
  exit 2
fi

# ── 守卫 1：是 git 检出吗（`.git` 可以是目录，也可以是 worktree 的指针文件）──
if [ ! -e "$DIR/.git" ]; then
  printf '⏭ 框架 未更新：%s 不是 git 检出（tarball / 手工拷贝）\n' "$DIR"
  printf '   要跟随最新：git clone <仓库> %s（或按发布产物重新解包）\n' "$DIR"
  exit 11
fi

OLD="$(git -C "$DIR" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null)"
if [ -z "$OLD" ]; then
  printf '⏭ 框架 未更新：检出里还没有提交（空仓库）\n'
  printf '   先做一次提交，或重新 clone\n'
  exit 11
fi

# ── keep：一个字都不碰（连 fetch 都不做 —— 保持就该是零网络、零落盘）──
if [ "$MODE" = keep ]; then
  printf '⏭ 框架 保持 %s（未更新）\n' "$(short "$OLD")"
  exit 11
fi

# ── 守卫 2：已跟踪文件有改动就跳过（未跟踪文件不阻塞快进）──
# 为什么只拦「已跟踪」：`git merge --ff-only` 不会碰未跟踪文件；只有当它确实会覆盖
# 某个未跟踪文件时 git 才会拒绝（我们原样转述）。把未跟踪文件也算「脏」会让正常的
# 安装（笔记 / 备份 / 本地脚本）永远无法更新 —— 这正是「选了 latest 却不动」的根因。
DIRTY_TRACKED="$(git -C "$DIR" status --porcelain --untracked-files=no 2>/dev/null)"
UNTRACKED_COUNT="$(git -C "$DIR" ls-files --others --exclude-standard 2>/dev/null | wc -l | tr -d ' ')"
if [ -n "$DIRTY_TRACKED" ]; then
  CHANGES="$(printf '%s\n' "$DIRTY_TRACKED" | wc -l | tr -d ' ')"
  printf '⚠️ 框架 未更新：工作区有 %s 处已跟踪文件改动\n' "$CHANGES"
  if [ "${UNTRACKED_COUNT:-0}" -gt 0 ]; then
    printf '   （另有 %s 个未跟踪文件；它们不阻塞快进，会原样保留）\n' "$UNTRACKED_COUNT"
  fi
  printf '   本脚本不 stash、不 reset（你的改动一个字不动）。先处理再看：\n'
  printf '     git -C %s status --porcelain\n' "$DIR"
  exit 11
fi
if [ "${UNTRACKED_COUNT:-0}" -gt 0 ]; then
  printf '   ℹ️ 框架 检出有 %s 个未跟踪文件（不阻塞快进，原样保留）\n' "$UNTRACKED_COUNT"
fi

# ── dry-run：只做到「守卫 + 计划」，不 fetch、不合并（dry-run 的承诺是不落盘）──
if [ "$DRY_RUN" -eq 1 ]; then
  printf 'ℹ️  [dry-run] 将把框架 %s 快进到上游最新（先 fetch --prune，再 merge --ff-only）\n' \
    "$(short "$OLD")"
  exit 11
fi

# ── 取上游（唯一会碰网络的一步）──
if [ -n "$SOURCE" ]; then
  if ! ERR="$(git -C "$DIR" fetch --prune --quiet "$SOURCE" "$REF" 2>&1)"; then
    fail "git fetch $SOURCE $REF 失败（网络 / 权限 / 地址）：${ERR:-无输出}"
  fi
  TARGET="$(git -C "$DIR" rev-parse --verify --quiet 'FETCH_HEAD^{commit}' 2>/dev/null)"
  [ -n "$TARGET" ] || fail "fetch 成功但取不到 $SOURCE $REF 的提交"
else
  if ! ERR="$(git -C "$DIR" fetch --prune --quiet origin 2>&1)"; then
    fail "git fetch origin 失败（网络 / 权限）：${ERR:-无输出}"
  fi
  if [ -n "$REF" ]; then
    TARGET="$(git -C "$DIR" rev-parse --verify --quiet "${REF}^{commit}" 2>/dev/null)"
    [ -n "$TARGET" ] || fail "远端没有这个引用：$REF"
  else
    BRANCH="$(git -C "$DIR" rev-parse --abbrev-ref HEAD 2>/dev/null)"
    if [ -n "$BRANCH" ] && [ "$BRANCH" != "HEAD" ] \
       && git -C "$DIR" rev-parse --verify --quiet "origin/${BRANCH}^{commit}" >/dev/null 2>&1; then
      TARGET="$(git -C "$DIR" rev-parse "origin/${BRANCH}")"
    elif git -C "$DIR" rev-parse --verify --quiet 'origin/HEAD^{commit}' >/dev/null 2>&1; then
      TARGET="$(git -C "$DIR" rev-parse 'origin/HEAD')"
    else
      fail "定不了上游分支（没有 origin/<当前分支>，也没有 origin/HEAD）—— 给 --ref 明确指一个"
    fi
  fi
fi

# ── 已是最新：HEAD == 上游目标 ⇒ 一个字节不动（不产生无谓的快进）──
if [ "$TARGET" = "$OLD" ]; then
  printf '✅ 框架 已是最新（%s），未改动\n' "$(short "$OLD")"
  ORIGIN_URL="$(git -C "$DIR" remote get-url origin 2>/dev/null || true)"
  if [ -n "$ORIGIN_URL" ]; then
    printf '   origin：%s\n' "$ORIGIN_URL"
    case "$ORIGIN_URL" in
      /*|./*|../*|file://*)
        printf '   ⚠️ origin 是本地路径：更新只跟随它；若它本身不前进，这里会一直显示「已是最新」。\n'
        printf '      指定真正的上游：--source <仓库地址> --ref <分支>\n'
        ;;
    esac
  fi
  if [ -n "$SOURCE" ]; then printf '   来源：%s %s\n' "$SOURCE" "${REF:-FETCH_HEAD}"; fi
  exit 10
fi

# ── 守卫 3：只做快进 ──
if git -C "$DIR" merge-base --is-ancestor "$OLD" "$TARGET" 2>/dev/null; then
  if ! ERR="$(git -C "$DIR" merge --ff-only --quiet "$TARGET" 2>&1)"; then
    fail "git merge --ff-only 失败：${ERR:-无输出}"
  fi
  NEW="$(git -C "$DIR" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null)"
  printf '🔄 框架 %s → %s（已快进）\n' "$(short "$OLD")" "$(short "${NEW:-$TARGET}")"
  if [ -n "$SOURCE" ]; then printf '   来源：%s %s\n' "$SOURCE" "${REF:-FETCH_HEAD}"; fi
  exit 0
fi

# 快进不了 = 本地有自己的提交。说清「本地几个 / 上游几个」，给一条人能自己决定的命令。
AHEAD="$(git -C "$DIR" rev-list --count "${TARGET}..${OLD}" 2>/dev/null || printf '?')"
BEHIND="$(git -C "$DIR" rev-list --count "${OLD}..${TARGET}" 2>/dev/null || printf '?')"
if [ "${BEHIND:-0}" = "0" ]; then
  printf '⛔ 框架 未更新：本地有 %s 个提交不在上游（不自动合并）\n' "${AHEAD:-?}"
else
  printf '⛔ 框架 未更新：本地与上游已分叉（本地 %s 个提交），不自动合并\n' "${AHEAD:-?}"
fi
printf '   自行决定（本脚本不 rebase、不 reset）：\n'
printf '     git -C %s pull --rebase\n' "$DIR"
exit 12

# >>> HELP
# self_update.sh — 框架自更新（纯 bash，不依赖 venv / python）
#
# 用法
#   bash scripts/self_update.sh --dir <检出> [--source <远端>] [--ref <引用>] \
#                               [--mode latest|keep] [--dry-run]
#
# 选项
#   --dir DIR       要更新的检出（通常 = 安装落点 $INSTALL_DIR）
#   --source REMOTE 从哪个远端取（默认 origin；给了它时必须同时给 --ref）
#   --ref REF       要快进到的引用（分支 / tag / 提交；默认 = 当前分支的 origin/<分支>，
#                   再回落 origin/HEAD）
#   --mode latest   更新到最新（默认）
#   --mode keep     保持不更新（连 fetch 都不做）
#   --dry-run       只跑守卫、只报计划（不 fetch、不合并）
#   -h | --help
#
# 三条守卫（缺一不可；任何一条不满足 ⇒ 跳过，不猜、不强行）
#   1) 是 git 检出（`.git` 存在）—— tarball / 手工拷贝 ⇒ 跳过
#   2) 工作区干净（`git status --porcelain` 为空）—— 脏 ⇒ 跳过并报处数；
#      **不 stash、不 reset、不 clean**
#   3) 只做快进（`git merge --ff-only`，先 `git fetch --prune`）—— 分叉 ⇒ 拒绝，
#      并给一条可复制的 `git pull --rebase`，**不自动把人家的提交 rebase 掉**
#
# 退出码
#   0 已更新 · 10 已是最新 · 11 跳过（keep / dry-run / 非 git / 脏 / 空检出）
#   12 分叉 · 2 真错误（参数错 / 目录不存在 / fetch 失败 / 快进失败）
#
# 输出（框架这一行的唯一出处）
#   🔄 框架 edffe37 → 4a1b2c3（已快进）
#   ✅ 框架 已是最新（edffe37），未改动
#   ⏭ 框架 保持 edffe37（未更新）
#   ⚠️ 框架 未更新：工作区有 3 处已跟踪文件改动
#   ⛔ 框架 未更新：本地与上游已分叉（本地 2 个提交），不自动合并
# <<< HELP
