#!/usr/bin/env bash
# prepush-redline-check.sh — push 前红线复扫（词表分层版）
#
# 用法:
#   bash scripts/prepush-redline-check.sh [repo-path] [base-ref]
#   bash scripts/prepush-redline-check.sh --worktree   [repo-path]
#   bash scripts/prepush-redline-check.sh --staged     [repo-path]
#   bash scripts/prepush-redline-check.sh --tree       [repo-path]
#   bash scripts/prepush-redline-check.sh --all        [repo-path] [base-ref]
#   bash scripts/prepush-redline-check.sh --selftest
#   bash scripts/prepush-redline-check.sh --help
#     repo-path 默认 . ；base-ref 默认 origin/main（--worktree / --staged 不需要 base-ref）
#
# ── 扫描范围（scope）─────────────────────────────────────────────────────
#   默认（无范围参数）= 未推送提交（BASE..HEAD）—— 推送门禁语义，保持不变
#     --worktree      = 未提交工作区：已暂存 + 未暂存 + 未跟踪
#                       「写文档即检查」用这个：不等提交、不等 push 就能发现红线
#     --staged        = 仅已暂存（index）
#     --tree          = 全部已跟踪文件（全树审计；用于查已提交/已推送的存量）
#     --all           = 未推送提交 + 未提交工作区（全量）
#   注意: `git diff` **不含 untracked**，未跟踪文件由 `git status --porcelain -z`
#         枚举后逐个读取内容（超大文件跳过并提示；阈值 REDLINE_WT_MAX_BYTES，默认 1 MiB）
#   --tree 的边界与未跟踪文件**不同**: 已跟踪文件按「文本 / 二进制」分流 ——
#         二进制只探文件头部（REDLINE_BIN_PROBE_BYTES，默认 8 KiB）即跳过，不整读巨型非文本；
#         文本照扫，上限 REDLINE_TREE_TEXT_MAX_BYTES（默认 16 MiB）—— **不再**用未跟踪的
#         1 MiB 阈值（单文件 >1 MiB 的源码/文档不能被阈值挡在扫描外）
#   范围参数互斥，同时传多个 -> 退出码 2；输出中的步骤序号按所选范围动态编号
#
# 退出码: 0 = 通过（且已扫 N > 0 行）; 1 = 发现红线;
#         2 = 用法 / 环境错误，**或「无待扫内容」（扫描 0 行 —— 视为未检查，不是通过）**
#
# ── 扫描行数（scanned lines；机器可读输出 `扫描行数: N`）──────────────────
#   无论哪个范围都打印一行 `扫描行数: N`。N = 本次**实际交给内容扫描**的文本行数
#   之和，按所选范围的口径定义:
#     committed = 未推送新增行（git diff BASE..HEAD 的 `+` 行）+ 未推送 commit message 行
#     worktree  = 未提交工作区改动行（已暂存 + 未暂存 + 未跟踪）
#     staged    = 已暂存（index）改动行
#     tree      = 全部已跟踪文件行
#     all       = committed + worktree 之和
#   N == 0 且无命中 ⇒ 退出码 2（「无待扫内容」）。理由: 「零命中」只有伴随 N > 0
#   才算「扫过」—— 空扫描的绿是**空转的绿**（假绿灯），不得当作「已通过」的证据。
#
# ── 词表分层 ────────────────────────────────────────────────────────────
# [通用层] 内置于本脚本，随仓库分发。只放「任何使用本框架的项目都可能踩的坑」：
#   · 凭据/密钥（sk- 开头的 API Key、AKIA 访问密钥、PRIVATE KEY 块）
#   · 平台真实长 ID（cli_ / oc_ / ou_ / flute_ 前缀 + 长度阈值）
#   · 调试残留（dbg 短横线开关、方括号 dbg 前缀）
#   · 实例迁移执行记录（备份文件名 / 表=行数快照 / 表数变化）
#   · 绝对 home 路径（/home/<user>/、/Users/<user>/、Windows 盘符 Users 目录）
#   · 占位符白名单（形如 oc_xxxxxxxx 的示例值不算红线）
# [私有层] 外置文件，**不进仓库**。放项目/团队特定信息：
#   · 内部文档编号引用、内部任务编号、团队实例名、内部部署路径前缀、内部验证用语
#   · 中文名/中文代号**必须补「右侧接续字排除」**：中文无词边界，裸子串会撞普通词
#     （形态 `<名字>($|[^<接续字表>])`；模板见 scripts/redline-patterns.example 示例 3b）
#   · 编号型判据**必须带「位数下限」**：编号越短越容易撞普通标记（测试用例编号 T1–T8、
#     任务项编号）—— 裸 `T[0-9]+` 会把它们当内部任务号 ⇒ 假阳性、挡 push 门
#     （形态 `T[0-9]{3,}`；模板见 scripts/redline-patterns.example 示例 2）
#   · 路径: 环境变量 REDLINE_PRIVATE_PATTERNS
#          （默认 <脚本目录>/redline-private.patterns）
#          linked worktree 里缺该文件时，经 git-common-dir 回退读主 checkout 的同名文件
#          （worktree 不共享被 gitignore 的本地文件；公开 clone 两侧都没有 ⇒ 只跑通用层）
#   · 追加而非替换: 私有层叠加在通用层之上，配置不会削弱通用层
#   · 缺失不静默: 未加载时明确提示，仅跑通用层
#   · 格式: <标签名><空格或制表符><正则>，一行一条；# 开头为注释
#           标签名以 @ 开头 = 该条同时用于第 3 步「工作区归属判定」
#   · 模板: scripts/redline-patterns.example
#
# ── 豁免机制 (redline-ignore) ───────────────────────────────────────────
#   在行内标注即可跳过该行，逐行生效，不影响其它行：
#     # redline-ignore          行尾约定（代码/配置友好）
#     <!-- redline-ignore -->   Markdown 友好（渲染不可见）
#   用途仅限「规则/规范文本中展示违规样本」；不得用于真实违规内容。
#   豁免不静默: 命中行被豁免时输出计数，便于审计。
#
# ── 红线判据 v3（2026-09-10 定稿，承接 v2 / 2026-09-08）─────────────────
#   · 引用是否合法 = 能否在仓库内解析
#     - 合法（放过）: 仓库内相对链接、自指通用词
#     - 非法（命中）: 无法在仓库内解析的外部私有编号/版本引用
#   · 反例文本本身就是真阳性模式 → 用 redline-ignore 标注，不改写措辞
#   · 禁止用白名单做「整行免检」来消除误报 —— 必须改 pattern 本身
#   · 未推送历史逐提交零红线；清理须重写进原始提交，禁叠 chore
#   · **作者 = 提交人 = 同一人类账号**（智能体借所属人类账号提交）：
#     author 与 committer 不一致 ⇒ 红线；机器默认身份（Ubuntu / root / localhost.localdomain）
#     不得入库 ⇒ 红线。逐提交校验，不做白名单豁免（改写方式: filter-branch --env-filter）
#   · 已推送历史不追溯（仅记录）
#   · 改写原则: 去掉内部编号，保留语义
#
set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
SELF="$SCRIPT_DIR/$(basename -- "${BASH_SOURCE[0]}")"

