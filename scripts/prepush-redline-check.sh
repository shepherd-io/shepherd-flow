#!/usr/bin/env bash
# prepush-redline-check.sh — push 前红线复扫（词表分层版）
#
# 用法:
#   bash scripts/prepush-redline-check.sh [repo-path] [base-ref]
#   bash scripts/prepush-redline-check.sh --selftest
#   bash scripts/prepush-redline-check.sh --help
#     repo-path 默认 . ；base-ref 默认 origin/main
#
# 退出码: 0 = 通过（可 push）; 1 = 发现红线（禁止 push）; 2 = 用法/环境错误
#
# ── 词表分层 ────────────────────────────────────────────────────────────
# [通用层] 内置于本脚本，随仓库分发。只放「任何使用本框架的项目都可能踩的坑」：
#   · 凭据/密钥（sk- 开头的 API Key、AKIA 访问密钥、PRIVATE KEY 块）
#   · 平台真实长 ID（cli_ / oc_ / ou_ / flute_ 前缀 + 长度阈值）
#   · 调试残留（dbg 短横线开关、方括号 dbg 前缀）
#   · 绝对 home 路径（/home/<user>/、/Users/<user>/、Windows 盘符 Users 目录）
#   · 占位符白名单（形如 oc_xxxxxxxx 的示例值不算红线）
# [私有层] 外置文件，**不进仓库**。放项目/团队特定信息：
#   · 内部文档编号引用、内部任务编号、团队实例名、内部部署路径前缀、内部验证用语
#   · 路径: 环境变量 REDLINE_PRIVATE_PATTERNS
#          （默认 <脚本目录>/redline-private.patterns）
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
#   · 已推送历史不追溯（仅记录）
#   · 改写原则: 去掉内部编号，保留语义
#
set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)

usage() {
  cat <<'USAGE'
用法:
  bash scripts/prepush-redline-check.sh [repo-path] [base-ref]
  bash scripts/prepush-redline-check.sh --selftest
  bash scripts/prepush-redline-check.sh --help

  repo-path 默认 . ；base-ref 默认 origin/main
  退出码: 0 = 通过（可 push）; 1 = 发现红线（禁止 push）; 2 = 用法/环境错误

词表分层:
  通用层  内置于本脚本（凭据/长 ID/调试残留/绝对 home 路径/占位符白名单）
  私有层  外置文件，不进仓库；路径 = $REDLINE_PRIVATE_PATTERNS
          或 <脚本目录>/redline-private.patterns
          格式 <标签名> <正则>，一行一条；模板见 scripts/redline-patterns.example
豁免:
  行内标注即可跳过该行 —— 行尾标记或 HTML 注释标记（见 README）
  仅用于「规则/规范文本中展示违规样本」，不得用于真实违规内容
USAGE
}

MODE=scan
case "${1:-}" in
  -h|--help)  usage; exit 0 ;;
  --selftest) MODE=selftest ;;
esac

REPO="${1:-.}"; BASE="${2:-origin/main}"

# ═══ 通用层（内置，随仓库分发） ═════════════════════════════════════════
# 占位符白名单: 形如示例值的字符串不算红线（按行过滤，故仅用于占位符）
WP='oc_xxxxxxxx|ou_xxxx|t_abc123|story-a1b2c3d4|example|placeholder|YOUR_'
# 豁免标记: 行尾约定 或 HTML 注释（Markdown 友好）
RE_IGNORE='<!--[[:space:]]*redline-ignore[[:space:]]*-->|#[[:space:]]*redline-ignore\b'

pat_secret() { printf '%s' 'sk-[a-zA-Z0-9]{16,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY'; }
pat_id()     { printf '%s' 'cli_[a-zA-Z0-9]{10,}|oc_[a-zA-Z0-9]{15,}|ou_[a-zA-Z0-9]{15,}|flute_[a-zA-Z0-9]{10,}'; }
pat_dbg()    { printf '%s' '\-dbg|\[dbg\]'; }                    # redline-ignore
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

# ═══ 自测 ═══════════════════════════════════════════════════════════════
run_selftest() {
  echo "=== 自测 (红线判定 v3 · 词表分层 + 豁免) ==="
  local SF=0 TMPD
  ok()  { printf '  [ok] %s\n' "$1"; }
  bad() { printf '  [X ] %s\n' "$1"; SF=1; }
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
    '示例内部代号 acme-internal-codename' > "$TMPD/priv.patterns"
  load_patterns_file "$TMPD/priv.patterns" 1
  if [ "${#PRIV_PATS[@]}" -eq 3 ] && [ "${#BLAME_PATS[@]}" -eq 1 ]; then
    ok "私有词表解析: 3 条模式 / 1 条 @ 归属判定"
  else
    bad "私有词表解析异常: ${#PRIV_PATS[@]} 条模式 / ${#BLAME_PATS[@]} 条归属判定"
  fi
  pp() { if printf '%s' "$2" | grep -qE "$3"; then ok "$1"; else bad "$1"; fi; }
  pp '私有层命中: 文档编号样式'        '引用 design-alpha-v1.2 第2节' 'design-[a-z]+-v[0-9]+\.[0-9]+'   # redline-ignore
  pp '私有层命中: 内部代号'            '由 acme-internal-codename 提供' 'acme-internal-codename'
  pp '私有层命中: @ 条目（供归属判定）' '见 docref-123' 'docref-[0-9]{3}'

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

  rm -rf "$TMPD"
  if [ "$SF" -eq 0 ]; then
    echo "=== 自测通过: 通用层 16/16, 私有层 3/3, 分层 1/1, 豁免 4/4, 模板 1/1 ==="
    return 0
  fi
  echo "=== 自测失败: 词表或豁免不达标，禁止用于 push 判定 ==="
  return 1
}