usage() {
  cat <<'USAGE'
用法:
  bash scripts/prepush-redline-check.sh [repo-path] [base-ref]    # 默认: 未推送提交
  bash scripts/prepush-redline-check.sh --worktree [repo-path]    # 未提交工作区
  bash scripts/prepush-redline-check.sh --staged   [repo-path]    # 仅已暂存
  bash scripts/prepush-redline-check.sh --all    [repo-path] [base-ref]
  bash scripts/prepush-redline-check.sh --selftest
  bash scripts/prepush-redline-check.sh --help

  repo-path 默认 . ；base-ref 默认 origin/main
  退出码: 0 = 通过（且已扫 N > 0 行）; 1 = 发现红线;
          2 = 用法 / 环境错误，或「无待扫内容」（扫描 0 行 = 视为未检查，不是通过）

扫描范围（scope，互斥，一次只能选一个）:
  默认        未推送提交 BASE..HEAD —— 推送门禁语义，保持不变
  --worktree  未提交工作区: 已暂存 + 未暂存 + 未跟踪
              「写文档即检查」用这个: 不等提交、不等 push 就能发现红线
  --staged    仅已暂存（index）
  --tree      全部已跟踪文件（全树审计；用于查已提交/已推送的存量）
  --all       未推送提交 + 未提交工作区（全量）
  说明: git diff 不含 untracked，未跟踪文件单独读取内容（超大文件跳过并提示，
        阈值 REDLINE_WT_MAX_BYTES，默认 1 MiB）。
        --tree 按「文本 / 二进制」分流: 二进制只探头部即跳过（REDLINE_BIN_PROBE_BYTES，
        默认 8 KiB），文本照扫（上限 REDLINE_TREE_TEXT_MAX_BYTES，默认 16 MiB）。
        --worktree / --staged / --tree 不需要 base-ref。

词表分层:
  通用层  内置于本脚本（凭据/长 ID/调试残留/实例迁移记录/绝对 home 路径/占位符白名单）
  私有层  外置文件，不进仓库；路径 = $REDLINE_PRIVATE_PATTERNS
          或 <脚本目录>/redline-private.patterns
          （linked worktree 缺该文件时经 git-common-dir 继承主 checkout）
          格式 <标签名> <正则>，一行一条；模板见 scripts/redline-patterns.example
豁免:
  行内标注即可跳过该行 —— 行尾标记或 HTML 注释标记（见 README）
  仅用于「规则/规范文本中展示违规样本」，不得用于真实违规内容
USAGE
}

MODE=scan
SCOPE=committed            # committed | worktree | staged | all
SCOPE_FLAGS=()             # 显式指定的范围参数（用于冲突检测）
POS=()                     # 位置参数: repo-path base-ref

while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help)  usage; exit 0 ;;
    --selftest) MODE=selftest ;;
    --worktree) SCOPE=worktree; SCOPE_FLAGS+=(--worktree) ;;
    --staged)   SCOPE=staged;   SCOPE_FLAGS+=(--staged) ;;
    --tree)     SCOPE=tree;     SCOPE_FLAGS+=(--tree) ;;
    --all)      SCOPE=all;      SCOPE_FLAGS+=(--all) ;;
    --)         shift; while [ "$#" -gt 0 ]; do POS+=("$1"); shift; done; break ;;
    -*)         printf 'X 未知选项: %s（--help 查看用法）\n' "$1" >&2; exit 2 ;;
    *)          POS+=("$1") ;;
  esac
  shift
done

if [ "${#SCOPE_FLAGS[@]}" -gt 1 ]; then
  printf 'X 范围参数冲突: %s（一次只能指定一个）\n' "${SCOPE_FLAGS[*]}" >&2
  exit 2
fi

REPO="${POS[0]:-.}"; BASE="${POS[1]:-origin/main}"

# ═══ 通用层（内置，随仓库分发） ═════════════════════════════════════════
# 占位符白名单: 形如示例值的字符串不算红线（按行过滤，故仅用于占位符）
WP='oc_xxxxxxxx|ou_xxxx|t_abc123|story-a1b2c3d4|example|placeholder|YOUR_'
# 豁免标记: 行尾约定 或 HTML 注释（Markdown 友好）
RE_IGNORE='<!--[[:space:]]*redline-ignore[[:space:]]*-->|#[[:space:]]*redline-ignore\b'

pat_secret() { printf '%s' 'sk-[a-zA-Z0-9]{16,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY'; }
pat_id()     { printf '%s' 'cli_[a-zA-Z0-9]{10,}|oc_[a-zA-Z0-9]{15,}|ou_[a-zA-Z0-9]{15,}|flute_[0-9a-f]{16,}'; }
pat_dbg()    { printf '%s' '\-dbg|\[dbg\]'; }                    # redline-ignore
# 实例迁移执行记录: 备份文件名 / 表=行数快照 / 表数量变化
#   — 机制文档可以讲「怎么迁移」，但不能带某个实例的备份名、行数、表数和执行时间。
#   这类内容正确去处是私有 Obsidian，不是开源仓。
pat_instance() {
  printf '%s' 'flow-pre-[a-z0-9-]+-[0-9]{8}-[0-9]{6}\.db|\b(issues|flow_tasks|flow_stories|flow_bugs|domain_events|projects|project_members)[[:space:]]*=[[:space:]]*[0-9]+\b|[0-9]{2,}[[:space:]]*表[[:space:]]*(→|->)[[:space:]]*[0-9]{2,}[[:space:]]*表'
}
# 绝对 home 路径: 默认覆盖 Linux/macOS/Windows 常见 home 前缀；可用
# REDLINE_HOME_PREFIXES 追加自定义前缀（追加而非替换，不会丢掉默认覆盖）
pat_path()   {
  local extra="${REDLINE_HOME_PREFIXES:-}"
  local base='/home/[a-z_][a-zA-Z0-9._-]*/|/Users/[A-Za-z0-9._-]+/|[A-Za-z]:[\\]Users[\\]'
  if [ -n "$extra" ]; then printf '%s' "${extra}|${base}"; else printf '%s' "$base"; fi
}

# ═══ 私有层（外置文件，不进仓库） ═══════════════════════════════════════
PRIV_LABELS=(); PRIV_PATS=(); BLAME_PATS=(); PRIV_LINES=0; PRIV_INVALID=0

# load_patterns_file <文件> [clear:0|1]
# clear=1 时先清空已加载条目（自测/重载用）
load_patterns_file() {
  local f="$1" clear="${2:-0}" line label pat rc
  if [ "$clear" = 1 ]; then
    PRIV_LABELS=(); PRIV_PATS=(); BLAME_PATS=(); PRIV_LINES=0; PRIV_INVALID=0
  fi
  [ -f "$f" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    label="${line%%[[:space:]]*}"
    pat="${line#"$label"}"
    pat="${pat#"${pat%%[![:space:]]*}"}"
    [ -n "$pat" ] || continue
    printf '' | grep -qE "$pat" 2>/dev/null; rc=$?
    if [ "$rc" -eq 2 ]; then
      PRIV_INVALID=$((PRIV_INVALID + 1))
      printf '[!] 私有词表正则无效，已跳过: %s\n' "$label" >&2
      continue
    fi
    if [ "${label#@}" != "$label" ]; then BLAME_PATS+=("$pat"); label="${label#@}"; fi
    PRIV_LABELS+=("$label"); PRIV_PATS+=("$pat"); PRIV_LINES=$((PRIV_LINES + 1))
  done < "$f"
  return 0
}

# ═══ 命中统计原语（供 scan 与 --selftest 共用） ═════════════════════════
count_hits() {   # count_hits <文本> <正则> -> 未豁免命中行数
  local t="$1" re="$2"
  [ -n "$t" ] || { printf '0\n'; return; }
  printf '%s\n' "$t" | grep -E "$re" | grep -viE "$WP" | grep -vE "$RE_IGNORE" | grep -c . || true
}
count_waived() { # count_waived <文本> <正则> -> 被豁免行数
  local t="$1" re="$2"
  [ -n "$t" ] || { printf '0\n'; return; }
  printf '%s\n' "$t" | grep -E "$re" | grep -viE "$WP" | grep -cE "$RE_IGNORE" || true
}

# ═══ 扫描行数统计（scanned lines；零内容 ⇒ 退出码 2）═════════════════════
# SCANNED_LINES = 各步骤**实际交给内容扫描**的文本行数之和（口径见脚本头注释）
# 恒印一行 `扫描行数: N`；N == 0 且无命中 ⇒ 结论「无待扫内容」＋ 退出码 2。
# 禁止把这一态判成通过（空扫描的绿 = 空转的绿）。
SCANNED_LINES=0
count_lines() {  # count_lines <文本> -> 行数（空文本 = 0）
  local t="$1"
  [ -n "$t" ] || { printf '0\n'; return; }
  printf '%s' "$t" | awk 'END { print NR + 0 }'
}

# ═══ 工作区（未提交）扫描原语 ═══════════════════════════════════════════
# 覆盖三部分: 已暂存（index）+ 未暂存（工作树）+ 未跟踪（untracked）
# 注意: `git diff` 不含 untracked，未跟踪文件必须单独枚举并读取内容
WT_MAX_BYTES="${REDLINE_WT_MAX_BYTES:-1048576}"   # 未跟踪文件读取上限（默认 1 MiB）

# diff_added [git diff 参数...] -> 逐行 "文件:行号: 新增行内容"
#   无参数 = 未暂存；--cached = 已暂存
#   行号按新侧（+）计数: 新增行与上下文行都推进，删除行不推进
diff_added() {
  git diff "$@" 2>/dev/null | awk '
    /^\+\+\+ / { f = $2; sub(/^b\//, "", f); ln = 0; next }
    /^@@/      { if (match($0, /\+[0-9]+/)) { ln = substr($0, RSTART + 1, RLENGTH - 1) + 0 }; next }
    /^\+/      { if (f != "" && f != "/dev/null") { printf "%s:%d: %s\n", f, ln, substr($0, 2) }; ln++ }
    /^ /       { ln++ }
  '
}

# untracked_added -> 逐行 "文件:行号: 内容"
#   用 -z 解析，避免文件名含空格/特殊字符时被截断
untracked_added() {
  local entry xy f size
  while IFS= read -r -d '' entry; do
    xy="${entry:0:2}"
    [ "$xy" = "??" ] || continue
    f="${entry:3}"
    [ -f "$f" ] || continue
    size=$(wc -c < "$f" 2>/dev/null || printf '0')
    if [ "${size:-0}" -gt "$WT_MAX_BYTES" ]; then
      printf '[!] 跳过超大未跟踪文件（%s 字节 > %s）: %s\n' "$size" "$WT_MAX_BYTES" "$f" >&2
      continue
    fi
    awk -v f="$f" '{ printf "%s:%d: %s\n", f, NR, $0 }' "$f"
  done < <(git status --porcelain -z 2>/dev/null)
}

# tracked_added -> 逐行 "文件:行号: 内容"（全部已跟踪文本文件）
#   用于 --tree 全树审计：查已提交/已推送的存量，不依赖 diff 范围
#
#   边界（与 untracked_added 的 1 MiB 阈值不同）:
#     · 二进制 ⇒ 跳过，但**只探文件头部**（REDLINE_BIN_PROBE_BYTES，默认 8 KiB 判 NUL 字节）
#       —— 绝不整读巨型非文本文件；
#     · 文本   ⇒ 照扫，上限 REDLINE_TREE_TEXT_MAX_BYTES（默认 16 MiB）。
#       文本源码/文档不因 1 MiB 阈值被漏扫（单文件 ~1.1 MB 的源码此前正被漏掉）。
TREE_BIN_PROBE_BYTES="${REDLINE_BIN_PROBE_BYTES:-8192}"
TREE_TEXT_MAX_BYTES="${REDLINE_TREE_TEXT_MAX_BYTES:-16777216}"

# is_binary_file <文件> -> 0 = 二进制（跳过）, 1 = 文本
#   只读头部一段做 NUL 字节判定；与扩展名无关（编译产物 / 无后缀可执行文件同样识别）
is_binary_file() {
  local f="$1" nuls
  nuls=$(head -c "$TREE_BIN_PROBE_BYTES" -- "$f" 2>/dev/null | LC_ALL=C tr -dc '\000' | wc -c)
  [ "${nuls:-0}" -gt 0 ]
}

tracked_added() {
  local f size
  while IFS= read -r -d '' f; do
    [ -f "$f" ] || continue
    is_binary_file "$f" && continue            # 二进制: 只看头部，不整读
    size=$(wc -c < "$f" 2>/dev/null || printf '0')
    if [ "${size:-0}" -gt "$TREE_TEXT_MAX_BYTES" ]; then
      printf '[!] 跳过超大文本文件（%s 字节 > %s）: %s\n' "$size" "$TREE_TEXT_MAX_BYTES" "$f" >&2
      continue
    fi
    awk -v f="$f" '{ printf "%s:%d: %s\n", f, NR, $0 }' "$f"
  done < <(git ls-files -z 2>/dev/null)
}

# ═══ 自测 ═══════════════════════════════════════════════════════════════
run_selftest() {
  echo "=== 自测 (红线判定 v3 · 词表分层 + 豁免 + 零待扫内容门禁) ==="
  local SF=0 TMPD
  T_OK=0; T_BAD=0
  ok()  { printf '  [ok] %s\n' "$1"; T_OK=$((T_OK + 1)); }
  bad() { printf '  [X ] %s\n' "$1"; T_BAD=$((T_BAD + 1)); SF=1; }
  hp()  { if printf '%s' "$2" | grep -qE "$($1)"; then ok "$3"; else bad "通用层漏检 $3: $2"; fi; }
  hn()  { if printf '%s' "$2" | grep -qE "$($1)"; then bad "通用层误报 $3: $2"; else ok "$3"; fi; }

  # ── 通用层样本 ──
  # 密钥样本按「拼接」构造: 仓库里不出现形如真实密钥的字面量
  local K1='sk-' K2='ABCDEFGHIJKLMNOPQRST'
  local A1='AKIA' A2='ABCDEFGHIJKLMNOP'
  local P1='-----BEGIN RSA ' P2='PRIVATE KEY-----'
  hp pat_secret "${K1}${K2}" '密钥 sk- 命中'
  hp pat_secret "${A1}${A2}" '密钥 AKIA 命中'
  hp pat_secret "${P1}${P2}" 'PRIVATE KEY 块命中'
  hp pat_id 'cli_a1b2c3d4e5f6g7h8i9j0'                       '长 ID cli_ 命中'        # redline-ignore
  hp pat_id 'oc_0123456789abcdef0123456789abcdef'            '长 ID oc_ 命中'         # redline-ignore
  hp pat_id 'ou_0123456789abcdef0123456789abcdef'            '长 ID ou_ 命中'         # redline-ignore
  hp pat_id 'flute_0123456789abcdef'                         '长 ID flute_ 命中'      # redline-ignore
  hn pat_id 'oc_xxxxxxxx'                                    '占位符 oc_xxxxxxxx 放过'
  hp pat_dbg '开启 -dbg 开关'                                 '调试开关命中'           # redline-ignore
  hp pat_dbg '[dbg] 前缀日志'                                 '调试前缀命中'           # redline-ignore
  hn pat_dbg 'debug 级别日志'                                 '普通 debug 词放过'
  hp pat_instance '备份：flow-pre-demo-20260101-010101.db'      '实例迁移记录: 备份文件名命中' # redline-ignore
  hp pat_instance '结果：issues=139、flow_tasks=182、flow_bugs=0' '实例迁移记录: 行数快照命中' # redline-ignore
  hp pat_instance '表数量 42 表 → 44 表'                        '实例迁移记录: 表数变化命中'   # redline-ignore
  hn pat_instance 'issues 表有 139 行'                          '实例迁移记录: 普通表名/行数描述放过'
  hp pat_path '/home/alice/work/repo'                        'home 路径命中'          # redline-ignore
  hp pat_path '/Users/bob/work/repo'                         'macOS 路径命中'         # redline-ignore
  hp pat_path 'C:\Users\bob\repo'                            'Windows 路径命中'       # redline-ignore
  hn pat_path '$HOME/work/repo'                              '变量路径放过'
  hn pat_path 'the /home directory convention'                '通用词 /home 放过'

  # ── 私有层样本（用临时 fixture，不依赖实际词表） ──
  TMPD=$(mktemp -d 2>/dev/null) || TMPD="/tmp/redline-selftest-$$"
  mkdir -p "$TMPD"
  printf '%s\n' \
    '示例文档编号 design-[a-z]+-v[0-9]+\.[0-9]+' \
    '@示例引用模式 docref-[0-9]{3}' \
    '示例内部代号 acme-internal-codename' \
    '示例中文名 甲乙($|[^丙丁戊])' > "$TMPD/priv.patterns"
  load_patterns_file "$TMPD/priv.patterns" 1
  if [ "${#PRIV_PATS[@]}" -eq 4 ] && [ "${#BLAME_PATS[@]}" -eq 1 ]; then
    ok "私有词表解析: 4 条模式 / 1 条 @ 归属判定"
  else
    bad "私有词表解析异常: ${#PRIV_PATS[@]} 条模式 / ${#BLAME_PATS[@]} 条归属判定"
  fi
  pp() { if printf '%s' "$2" | grep -qE "$3"; then ok "$1"; else bad "$1"; fi; }
  pn() { if printf '%s' "$2" | grep -qE "$3"; then bad "$1"; else ok "$1"; fi; }
  pp '私有层命中: 文档编号样式'        '引用 design-alpha-v1.2 第2节' 'design-[a-z]+-v[0-9]+\.[0-9]+'   # redline-ignore
  pp '私有层命中: 内部代号'            '由 acme-internal-codename 提供' 'acme-internal-codename'
  pp '私有层命中: @ 条目（供归属判定）' '见 docref-123' 'docref-[0-9]{3}'

  # ── 中文名「右侧接续字排除」形态（示例 3b 的正 / 负样本） ──
  # 中文名无词边界 ⇒ 裸子串误报；修法是名字右侧加接续字排除（改 pattern 本身，不是白名单）
  local CN='甲乙($|[^丙丁戊])'
  pp '接续字排除: 后接标点 -> 仍命中'      '见 甲乙，第二节' "$CN"
  pp '接续字排除: 后接其它汉字 -> 仍命中'  '请甲乙看一下'    "$CN"
  pp '接续字排除: 行尾名字 -> 仍命中'      '这一步交给甲乙'  "$CN"
  pn '接续字排除: 名字后紧跟接续字 -> 放过（普通词形态）'   '老甲乙丙丁' "$CN"
  pn '接续字排除: 名字恰好是普通词前两字 -> 放过'           '甲乙丙的报告' "$CN"

  # ── 编号型判据「位数下限」形态（示例 2 的正 / 负样本） ──
  # 编号型判据裸写会把测试用例 / 任务项编号当内部任务号 ⇒ 假阳性；修法是补位数下限
  # （改 pattern 本身，不是白名单），并留真阳性样本 —— 只证误报消失、不证真阳性还在 = 半张卷
  local IDPAT='\bT[0-9]{3,}\b'
  pp '位数下限: 三段编号 -> 仍命中'           '见 T123 的落点'  "$IDPAT"   # redline-ignore
  pp '位数下限: 四段编号 -> 仍命中'           '卡 T1234 的落点' "$IDPAT"   # redline-ignore
  pn '位数下限: 单段编号（测试用例）-> 放过'   'T7 · xx'  "$IDPAT"
  pn '位数下限: 单段编号 + 汉字 -> 放过'       'T4 那个'  "$IDPAT"
  pn '位数下限: 单段编号 + 汉字 -> 放过'       'T8 留痕'  "$IDPAT"
  pn '位数下限: 两段编号 -> 放过'             'T12 挂起' "$IDPAT"

  # ── 分层正确性: 私有样本不得被通用层命中 ──
  local gl=0 f
  for f in pat_secret pat_id pat_dbg pat_path; do
    printf '%s' '引用 design-alpha-v1.2 第2节' | grep -qE "$($f)" && gl=1   # redline-ignore
  done
  if [ "$gl" -eq 0 ]; then ok "分层正确性: 私有样本未被通用层命中"
  else bad "分层正确性: 私有样本被通用层命中（分层失效）"; fi

  # ── 豁免用例 ──
  local RAW n1 n2 n3 w2
  RAW='/home/alice/work/repo'                                   # redline-ignore
  n1=$(count_hits   "$RAW" "$(pat_path)")
  n2=$(count_hits   "$RAW # redline-ignore" "$(pat_path)")
  n3=$(count_hits   "$RAW <!-- redline-ignore -->" "$(pat_path)")
  w2=$(count_waived "$RAW # redline-ignore" "$(pat_path)")
  if [ "$n1" -eq 1 ]; then ok "豁免对照: 无标记 -> 命中（未静默放过）"
  else bad "豁免对照: 无标记却未命中（=$n1）"; fi
  if [ "$n2" -eq 0 ]; then ok "豁免生效: 行尾标记 -> 跳过"
  else bad "豁免失效: 行尾标记仍命中（=$n2）"; fi
  if [ "$n3" -eq 0 ]; then ok "豁免生效: HTML 注释标记 -> 跳过"
  else bad "豁免失效: HTML 注释标记仍命中（=$n3）"; fi
  if [ "$w2" -eq 1 ]; then ok "豁免计数: 被豁免 1 行（可审计）"
  else bad "豁免计数错误（=$w2）"; fi

  # ── 随仓库分发的示例模板可解析 ──
  if [ -f "$SCRIPT_DIR/redline-patterns.example" ]; then
    load_patterns_file "$SCRIPT_DIR/redline-patterns.example" 1
    if [ "${#PRIV_PATS[@]}" -gt 0 ] && [ "$PRIV_INVALID" -eq 0 ]; then
      ok "示例模板可解析: ${#PRIV_PATS[@]} 条模式, 0 条非法"
    else
      bad "示例模板解析异常: ${#PRIV_PATS[@]} 条模式, ${PRIV_INVALID} 条非法"
    fi
  else
    bad "缺少示例模板: $SCRIPT_DIR/redline-patterns.example"
  fi

  # ── 工作区模式用例（临时 git 仓库 fixture，独立于本仓库状态） ──
  # 私有词表用上面的 fixture（REDLINE_PRIVATE_PATTERNS 覆盖），保证与真实词表解耦
  local WR out rc
  WR=$(mktemp -d 2>/dev/null) || WR="/tmp/redline-selftest-wt-$$"
  mkdir -p "$WR/docs"
  if git -C "$WR" init -q >/dev/null 2>&1 \
     && git -C "$WR" config user.email selftest@invalid.local \
     && git -C "$WR" config user.name selftest \
     && printf 'base\n' > "$WR/docs/tracked.md" \
     && git -C "$WR" add docs/tracked.md >/dev/null 2>&1 \
     && git -C "$WR" commit -qm init >/dev/null 2>&1; then
    local INJ='引用 acme-internal-codename 第2节'   # 命中私有层「示例内部代号」

    # 断言: 在 fixture 上跑脚本。用法: wt_expect <期望退出码> <说明> <期望输出正则|-> <脚本参数...>
    wt_expect() {
      local exp="$1" what="$2" want="$3"
      shift 3
      out=$(REDLINE_PRIVATE_PATTERNS="$TMPD/priv.patterns" bash "$SELF" "$@" 2>&1); rc=$?
      if [ "$rc" -ne "$exp" ]; then bad "$what（期望退出码 $exp，实际 $rc）"; return; fi
      if [ "$want" != "-" ] && ! printf '%s' "$out" | grep -qE "$want"; then
        bad "$what（退出码 $exp 正确，但输出未指明 $want）"; return
      fi
      ok "$what"
    }

    # (a) 阴性对照: 干净工作区 = 0 待扫行 -> 退出码 2（空转不得报「通过」）
    wt_expect 2 '工作区模式: 干净工作区（0 待扫行）-> 退出码 2 且明示无待扫内容' '无待扫内容' --worktree "$WR"

    # (b) 已追踪文件「未暂存」注入 -> 1，且逐行输出指明文件与行号（行号为文件真实行号）
    printf '%s\n' "$INJ" >> "$WR/docs/tracked.md"
    wt_expect 1 '工作区模式: 未暂存改动注入红线 -> 退出码 1 且指明文件:行号' 'docs/tracked\.md:2:' --worktree "$WR"

    # (c) 「未跟踪」新文件注入 -> 1（git diff 不含 untracked，单独读取才算覆盖）
    git -C "$WR" checkout -q -- docs/tracked.md
    printf '%s\n' "$INJ" > "$WR/docs/untracked-new.md"
    wt_expect 1 '工作区模式: 未跟踪新文件注入红线 -> 退出码 1 且指明文件:行号' 'untracked-new\.md:1:' --worktree "$WR"

    # (d) 「已暂存」新文件注入 -> 1（此时工作树 == index，`git diff` 为空，只有 index 有内容）
    rm -f "$WR/docs/untracked-new.md"
    printf '%s\n' "$INJ" > "$WR/docs/staged-new.md"
    git -C "$WR" add docs/staged-new.md >/dev/null 2>&1
    wt_expect 1 '工作区模式: 已暂存新文件注入红线 -> 退出码 1 且指明文件:行号' 'staged-new\.md:1:' --worktree "$WR"

    # (e) 撤销全部注入 -> 复跑 2（0 待扫行 ⇒ 空转，不得报通过）
    git -C "$WR" rm -q --cached docs/staged-new.md >/dev/null 2>&1
    rm -f "$WR/docs/staged-new.md"
    wt_expect 2 '工作区模式: 撤销注入后复跑（0 待扫行）-> 退出码 2（不得报通过）' '无待扫内容' --worktree "$WR"

    # (f) 范围隔离对照: 默认（未推送提交）模式不得因工作区改动而命中
    printf '%s\n' "$INJ" >> "$WR/docs/tracked.md"
    out=$(REDLINE_PRIVATE_PATTERNS="$TMPD/priv.patterns" bash "$SELF" "$WR" HEAD 2>&1); rc=$?
    if [ "$rc" -eq 2 ] && ! printf '%s' "$out" | grep -q 'acme-internal-codename'; then
      ok '范围隔离: 默认模式只扫未推送提交（工作区注入 -> 无待扫内容 rc=2，不命中）'
    else bad "范围隔离失效: 默认模式被工作区改动命中或未报无待扫内容（退出码 $rc）"; fi

    # (g) --staged 范围: 仅扫 index
    git -C "$WR" add docs/tracked.md >/dev/null 2>&1
    wt_expect 1 '--staged 范围: 命中已暂存红线并指明文件:行号' 'docs/tracked\.md:2:' --staged "$WR"
    git -C "$WR" reset -q >/dev/null 2>&1
    git -C "$WR" checkout -q -- docs/tracked.md

    # ── 零待扫内容门禁（scanned-lines）: 负 / 正 / 红线 三向自证 ──
    # 反向: 无未推送提交（干净检出）⇒ 无待扫内容 ⇒ 退出码 2（不得报「通过」）
    # 正向: 有未推送提交且内容干净 ⇒ 退出码 0 且 `扫描行数: N`（N > 0）
    # 红线: 未推送提交内含红线 ⇒ 退出码 1（N > 0，不是空转绿）
    local H0
    H0=$(git -C "$WR" rev-parse HEAD)
    git -C "$WR" update-ref refs/remotes/origin/main "$H0" >/dev/null 2>&1
    wt_expect 2 '空转自证: 无未推送提交 -> 退出码 2（不得报通过）' '无待扫内容' "$WR"
    wt_expect 2 '空转自证: 输出明示「扫描行数: 0」' '扫描行数: 0' "$WR"

    printf 'clean sample\n' > "$WR/docs/clean-sample.md"
    git -C "$WR" add docs/clean-sample.md >/dev/null 2>&1
    git -C "$WR" commit -qm 'docs: clean sample' >/dev/null 2>&1
    wt_expect 0 '真扫自证: 有未推送提交且内容干净 -> 退出码 0' '扫描行数: [1-9][0-9]*' "$WR"

    printf '%s\n' "$INJ" >> "$WR/docs/clean-sample.md"
    git -C "$WR" add docs/clean-sample.md >/dev/null 2>&1
    git -C "$WR" commit -qm 'docs: inject sample' >/dev/null 2>&1
    wt_expect 1 '真红线自证: 未推送提交含红线 -> 退出码 1（非空转绿）' 'acme-internal-codename' "$WR"

    # ── 身份红线: 作者≠提交人 / 机器默认身份 ──
    # 两者都必须被拦: 「谁写的」与「谁提交的」不是同一个人 = 签名不可信；
    # 机器默认身份（Ubuntu/root）不代表人类账号，等同于无主提交
    git -C "$WR" reset -q --hard "$H0"
    printf 'id sample\n' > "$WR/docs/id-sample.md"
    git -C "$WR" add docs/id-sample.md >/dev/null 2>&1
    GIT_AUTHOR_NAME=Alice GIT_AUTHOR_EMAIL=alice@invalid.local \
    GIT_COMMITTER_NAME=Bob GIT_COMMITTER_EMAIL=bob@invalid.local \
      git -C "$WR" commit -qm 'docs: id mismatch' >/dev/null 2>&1
    wt_expect 1 '身份红线: 作者≠提交人 -> 退出码 1' '作者≠提交人' "$WR"

    git -C "$WR" reset -q --hard "$H0"
    printf 'ph sample\n' > "$WR/docs/ph-sample.md"
    git -C "$WR" add docs/ph-sample.md >/dev/null 2>&1
    GIT_AUTHOR_NAME=Ubuntu GIT_AUTHOR_EMAIL=ubuntu@localhost.localdomain \
    GIT_COMMITTER_NAME=Ubuntu GIT_COMMITTER_EMAIL=ubuntu@localhost.localdomain \
      git -C "$WR" commit -qm 'docs: placeholder identity' >/dev/null 2>&1
    wt_expect 1 '身份红线: 机器默认身份（Ubuntu@localhost）-> 退出码 1' '占位身份' "$WR"

    # 阴性对照: 同一人类身份（author=committer）-> 不因身份被判红
    git -C "$WR" reset -q --hard "$H0"
    printf 'same sample\n' > "$WR/docs/same-id.md"
    git -C "$WR" add docs/same-id.md >/dev/null 2>&1
    GIT_AUTHOR_NAME=Mumuian GIT_AUTHOR_EMAIL=mumu.studio@outlook.com \
    GIT_COMMITTER_NAME=Mumuian GIT_COMMITTER_EMAIL=mumu.studio@outlook.com \
      git -C "$WR" commit -qm 'docs: same identity' >/dev/null 2>&1
    out=$(REDLINE_PRIVATE_PATTERNS="$TMPD/priv.patterns" bash "$SELF" "$WR" 2>&1); rc=$?
    if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -q '作者≠提交人'; then
      ok '身份红线: 作者=提交人且非占位身份 -> 不误报'
    else bad "身份红线误报: 同身份提交被判红（退出码 $rc）"; fi
    git -C "$WR" reset -q --hard "$H0"

    # ── 全树审计（--tree）· 大文件边界: 文本照扫 / 二进制跳过 ──
    # 回归点: tracked_added() 曾对 > WT_MAX_BYTES（1 MiB）的已跟踪文件直接跳过 ⇒ 单文件
    # 超过 1 MiB 的源码/文档被挡在「零红线」结论之外。现在按文本/二进制分流:
    #   · 文本  ⇒ 照扫（阈值 TREE_TEXT_MAX_BYTES，远高于 1 MiB）
    #   · 二进制 ⇒ 只探文件头部的 NUL ⇒ 跳过（不整读巨型非文本）
    # 夹具造两份 > 1 MiB 的已跟踪文件: 文本（干净）+ 二进制（内含同一个注入串）。
    local BIG BIGBIG biglines=20000
    BIG="$WR/docs/big-text.md"
    BIGBIG="$WR/docs/big-binary.bin"
    awk -v n="$biglines" 'BEGIN { for (i = 1; i <= n; i++) printf "filler line %05d abcdefghijklmnopqrstuvwxyz0123456789\n", i }' > "$BIG"
    { printf '%s\n' "$INJ"; head -c 1200000 /dev/zero; } > "$BIGBIG"
    git -C "$WR" add docs/big-text.md docs/big-binary.bin >/dev/null 2>&1
    local bigsize binsize
    bigsize=$(wc -c < "$BIG"); binsize=$(wc -c < "$BIGBIG")
    if [ "${bigsize:-0}" -gt "$WT_MAX_BYTES" ] && [ "${binsize:-0}" -gt "$WT_MAX_BYTES" ]; then
      ok "大文件夹具: 文本 ${bigsize}B / 二进制 ${binsize}B 均 > 旧 1 MiB 阈值 ${WT_MAX_BYTES}B（= 过去会被跳过的那一档）"
    else
      bad "大文件夹具没造出「超旧阈值」形态: 文本 ${bigsize:-0}B / 二进制 ${binsize:-0}B / 阈值 ${WT_MAX_BYTES}B"
    fi

    # 文本照扫 + 二进制跳过: 注入串只在 big-binary.bin 里（第 1 行）⇒ 仍应零命中，
    # 且不得再出现「跳过超大已跟踪文件」的提示
    wt_expect 0 '全树审计: >1 MiB 文本照扫、>1 MiB 二进制跳过（注入串在二进制里 -> 零命中）' '扫描行数: [1-9][0-9]*' --tree "$WR"
    out=$(REDLINE_PRIVATE_PATTERNS="$TMPD/priv.patterns" bash "$SELF" --tree "$WR" 2>&1); rc=$?
    if ! printf '%s' "$out" | grep -q '跳过超大'; then
      ok '全树审计: 大文本文件不再出现「跳过超大」提示'
    else
      bad '全树审计: 仍在跳过超大已跟踪文件（文本文件被阈值挡在扫描外）'
    fi
    if ! printf '%s' "$out" | grep -q 'big-binary\.bin:'; then
      ok '全树审计: 二进制大文件未被当作文本扫描（零命中）'
    else
      bad '全树审计: 二进制大文件被当文本扫了（NUL 判定失效）'
    fi

    # 文本文件**尾部**注入 -> 必须命中（行号 = 真实行号 ⇒ 全文件被扫到，不是只看头部）
    printf '%s\n' "$INJ" >> "$BIG"
    wt_expect 1 "全树审计: >1 MiB 文本尾部注入红线 -> 命中且行号为真实行号（第 $((biglines + 1)) 行）" "big-text\\.md:$((biglines + 1)):" --tree "$WR"
    git -C "$WR" reset -q --hard "$H0"
  else
    bad '临时 git 仓库 fixture 创建失败（工作区模式用例无法运行）'
  fi
  rm -rf "$WR"

  rm -rf "$TMPD"
  if [ "$SF" -eq 0 ]; then
    echo "=== 自测通过: 共 ${T_OK} 项（通用层样本 / 私有层样本 / 中文名接续字排除 / 编号型位数下限 / 分层正确性 / 豁免 / 模板 / 工作区范围 / 零待扫内容门禁 / 全树大文件边界）==="
    return 0
  fi
  echo "=== 自测失败: ${T_BAD} 项不达标（通过 ${T_OK} 项），词表或范围逻辑不达标，禁止用于判定 ==="
  return 1
}

if [ "$MODE" = "selftest" ]; then
  run_selftest
  exit $?
fi

# ═══ 主流程 ═════════════════════════════════════════════════════════════
cd "$REPO" 2>/dev/null || { echo "X 目录不存在: $REPO"; exit 2; }
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || { echo "X 不是 git 仓库: $REPO"; exit 2; }

# 范围决定需要哪些前置条件:
#   committed / all -> 需要基线（未推送范围扫描）
#   worktree / staged -> 不需要基线（基线只用于归属判定，缺失时该步自动跳过）
NEED_BASE=0
case "$SCOPE" in committed|all) NEED_BASE=1 ;; esac
if [ "$NEED_BASE" -eq 1 ] && ! git rev-parse --verify "$BASE" >/dev/null 2>&1; then
  echo "X 基线不存在: $BASE"; exit 2
fi

# ═══ 私有词表定位（linked worktree 继承） ═══════════════════════════════════
# linked worktree 共享对象但不共享被 gitignore 的本地文件：私有词表只在主 checkout。
# 显式 REDLINE_PRIVATE_PATTERNS 优先；否则依次看脚本同目录与仓库内 scripts/；
# 都没有时回退到主 checkout（git-common-dir）的同名文件。公开 clone 哪都没有
# ⇒ 仍是通用层单跑（generic-only），既有语义不变。
resolve_private_patterns() {
  local own_root="" common="" main_root="" candidate=""
  [ -n "${REDLINE_PRIVATE_PATTERNS:-}" ] && return 0
  own_root=$(git rev-parse --show-toplevel 2>/dev/null) || own_root=""
  candidate="$SCRIPT_DIR/redline-private.patterns"
  if [ -f "$candidate" ]; then
    REDLINE_PRIVATE_PATTERNS="$candidate"
    export REDLINE_PRIVATE_PATTERNS
    return 0
  fi
  if [ -n "$own_root" ] && [ -f "$own_root/scripts/redline-private.patterns" ]; then
    REDLINE_PRIVATE_PATTERNS="$own_root/scripts/redline-private.patterns"
    export REDLINE_PRIVATE_PATTERNS
    return 0
  fi
  common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || return 0
  [ -n "$common" ] || return 0
  main_root=$(dirname "$common")
  candidate="$main_root/scripts/redline-private.patterns"
  if [ -f "$candidate" ]; then
    REDLINE_PRIVATE_PATTERNS="$candidate"
    export REDLINE_PRIVATE_PATTERNS
    echo "[i] 私有词表继承自主 checkout: $candidate"
  fi
  return 0
}

resolve_private_patterns

PRIV_FILE="${REDLINE_PRIVATE_PATTERNS:-$SCRIPT_DIR/redline-private.patterns}"
if load_patterns_file "$PRIV_FILE" 1; then :; fi

hit=0; warn=0; WAIVED_TOTAL=0

case "$SCOPE" in
  committed) TITLE="push 前红线复扫（词表分层版）"
             SCOPE_DESC="未推送提交（BASE..HEAD；push 门禁，默认）" ;;
  worktree)  TITLE="红线预扫 · 未提交工作区（词表分层版）"
             SCOPE_DESC="未提交工作区（已暂存 + 未暂存 + 未跟踪）" ;;
  staged)    TITLE="红线复扫 · 已暂存（词表分层版）"
             SCOPE_DESC="已暂存（index）" ;;
  tree)      TITLE="红线全树审计（词表分层版）"
             SCOPE_DESC="全部已跟踪文件（存量审计）" ;;
  all)       TITLE="红线复扫 · 全量（词表分层版）"
             SCOPE_DESC="未推送提交 + 未提交工作区" ;;