if [ "$MODE" = "selftest" ]; then
  run_selftest
  exit $?
fi

# ═══ 主流程 ═════════════════════════════════════════════════════════════
cd "$REPO" 2>/dev/null || { echo "X 目录不存在: $REPO"; exit 2; }
git rev-parse --verify "$BASE" >/dev/null 2>&1 || { echo "X 基线不存在: $BASE"; exit 2; }

PRIV_FILE="${REDLINE_PRIVATE_PATTERNS:-$SCRIPT_DIR/redline-private.patterns}"
if load_patterns_file "$PRIV_FILE" 1; then :; fi

hit=0; warn=0; WAIVED_TOTAL=0

echo "=== push 前红线复扫（词表分层版）==="
echo "仓库: $(git rev-parse --show-toplevel)"
echo "基线: ${BASE} ($(git rev-parse --short "$BASE"))"
echo "待推送提交: $(git rev-list --count "${BASE}..HEAD") 个"
echo "工作区未提交: $(git status --porcelain | wc -l) 项"
if [ "${#PRIV_PATS[@]}" -eq 0 ]; then
  echo "[i] 未加载私有词表，仅运行通用规则"
  echo "    配置方式: 设置 REDLINE_PRIVATE_PATTERNS，或在脚本同目录创建 redline-private.patterns"
  echo "    格式与示例: scripts/redline-patterns.example"
else
  echo "[i] 私有词表已加载: ${PRIV_FILE}（${#PRIV_PATS[@]} 条，追加于通用层之上）"
fi
echo

# scan <标签> <文本> <正则>：命中行输出（占位符过滤 + redline-ignore 豁免）
scan() {
  local label="$1" text="$2" re="$3" m w k
  m=$(printf '%s\n' "$text" | grep -nE "$re" | grep -viE "$WP" || true)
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
scan_private() {  # scan_private <文本>
  local i
  for i in "${!PRIV_PATS[@]}"; do scan "${PRIV_LABELS[$i]}" "$1" "${PRIV_PATS[$i]}"; done
}

echo "--- [1/5] 未推送新增行扫描 (git diff ${BASE}..HEAD '+') ---"
ADDED=$(git diff "${BASE}..HEAD" | grep -E '^\+' | grep -vE '^\+\+\+')
scan "硬编码密钥"  "$ADDED" "$(pat_secret)"
scan "平台长ID"    "$ADDED" "$(pat_id)"
scan "调试残留"    "$ADDED" "$(pat_dbg)"
scan "绝对路径"    "$ADDED" "$(pat_path)"
scan_private       "$ADDED"
echo

echo "--- [2/5] 未推送 commit message 扫描 ---"
MSGS=$(git log "${BASE}..HEAD" --format='@@%h %s%n%b')
scan "硬编码密钥"  "$MSGS" "$(pat_secret)"
scan "平台长ID"    "$MSGS" "$(pat_id)"
scan "调试残留"    "$MSGS" "$(pat_dbg)"
scan "绝对路径"    "$MSGS" "$(pat_path)"
scan_private       "$MSGS"
echo

echo "--- [3/5] 工作区私有引用归属判定 (pushed / unpushed) ---"
if [ "${#BLAME_PATS[@]}" -eq 0 ]; then
  echo "  [i] 无归属判定模式（私有词表中以 @ 开头的标签），本步跳过"
else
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
fi
echo

echo "--- [4/5] 已推送历史 message 记录（不追溯，仅记录）---"
out=$(git log "$BASE" --format='@@%h %s' | grep -nE "$(pat_id)" | grep -viE "$WP" | grep -vE "$RE_IGNORE" || true)
if [ -n "$out" ]; then printf '%s\n' "$out" | sed 's/^/  [历史记录] /'; else echo "  零命中"; fi
echo

echo "--- [5/5] untracked 文件陷阱（git add -A 会误纳进 amend）---"
UT=$(git status --porcelain | awk '/^\?\?/{print $2}')
if [ -n "$UT" ]; then
  echo "  [!] 存在 untracked 文件：amend/rebase 时禁用 git add -A，改用 git add <具体文件>"
  printf '%s\n' "$UT" | sed 's/^/      /'; warn=1
else
  echo "  [ok] 无 untracked 文件"
fi
echo

if [ "$hit" -eq 1 ]; then
  echo "=== 结论: 发现红线 -> 禁止 push；按「去内部编号、保留语义」重写进原始提交 ==="
  [ "$WAIVED_TOTAL" -gt 0 ] && echo "豁免 ${WAIVED_TOTAL} 行（已跳过）"
  exit 1
fi
echo "=== 结论: 零红线 ✅ (untracked 提醒=${warn}, 豁免 ${WAIVED_TOTAL} 行（已跳过）) ==="
exit 0