esac

echo "=== ${TITLE} ==="
echo "仓库: $(git rev-parse --show-toplevel)"
echo "范围: ${SCOPE_DESC}"
if [ "$NEED_BASE" -eq 1 ]; then
  echo "基线: ${BASE} ($(git rev-parse --short "$BASE"))"
  echo "待推送提交: $(git rev-list --count "${BASE}..HEAD") 个"
fi
echo "工作区未提交: $(git status --porcelain | wc -l) 项"
if [ "${#PRIV_PATS[@]}" -eq 0 ]; then
  echo "[i] 未加载私有词表，仅运行通用规则"
  echo "    配置方式: 设置 REDLINE_PRIVATE_PATTERNS，或在脚本同目录创建 redline-private.patterns"
  echo "    格式与示例: scripts/redline-patterns.example"
else
  echo "[i] 私有词表已加载: ${PRIV_FILE}（${#PRIV_PATS[@]} 条，追加于通用层之上）"
fi
echo

# scan <标签> <文本> <正则> [已定位:0|1]
#   已定位=1 表示文本自带 `文件:行号:` 前缀（工作区扫描），不再叠加聚合行号
# 命中行输出（占位符过滤 + redline-ignore 豁免）
scan() {
  local label="$1" text="$2" re="$3" located="${4:-0}" m w k
  if [ "$located" -eq 1 ]; then
    m=$(printf '%s\n' "$text" | grep -E "$re" | grep -viE "$WP" || true)
  else
    m=$(printf '%s\n' "$text" | grep -nE "$re" | grep -viE "$WP" || true)
  fi
  if [ -z "$m" ]; then echo "  [ok] $label 零命中"; return; fi
  w=$(printf '%s\n' "$m" | grep -cE "$RE_IGNORE" || true)
  k=$(printf '%s\n' "$m" | grep -vE "$RE_IGNORE" || true)
  [ "${w:-0}" -gt 0 ] && WAIVED_TOTAL=$((WAIVED_TOTAL + w))
  if [ -z "$k" ]; then
    echo "  [ok] $label 零命中（豁免 ${w} 行，已跳过）"
    return
  fi
  echo "  [X] $label 命中:"
  printf '%s\n' "$k" | sed 's/^/      /'
  [ "${w:-0}" -gt 0 ] && echo "      （另有 ${w} 行被 line-ignore 豁免，已跳过）"
  hit=1
}
scan_private() {  # scan_private <文本> [已定位]
  local i
  for i in "${!PRIV_PATS[@]}"; do scan "${PRIV_LABELS[$i]}" "$1" "${PRIV_PATS[$i]}" "${2:-0}"; done
}

# 通用层 4 类 + 私有层全部模式（步骤 1 / 2 与工作区扫描共用）
scan_common() {  # scan_common <文本> [已定位]
  local loc="${2:-0}"
  scan "硬编码密钥" "$1" "$(pat_secret)" "$loc"
  scan "平台长ID"   "$1" "$(pat_id)"     "$loc"
  scan "调试残留"   "$1" "$(pat_dbg)"    "$loc"
  scan "实例迁移记录" "$1" "$(pat_instance)" "$loc"
  scan "绝对路径"   "$1" "$(pat_path)"   "$loc"
  scan_private      "$1" "$loc"
}

# ── 各步骤（$1 = 当前序号，$2 = 步骤总数）───────────────────────────────
step_committed_added() {   # 未推送提交的新增行
  echo "--- [$1/$2] 未推送新增行扫描 (git diff ${BASE}..HEAD '+') ---"
  local ADDED
  ADDED=$(git diff "${BASE}..HEAD" | grep -E '^\+' | grep -vE '^\+\+\+')
  SCANNED_LINES=$((SCANNED_LINES + $(count_lines "$ADDED")))
  scan_common "$ADDED"
  echo
}

step_committed_msgs() {    # 未推送 commit message
  echo "--- [$1/$2] 未推送 commit message 扫描 ---"
  local MSGS
  MSGS=$(git log "${BASE}..HEAD" --format='@@%h %s%n%b')
  SCANNED_LINES=$((SCANNED_LINES + $(count_lines "$MSGS")))
  scan_common "$MSGS"
  echo
}

step_worktree_changes() {  # 未提交工作区: 已暂存 + 未暂存 + 未跟踪
  echo "--- [$1/$2] 未提交工作区扫描 (已暂存 + 未暂存 + 未跟踪) ---"
  local ADDED
  ADDED=$( { diff_added --cached; diff_added; untracked_added; } )
  SCANNED_LINES=$((SCANNED_LINES + $(count_lines "$ADDED")))
  scan_common "$ADDED" 1     # 文本自带 文件:行号 前缀
  echo
}

step_staged_changes() {    # 仅已暂存（index）
  echo "--- [$1/$2] 已暂存（index）扫描 (git diff --cached) ---"
  local ADDED
  ADDED=$(diff_added --cached)
  SCANNED_LINES=$((SCANNED_LINES + $(count_lines "$ADDED")))
  scan_common "$ADDED" 1     # 文本自带 文件:行号 前缀
  echo
}

step_tree_changes() {       # 全部已跟踪文本文件（存量审计）
  echo "--- [$1/$2] 全树已跟踪文件扫描 (git ls-files) ---"
  local ADDED
  ADDED=$(tracked_added)
  SCANNED_LINES=$((SCANNED_LINES + $(count_lines "$ADDED")))
  scan_common "$ADDED" 1     # 文本自带 文件:行号 前缀
  echo
}

step_worktree_blame() {    # 工作区私有引用归属判定（逐行 git blame）
  echo "--- [$1/$2] 工作区私有引用归属判定 (pushed / unpushed) ---"
  if [ "${#BLAME_PATS[@]}" -eq 0 ]; then
    echo "  [i] 无归属判定模式（私有词表中以 @ 开头的标签），本步跳过"
    echo; return
  fi
  if ! git rev-parse --verify "$BASE" >/dev/null 2>&1; then
    echo "  [i] 基线 ${BASE} 不存在（未 fetch / 本地无该引用），本步跳过 —— 判定仅依据内容扫描"
    echo; return
  fi
  GDIRS=(); for d in src tests scripts; do [ -d "$d" ] && GDIRS+=("$d"); done
  [ "${#GDIRS[@]}" -eq 0 ] && GDIRS=(.)
  wt_waived=0; any=0
  for pat in "${BLAME_PATS[@]}"; do
    while IFS=: read -r f l _rest; do
      [ -z "${f:-}" ] && continue
      lt=$(sed -n "${l}p" "$f" 2>/dev/null)
      printf '%s' "$lt" | grep -qiE "$WP" && continue
      if printf '%s' "$lt" | grep -qE "$RE_IGNORE"; then
        wt_waived=$((wt_waived + 1))
        echo "  [waived  ] $f:$l -> 行内豁免，已跳过"
        continue
      fi
      any=1
      c=$(git blame -L "$l,$l" --porcelain "$f" 2>/dev/null | head -1 | awk '{print $1}')
      if [ -n "$c" ] && git merge-base --is-ancestor "$c" "$BASE" 2>/dev/null; then
        echo "  [pushed  ] $f:$l  ($(git rev-parse --short "$c")) -> 基线不追溯，仅记录"
      else
        echo "  [UNPUSHED] $f:$l  ($(git rev-parse --short "$c" 2>/dev/null)) -> 必须清理"
        hit=1
      fi
    done < <(git grep -nE "$pat" -- "${GDIRS[@]}" 2>/dev/null | grep -v __pycache__)
  done
  if [ "$any" -eq 0 ]; then
    echo "  [ok] 工作区无未豁免私有引用（豁免 ${wt_waived} 处，已跳过）"
  else
    [ "$wt_waived" -gt 0 ] && echo "      （另有 ${wt_waived} 处工作区命中被豁免，已跳过）"
  fi
  echo
}

step_hist_msgs() {         # 已推送历史 message（不追溯，仅记录）
  echo "--- [$1/$2] 已推送历史 message 记录（不追溯，仅记录）---"
  local out
  out=$(git log "$BASE" --format='@@%h %s' | grep -nE "$(pat_id)" | grep -viE "$WP" | grep -vE "$RE_IGNORE" || true)
  if [ -n "$out" ]; then printf '%s\n' "$out" | sed 's/^/  [历史记录] /'; else echo "  零命中"; fi
  echo
}

step_untracked_trap() {    # untracked 文件陷阱提醒（amend / rebase）
  echo "--- [$1/$2] untracked 文件陷阱（git add -A 会误纳进 amend）---"
  local UT
  UT=$(git status --porcelain | awk '/^\?\?/{print $2}')
  if [ -n "$UT" ]; then
    echo "  [!] 存在 untracked 文件：amend/rebase 时禁用 git add -A，改用 git add <具体文件>"
    printf '%s\n' "$UT" | sed 's/^/      /'; warn=1
  else
    echo "  [ok] 无 untracked 文件"
  fi
  echo
}

step_bak_files() {          # 备份文件兜底扫描（.bak 不得入仓 / 不得推送）
  local i="$1" t="$2"
  printf -- '--- [%s/%s] 备份文件扫描 (.bak) ---\n' "$i" "$t"
  local hits
  hits="$(git ls-files 2>/dev/null | grep -E '\.bak' || true)"
  if [ -n "$hits" ]; then
    printf '  [X] 备份文件 命中（.bak 不得入仓）:\n'
    printf '%s\n' "$hits" | head -10 | sed 's/^/      /'
    hit=1
  else
    printf '  [ok] 备份文件 零命中\n'
  fi
}

# 机器默认身份（不是人类账号）: 由 REDLINE_BAD_IDENTITIES 覆盖（追加而非替换语义:
# 传了就用自定义正则，默认仍是这一组 —— 默认覆盖的是「任何机器默认都该拦」的形态）
BAD_IDENTITIES="${REDLINE_BAD_IDENTITIES:-Ubuntu <ubuntu@localhost\.localdomain>|localhost\.localdomain|root@}"

step_identity() {           # 逐提交校验 author / committer
  local i="$1" t="$2" rows n mis ph
  printf -- '--- [%s/%s] 作者 / 提交人一致性（逐提交）---\n' "$i" "$t"
  rows=$(git log "${BASE}..HEAD" --format='%h|%an <%ae>|%cn <%ce>')
  n=$(printf '%s' "$rows" | grep -c . || true)
  if [ "${n:-0}" -eq 0 ]; then
    printf '  [i] 范围内无提交，本步跳过\n\n'; return
  fi
  # 1) author 与 committer 必须是同一个「名字 <邮箱>」
  mis=$(printf '%s\n' "$rows" | awk -F'|' '$2 != $3 { printf "      %s  A:%s  C:%s\n", $1, $2, $3 }')
  if [ -n "$mis" ]; then
    printf '  [X] 作者≠提交人 命中（同一提交必须同一个人签名）:\n'
    printf '%s\n' "$mis"
    hit=1
  else
    printf '  [ok] 作者=提交人（%s 个提交）\n' "$n"
  fi
  # 2) 不得是机器默认身份（形如 Ubuntu <ubuntu@localhost.localdomain> / root@...）
  ph=$(printf '%s\n' "$rows" | grep -E "$BAD_IDENTITIES" | sed 's/^/      /')
  if [ -n "$ph" ]; then
    printf '  [X] 占位身份 命中（机器默认身份不是人类账号）:\n'
    printf '%s\n' "$ph"
    hit=1
  else
    printf '  [ok] 占位身份 零命中\n'
  fi
  # 3) 身份清单（便于人工核对「这批提交署的谁」）
  printf '%s\n' "$rows" | awk -F'|' '{print $2}' | sort | uniq -c | sed 's/^/      /'
  printf '\n'
}

# ── 步骤编排: 按范围选择步骤，序号动态计算 ──────────────────────────────
# committed / all 增加「作者=提交人」逐提交校验（身份红线）；worktree / staged 无提交，不适用
case "$SCOPE" in
  committed) STEPS=(committed_added committed_msgs identity worktree_blame hist_msgs untracked_trap bak_files) ;;
  worktree)  STEPS=(worktree_changes worktree_blame untracked_trap bak_files) ;;
  staged)    STEPS=(staged_changes bak_files) ;;
  tree)      STEPS=(tree_changes bak_files) ;;
  all)       STEPS=(committed_added committed_msgs identity worktree_changes worktree_blame hist_msgs untracked_trap bak_files) ;;
esac
TOTAL=${#STEPS[@]}; idx=0
for st in "${STEPS[@]}"; do
  idx=$((idx + 1))
  "step_${st}" "$idx" "$TOTAL"
done

echo "扫描行数: ${SCANNED_LINES}"
echo

if [ "$hit" -eq 1 ]; then
  case "$SCOPE" in
    committed) echo "=== 结论: 发现红线 -> 禁止 push；按「去内部编号、保留语义」重写进原始提交 ===" ;;
    *)         echo "=== 结论: 发现红线 -> 禁止提交 / push；按「去内部编号、保留语义」改写后复扫 ===" ;;
  esac
  [ "$WAIVED_TOTAL" -gt 0 ] && echo "豁免 ${WAIVED_TOTAL} 行（已跳过）"
  exit 1
fi
# 零内容 ⇒ 非零退出: 「零命中」只有伴随 N > 0 才算「扫过」；空扫描的绿是空转的绿
if [ "$SCANNED_LINES" -eq 0 ]; then
  echo "=== 结论: 无待扫内容（扫描 0 行）—— 不得作为「已通过」的证据 ==="
  echo "    范围(${SCOPE_DESC})内没有可扫描的文本行（可能已推送到基线、或工作区无改动）；"
  echo "    若要出「通过」结论，请先在范围内产生内容（写文档用 --worktree；提交后用默认范围）"
  exit 2
fi
case "$SCOPE" in
  committed) echo "=== 结论: 零红线 ✅ (扫描行数=${SCANNED_LINES}, untracked 提醒=${warn}, 豁免 ${WAIVED_TOTAL} 行（已跳过）) ===" ;;
  *)         echo "=== 结论: 零红线 ✅ (范围=${SCOPE_DESC}, 扫描行数=${SCANNED_LINES}, untracked 提醒=${warn}, 豁免 ${WAIVED_TOTAL} 行（已跳过）) ===" ;;
esac
exit 0
