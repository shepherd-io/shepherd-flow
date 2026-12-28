#!/usr/bin/env bash
# check-docs.sh — 文档可发现性一致性检查（引用可解析 · 映射完整 · 反向指针可解析）
#
# 用法:
#   bash scripts/check-docs.sh [repo-path]
#   bash scripts/check-docs.sh --selftest
#   bash scripts/check-docs.sh --help
#     repo-path 默认 .
#
# 退出码: 0 = 通过; 1 = 发现不一致; 2 = 用法/环境错误
#
# ── 四组检查 ────────────────────────────────────────────────────────────
# [A] 相对链接零死链
#     扫描 docs/**/*.md、CONTRIBUTING.md、AGENTS.md、README*.md、scripts/README.md。
#     所有 Markdown 相对链接（含图片 `![](path)`）必须能在仓库内解析。
#     跳过 http/https/mailto/tel 与纯锚点；允许 `path#anchor` 片段（只校验文件部分）。
#     前导 `/` 视为仓库根相对路径。
#
# [B] 映射完整性（防「东西变多后搞错」的机制）
#     解析 docs/README.md 的「文档 ↔ 代码映射」表，逐行校验：
#       · 文档列：Markdown 链接目标必须存在；纯文本名（如 ADR.md、postmortem/）
#         按 docs/ 解析；`无（原因）` = 显式声明「本模块无设计文档」，原因不得为空
#       · 代码列：反引号路径必须存在。同名简写（如 `core.py`）按本行上一个从根
#         解析成功的路径所在目录解析；含中文括号的描述（如 `src/shepherd/（全模块）`）
#         按去括号后的路径解析
#       · 完整性：`src/shepherd/` 下每个顶层包/模块都必须出现在代码列中
#         （包 = 目录本身，或该目录下任一文件——如 `core/loop.py` 即视为 `core/` 已登记）
#         未登记 = 失败 → 新模块必须显式登记（或显式声明「无（原因）」），否则 CI 红
#
# [C] 反向指针可解析（代码 → 文档）
#     扫描 src/ tests/ scripts/ 下的 .py/.sh，校验注释里的指针：
#       形如 `Design: <path>`、`设计参见: <path>`、`设计见: <path>`
#       · 含 `/` 的 .md 路径 = 仓库相对路径 → 必须存在（失败）
#       · 不含 `/` 的裸文件名 = 历史遗留指针 → 列入「待迁移」清单（不阻断 CI）
#         渐进式收敛：本次只要求映射表中已登记的模块带可解析指针
#     另给出统计：映射表里登记为「有文档」的 .py 中有多少已带反向指针（待补清单，不阻断；
#     在映射表里显式声明「无（原因）」的模块不计入分母——它们本就没有文档可指）
#
# [D] ADR 记录结构（ID · 唯一 · 序号 · 取代链 · 索引同步）
#     薄壳：委托 `python3 scripts/adr.py check --root <root>`（检查器取本脚本自己的
#     目录，不看 <root>），透传退出码。规则 R1–R12（R12 只提示不判错）见
#     docs/ADR.md 与 docs/adr/ADR-A111-<slug>.md：
#       目录白名单与文件名 · ID 三处一致 · 唯一性（ID / 归一化标题 / 正文哈希）·
#       必填字段与 <TODO 哨兵 · Status 闭集 · 取代链互指无环 · 引用可解析 ·
#       序号连续（空洞须墓碑补齐）· ID 升序 ⇒ 日期非递减 · 索引逐字节同步 ·
#       墓碑格式 · 规模提示（>120 行或 >10 KB 仅 [i]）。
#     旧「docs/ADR.md 日期非递增」判据已退役（由 ID 序 = 记录序 + 机器生成倒序索引取代）。
#
# ── 判据 ────────────────────────────────────────────────────────────────
#   引用是否合法，取决于能否在仓库内解析（能解析 = 合法；不能解析 = 待修）。
#   与 prepush-redline-check.sh 的分工：
#     红线脚本 = 内容合规（不得出现私密编号/凭据/绝对路径）
#     本脚本   = 结构一致（引用能解析、映射不遗漏、双向锚点可追溯）
#
# ── 豁免（docs-check-ignore）────────────────────────────────────────────
#   行内标注 `# docs-check-ignore`（或沿用 `# redline-ignore`）即跳过该行检查，
#   逐行生效。仅用于「规范文本中展示违规样本」与脚本自测样本构造，不得用于
#   真实不一致内容。豁免不静默：每组检查末尾输出豁免行数。
set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)

usage() {
  cat <<'USAGE'
用法:
  bash scripts/check-docs.sh [repo-path]
  bash scripts/check-docs.sh --selftest
  bash scripts/check-docs.sh --help

  repo-path 默认 .
  退出码: 0 = 通过; 1 = 发现不一致; 2 = 用法/环境错误

四组检查:
  [A] 相对链接零死链   docs/ + CONTRIBUTING.md + AGENTS.md + README*.md + scripts/README.md
  [B] 映射完整性       docs/README.md「文档 ↔ 代码映射」表 + src/shepherd 顶层模块登记
  [C] 反向指针可解析   代码里的 Design: / 设计参见: 指针（裸文件名列为待迁移）
  [D] ADR 记录结构     ADR 稳定 ID / 唯一性 / 序号 / 取代链 / 索引同步（委托 scripts/adr.py check）

判据: 引用是否合法，取决于能否在仓库内解析。
分工: prepush-redline-check.sh = 内容合规；本脚本 = 结构一致。
USAGE
}

MODE=scan
case "${1:-}" in
  -h|--help)  usage; exit 0 ;;
  --selftest) MODE=selftest ;;
esac

trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

# 豁免标记（与 prepush-redline-check.sh 同源）
IGNORE_RE='(docs-check-ignore|redline-ignore)'

# ═══ [A] 相对链接零死链 ══════════════════════════════════════════════════
check_links() {
  local root="$1" bad=0 scanned=0 links=0 waived=0
  local -a files=()
  local f raw line link target tgt base

  while IFS= read -r f; do files+=("$f"); done < <(
    find "$root/docs" -type f -name '*.md' 2>/dev/null | LC_ALL=C sort
  )
  for f in "$root/CONTRIBUTING.md" "$root/AGENTS.md" "$root/scripts/README.md"; do
    [ -f "$f" ] && files+=("$f")
  done
  while IFS= read -r f; do files+=("$f"); done < <(
    find "$root" -maxdepth 1 -type f -name 'README*.md' 2>/dev/null | LC_ALL=C sort
  )

  for f in "${files[@]}"; do
    scanned=$((scanned + 1))
    while IFS= read -r raw; do
      [ -n "$raw" ] || continue
      line="${raw%%:*}"
      if sed -n "${line}p" "$f" 2>/dev/null | grep -qE "$IGNORE_RE"; then
        waived=$((waived + 1)); continue
      fi
      link="${raw#*:}"
      target="${link#](}"; target="${target%)}"
      target="${target%% *}"          # 去掉 [x](y "title") 的 title
      case "$target" in
        ''|'#'*|http://*|https://*|mailto:*|tel:*|ftp://*) continue ;;
      esac
      tgt="${target%%#*}"             # 去锚点片段
      [ -n "$tgt" ] || continue
      links=$((links + 1))
      if [ "${tgt#/}" != "$tgt" ]; then
        base="$root/${tgt#/}"
      else
        base="$(dirname -- "$f")/$tgt"
      fi
      if [ ! -e "$base" ]; then
        printf '  [X] 死链 %s:%s -> %s\n' "${f#"$root"/}" "$line" "$target"
        bad=$((bad + 1))
      fi
    done < <(grep -noE '\]\([^)]*\)' "$f" 2>/dev/null || true)
  done

  if [ "$bad" -eq 0 ]; then
    printf '  [ok] 扫描 %d 个文件 / %d 条相对链接，零死链（豁免 %d 行）\n' "$scanned" "$links" "$waived"
    return 0
  fi
  printf '  [X] 相对链接死链 %d 条（扫描 %d 个文件 / %d 条链接，豁免 %d 行）\n' "$bad" "$scanned" "$links" "$waived"
  return 1
}

# ═══ [B] 映射完整性 ══════════════════════════════════════════════════════
check_mapping() {
  local root="$1" bad=0
  local mf="$root/docs/README.md" docdir="$root/docs"
  local start section lno text
  local n_doc=0 n_code=0 n_declared=0 n_module=0 n_module_ok=0
  local waived=0
  local -a CODE_TOKENS=()
  [ -f "$mf" ] || { printf '  [X] 缺少映射表文件: docs/README.md\n'; return 1; }

  start=$(grep -n '^## .*代码映射' "$mf" 2>/dev/null | head -1 | cut -d: -f1)
  if [ -z "${start:-}" ]; then
    printf '  [X] docs/README.md 缺少「文档 ↔ 代码映射」章节\n'
    return 1
  fi
  section=$(awk -v s="$start" 'NR > s { if ($0 ~ /^## /) exit; print NR "\t" $0 }' "$mf")

  while IFS=$'\t' read -r lno text; do
    [ -n "${text:-}" ] || continue
    if printf '%s' "$text" | grep -qE "$IGNORE_RE"; then waived=$((waived + 1)); continue; fi
    case "$text" in '|'*) ;; *) continue ;; esac
    case "$text" in *'---'*) continue ;; esac          # 表头分隔行
    # 去掉行首/行尾的 `|` 再切分（bash read 会吞掉尾随空字段，直接切会少一列）
    local row="${text#|}"; row="${row%|}"
    local -a cells=()
    IFS='|' read -ra cells <<< "$row"
    local cn=${#cells[@]}
    [ "$cn" -ge 2 ] || continue
    local doccell codecell dtrim
    doccell="${cells[0]}"
    codecell="${cells[$((cn - 1))]}"
    dtrim=$(trim "$doccell")
    [ "$dtrim" = "文档" ] && continue                  # 表头

    if [ -z "$dtrim" ]; then
      printf '  [X] 第 %s 行：文档列为空\n' "$lno"
      bad=$((bad + 1))
      continue
    fi

    # ── 文档列 ──
    case "$dtrim" in
      无*)
        # 显式声明「本模块无设计文档」——把「沉默遗漏」变成「显式声明」
        local reason
        reason=$(printf '%s' "$dtrim" | sed 's/^无[[:space:]]*//; s/[（(]//g; s/[）)]//g')
        reason=$(trim "$reason")
        if [ -z "$reason" ]; then
          printf '  [X] 第 %s 行：显式声明「无」但未给原因（应写成 无（原因：…））\n' "$lno"
          bad=$((bad + 1))
        else
          n_declared=$((n_declared + 1))
        fi
        ;;
      *)
        local lk tgt base
        lk=$(printf '%s' "$dtrim" | grep -oE '\]\([^)]*\)' 2>/dev/null | head -1 || true)
        if [ -n "$lk" ]; then
          tgt="${lk#](}"; tgt="${tgt%)}"; tgt="${tgt%% *}"; tgt="${tgt%%#*}"
        else
          tgt=$(printf '%s' "$dtrim" | tr -d '[:space:]')
        fi
        base="$docdir/$tgt"
        if [ -e "$base" ]; then
          n_doc=$((n_doc + 1))
        else
          printf '  [X] 第 %s 行：文档路径不存在 %s\n' "$lno" "$tgt"
          bad=$((bad + 1))
        fi
        ;;
    esac

    # ── 代码列 ──
    local raw_tok tok last_dir=""
    while IFS= read -r raw_tok; do
      [ -n "$raw_tok" ] || continue
      tok="${raw_tok#\`}"; tok="${tok%\`}"
      tok=$(printf '%s' "$tok" | sed 's/（[^）]*）$//')   # 去掉尾部中文括号描述
      tok=$(trim "$tok")
      [ -n "$tok" ] || continue
      case "$tok" in *' '*) continue ;; esac               # 多词描述，非路径
      case "$tok" in */*|*.py|*.sql|*.yaml|*.yml|*.json) ;; *) continue ;; esac
      CODE_TOKENS+=("$tok")
      if [ -e "$root/$tok" ]; then
        n_code=$((n_code + 1)); last_dir=$(dirname -- "$tok")
      elif [ -n "$last_dir" ] && [ -e "$root/$last_dir/$tok" ]; then
        n_code=$((n_code + 1))                             # 本行简写（相对上一路径）
      else
        printf '  [X] 第 %s 行：代码路径不存在 %s\n' "$lno" "$tok"
        bad=$((bad + 1))
      fi
    done < <(printf '%s' "$codecell" | grep -oE '`[^`]*`' 2>/dev/null || true)
  done <<< "$section"

  # ── 完整性：src/shepherd 顶层包/模块必须登记 ──
  local entry name found t needle
  for entry in "$root"/src/shepherd/*; do
    [ -e "$entry" ] || continue
    name=$(basename -- "$entry")
    case "$name" in __init__.py|__pycache__|.*) continue ;; esac
    n_module=$((n_module + 1))
    found=0
    if [ -d "$entry" ]; then
      # 包登记 = 目录本身出现过，或该目录下任一文件出现在代码列
      needle="/$name/"
      for t in "${CODE_TOKENS[@]}"; do
        case "$t" in "$name/"|*"$needle"|*"$needle"*) found=1; break ;; esac
      done
    else
      needle="/$name"
      for t in "${CODE_TOKENS[@]}"; do
        case "$t" in "$name"|*"$needle") found=1; break ;; esac
      done
    fi
    if [ "$found" -eq 1 ]; then
      n_module_ok=$((n_module_ok + 1))
    else
      printf '  [X] 未登记于映射表: src/shepherd/%s（新增模块必须登记，或在文档列显式声明 无（原因））\n' "$name"
      bad=$((bad + 1))
    fi
  done

  if [ "$bad" -eq 0 ]; then
    printf '  [ok] 文档路径 %d 条可解析 / 代码路径 %d 条存在 / 显式声明「无」%d 条 / src/shepherd 顶层模块 %d/%d 已登记（豁免 %d 行）\n' \
      "$n_doc" "$n_code" "$n_declared" "$n_module_ok" "$n_module" "$waived"
    return 0
  fi
  printf '  [X] 映射一致性问题 %d 处（豁免 %d 行）\n' "$bad" "$waived"
  return 1
}

# ═══ [C] 反向指针可解析（代码 → 文档） ═══════════════════════════════════
POINTER_RE='(Design:|设计参见[:：]|设计见[:：])'
MD_TOKEN_RE='[A-Za-z0-9_./-]+\.md'

mapping_py_tokens() {   # 映射表代码列里的 .py 路径（原样，未解析；跳过「无（原因）」行）
  local root="$1" mf="$root/docs/README.md" start line text doccell row
  [ -f "$mf" ] || return 0
  start=$(grep -n '^## .*代码映射' "$mf" 2>/dev/null | head -1 | cut -d: -f1)
  [ -n "${start:-}" ] || return 0
  # 与 check_mapping 共用同一套表格解析规则（去首尾 `|`、跳过表头/分隔行、跳过「无（原因）」）
  while IFS=$'\t' read -r line text; do
    [ -n "${text:-}" ] || continue
    case "$text" in '|'*) ;; *) continue ;; esac
    case "$text" in *'---'*) continue ;; esac
    row="${text#|}"; row="${row%|}"
    local -a cells=()
    IFS='|' read -ra cells <<< "$row"
    [ "${#cells[@]}" -ge 2 ] || continue
    doccell=$(trim "${cells[0]}")
    [ "$doccell" = "文档" ] && continue
    case "$doccell" in 无*) continue ;; esac
    printf '%s' "${cells[$((${#cells[@]} - 1))]}" | grep -oE '`[^`]*\.py`' | tr -d '`'
  done < <(awk -v s="$start" 'NR > s { if ($0 ~ /^## /) exit; print NR "\t" $0 }' "$mf") \
    | LC_ALL=C sort -u
}

check_pointers() {
  local root="$1" bad=0 ok=0 total=0 legacy=0
  local waived=0
  local legacy_list="" missing_list=""
  local -a files=()
  local f line fnum text tok tgt t
  while IFS= read -r f; do files+=("$f"); done < <(
    find "$root/src" "$root/tests" "$root/scripts" -type f \
      \( -name '*.py' -o -name '*.sh' \) 2>/dev/null | grep -v __pycache__ | LC_ALL=C sort
  )

  for f in "${files[@]}"; do
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      fnum="${line%%:*}"
      text="${line#*:}"
      if printf '%s' "$text" | grep -qE "$IGNORE_RE"; then waived=$((waived + 1)); continue; fi
      while IFS= read -r tok; do
        [ -n "$tok" ] || continue
        case "$tok" in /*) continue ;; esac              # 绝对路径不算指针
        case "$tok" in *://*) continue ;; esac
        case "$tok" in
          */*)
            total=$((total + 1))
            tgt="${tok%%#*}"; tgt="${tgt%% *}"
            if [ -e "$root/$tgt" ]; then
              ok=$((ok + 1))
            else
              printf '  [X] 反向指针不可解析 %s:%s -> %s\n' "${f#"$root"/}" "$fnum" "$tok"
              bad=$((bad + 1))
            fi
            ;;
          *)
            total=$((total + 1)); legacy=$((legacy + 1))
            legacy_list="${legacy_list}      ${f#"$root"/}:${fnum} -> ${tok}"$'\n'
            ;;
        esac
      done < <(printf '%s' "$text" | grep -oE "$MD_TOKEN_RE" 2>/dev/null || true)
    done < <(grep -nE "$POINTER_RE" "$f" 2>/dev/null || true)
  done

  # 映射表已登记 .py 的反向指针覆盖（信息，不阻断）
  local with=0 without=0
  while IFS= read -r t; do
    [ -n "$t" ] || continue
    [ -f "$root/$t" ] || continue
    if grep -qE "$POINTER_RE" "$root/$t" 2>/dev/null; then
      with=$((with + 1))
    else
      without=$((without + 1))
      missing_list="${missing_list}      $t"$'\n'
    fi
  done < <(mapping_py_tokens "$root")

  printf '  [i] 反向指针 %d 条：可解析 %d / 不可解析 %d（豁免 %d 行）\n' "$total" "$ok" "$bad" "$waived"
  if [ "$legacy" -gt 0 ]; then
    printf '  [i] 待迁移的遗留裸引用 %d 条（不含仓库路径；渐进式收敛，本次不阻断）:\n' "$legacy"
    printf '%s' "$legacy_list"
  fi
  printf '  [i] 映射表已登记 .py 反向指针覆盖: %d/%d（待补 %d）\n' "$with" "$((with + without))" "$without"
  if [ "$without" -gt 0 ]; then printf '%s' "$missing_list"; fi

  if [ "$bad" -eq 0 ]; then
    printf '  [ok] 代码反向指针全部可解析\n'
    return 0
  fi
  printf '  [X] 反向指针不可解析 %d 条\n' "$bad"
  return 1
}

# ═══ [D] ADR 记录结构（ID · 唯一 · 序号 · 取代链 · 索引同步） ═══════════════
# 薄壳：规则本体在 scripts/adr.py（纯函数 check_tree + 规则 R1–R12），这里只透传。
# 脚本路径取本脚本自己的目录（不是 $root），这样 fixture 也能跑真脚本。
check_adr_structure() {
  local root="$1"
  local checker="$SCRIPT_DIR/adr.py"
  if [ ! -f "$checker" ]; then
    printf '  [X] 缺少 ADR 检查器: %s\n' "$checker"
    return 1
  fi
  python3 "$checker" check --root "$root"
}

# ═══ 自测 ═══════════════════════════════════════════════════════════════
write_adr() {   # write_adr <dir> <文件名> <ID> <Date> <标题> <Status> [Supersedes] [Superseded by]
  local d="$1" fname="$2" id="$3" date="$4" title="$5" status="$6" sup="${7:-}" sb="${8:-}"
  local ad="$d/docs/adr"
  mkdir -p "$ad"
  {
    printf '# %s: %s\n\n' "$id" "$title"
    printf -- '- **ID**：%s\n- **Date**：%s\n- **Status**：%s\n' "$id" "$date" "$status"
    [ -n "$sup" ] && printf -- '- **Supersedes**：%s\n' "$sup"
    [ -n "$sb" ] && printf -- '- **Superseded by**：%s\n' "$sb"
    printf -- '- **Related**：[网关设计](../design/gateway.md)\n\n'
    printf -- '- **Context**：%s 的背景。\n' "$id"
    printf -- '- **Decision**：%s 的决定。\n' "$id"
    printf -- '- **Consequences**：%s 的后果。\n' "$id"
  } > "$ad/$fname"
}

mk_adr_md() {   # mk_adr_md <dir> — 带索引标记的空 docs/ADR.md（随后用 adr.py index 填块）
  cat > "$1/docs/ADR.md" <<'EOF'
# 架构决策记录（ADR）

## 索引

<!-- ADR-INDEX:START -->
<!-- ADR-INDEX:END -->
EOF
}

adr_index() { python3 "$SCRIPT_DIR/adr.py" index --root "$1" >/dev/null 2>&1 || true; }

mk_fixture() {   # mk_fixture <dir> — 最小一致性仓库（正样本）
  local d="$1"
  mkdir -p "$d/docs/design" "$d/src/shepherd/gateway" "$d/scripts"
  cat > "$d/docs/architecture.md" <<'EOF'
# 架构总览

见 [网关设计](design/gateway.md)。
EOF
  cat > "$d/docs/design/gateway.md" <<'EOF'
# 网关设计

见 [架构总览](../architecture.md)。
EOF
  cat > "$d/CONTRIBUTING.md" <<'EOF'
# 贡献指南

见 [文档索引](docs/README.md)。
EOF
  # 映射表放在文件末尾：fixture 用例可继续追加表格行
  cat > "$d/docs/README.md" <<'EOF'
# 文档

见 [架构总览](architecture.md)。

## 文档 ↔ 代码映射

| 文档 | 对应源码 |
|---|---|
| [architecture.md](architecture.md) | `src/shepherd/` |
| [design/gateway.md](design/gateway.md) | `src/shepherd/gateway/` |
| 无（原因：脚本目录无设计文档） | `scripts/` |
EOF
  printf '' > "$d/src/shepherd/__init__.py"
  cat > "$d/src/shepherd/gateway/core.py" <<'EOF'
"""网关核心。

Design: docs/design/gateway.md
"""
EOF
  # ADR 记录（D 组正样本）：一文件一决策 + 索引块 + 墓碑表
  write_adr "$d" "ADR-A001-gateway-core.md" "ADR-A001" "2026-06-27" "网关核心" "accepted"
  cat > "$d/docs/adr/tombstones.md" <<'EOF'
# ADR 墓碑表（tombstones）

| ID | 退役日期 | 原因 | 替代 |
|---|---|---|---|
EOF
  mk_adr_md "$d"
  adr_index "$d"
}

run_selftest() {
  echo "=== 自测 (check-docs: A 链接 / B 映射完整性 / C 反向指针 / D ADR 结构) ==="
  local SF=0 TMPD
  TMPD=$(mktemp -d 2>/dev/null) || TMPD="/tmp/check-docs-selftest-$$"
  mkdir -p "$TMPD"
  ok()  { printf '  [ok] %s\n' "$1"; }
  bad() { printf '  [X ] %s\n' "$1"; SF=1; }

  # try_check <fixture> <函数> <期望rc> <名称> [期望输出片段]
  try_check() {
    local d="$1" fn="$2" want="$3" label="$4" pat="${5:-}" out rc
    out=$("$fn" "$d" 2>&1); rc=$?
    if [ "$rc" -ne "$want" ]; then
      bad "$label: rc=$rc 期望 $want"
      printf '%s\n' "$out" | sed 's/^/        /'
      return
    fi
    if [ -n "$pat" ] && ! printf '%s' "$out" | grep -qF -- "$pat"; then
      bad "$label: 输出缺少「$pat」"
      printf '%s\n' "$out" | sed 's/^/        /'
      return
    fi
    ok "$label"
  }

  local F="$TMPD/fix" G
  mk_fixture "$F"
  try_check "$F" check_links    0 'A 正样本: 相对链接可解析 -> 放过'
  try_check "$F" check_mapping  0 'B 正样本: 映射完整 + 模块已登记 -> 放过'
  try_check "$F" check_pointers 0 'C 正样本: 反向指针可解析 -> 放过'

  G="$TMPD/a"; mk_fixture "$G"
  printf '\n见 [缺失文档](missing.md)。\n' >> "$G/docs/architecture.md"
  try_check "$G" check_links 1 'A 负样本: 死链 -> 报错' '死链'

  G="$TMPD/b1"; mk_fixture "$G"
  printf '| [design/gateway.md](design/gateway.md) | `src/shepherd/ghost.py` |\n' >> "$G/docs/README.md"
  try_check "$G" check_mapping 1 'B 负样本: 代码路径不存在 -> 报错' '代码路径不存在'

  G="$TMPD/b2"; mk_fixture "$G"
  printf '| [design/ghost.md](design/ghost.md) | `scripts/` |\n' >> "$G/docs/README.md"
  try_check "$G" check_mapping 1 'B 负样本: 文档路径不存在 -> 报错' '文档路径不存在'

  G="$TMPD/b3"; mk_fixture "$G"
  mkdir -p "$G/src/shepherd/unregistered"
  printf '' > "$G/src/shepherd/unregistered/__init__.py"
  try_check "$G" check_mapping 1 'B 负样本: 顶层模块未登记 -> 报错' '未登记于映射表'

  G="$TMPD/b4"; mk_fixture "$G"
  printf '| 无（） | `scripts/` |\n' >> "$G/docs/README.md"
  try_check "$G" check_mapping 1 'B 负样本: 「无」缺原因 -> 报错' '未给原因'

  G="$TMPD/c1"; mk_fixture "$G"
  printf '"""占位。\n\nDesign: docs/design/ghost.md\n"""\n' > "$G/src/shepherd/gateway/extra.py"   # docs-check-ignore
  try_check "$G" check_pointers 1 'C 负样本: 指针路径不存在 -> 报错' '反向指针不可解析'

  G="$TMPD/c2"; mk_fixture "$G"
  printf '"""占位。\n\nDesign: legacy-bare-v1.0.md\n"""\n' > "$G/src/shepherd/gateway/legacy.py"   # docs-check-ignore
  try_check "$G" check_pointers 0 'C 遗留裸引用: 不阻断但列入待迁移' '待迁移'

  # ── D 组（委托 scripts/adr.py check）：3 正样本 + 8 负样本 ──
  try_check "$F" check_adr_structure 0 'D 正样本: 最小合法树 -> 放过' 'ADR 记录 1 条'

  G="$TMPD/d-empty"; mk_fixture "$G"
  rm -rf "$G/docs/adr"
  try_check "$G" check_adr_structure 1 'D 负样本: 目录缺失（未迁移）-> 报错' '尚未迁移'

  G="$TMPD/d-tomb"; mk_fixture "$G"
  write_adr "$G" "ADR-A003-later.md" "ADR-A003" "2026-06-29" "后续条目" "accepted"
  printf '| ADR-A002 | 2026-06-28 | 合并进 A003 | ADR-A003 |\n' >> "$G/docs/adr/tombstones.md"
  adr_index "$G"
  try_check "$G" check_adr_structure 0 'D 正样本: 墓碑补齐空洞 -> 放过'

  G="$TMPD/d-dup"; mk_fixture "$G"
  write_adr "$G" "ADR-A001-dup.md" "ADR-A001" "2026-06-27" "重复号条目" "accepted"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: 重复 ID -> 报错' '重复 ID'

  G="$TMPD/d-mismatch"; mk_fixture "$G"
  sed -i 's/^# ADR-A001:/# ADR-A009:/' "$G/docs/adr/ADR-A001-gateway-core.md"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: ID 三处不一致 -> 报错' '三处不一致'

  G="$TMPD/d-oneway"; mk_fixture "$G"
  write_adr "$G" "ADR-A002-old.md" "ADR-A002" "2026-06-28" "旧条目" "superseded（归档）" "" "ADR-A001"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: Superseded by 单向无互指 -> 报错' '取代链单向'

  G="$TMPD/d-nosb"; mk_fixture "$G"
  write_adr "$G" "ADR-A002-old.md" "ADR-A002" "2026-06-28" "旧条目" "superseded（归档）"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: superseded 缺 Superseded by -> 报错' 'superseded 缺 Superseded by'

  G="$TMPD/d-stale"; mk_fixture "$G"
  sed -i 's/^# ADR-A001: 网关核心$/# ADR-A001: 网关核心（改）/' "$G/docs/adr/ADR-A001-gateway-core.md"
  try_check "$G" check_adr_structure 1 'D 负样本: 索引过期 -> 报错' '索引过期'

  G="$TMPD/d-gap"; mk_fixture "$G"
  write_adr "$G" "ADR-A003-later.md" "ADR-A003" "2026-06-29" "后续条目" "accepted"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: 序号空洞无墓碑 -> 报错' '缺号'

  G="$TMPD/d-shape"; mk_fixture "$G"
  write_adr "$G" "ADR-AA001-bad.md" "ADR-AA001" "2026-06-27" "非法形状" "accepted"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: ID 形状非法 -> 报错' '形状非法'

  G="$TMPD/d-invert"; mk_fixture "$G"
  write_adr "$G" "ADR-A002-old.md" "ADR-A002" "2026-06-20" "更早日期的大号条目" "accepted"
  adr_index "$G"
  try_check "$G" check_adr_structure 1 'D 负样本: 日期倒挂 -> 报错' '日期倒挂'

  rm -rf "$TMPD"
  if [ "$SF" -eq 0 ]; then
    echo "=== 自测通过: A 2/2, B 5/5, C 3/3, D 11/11 ==="
    return 0
  fi
  echo "=== 自测失败: 检查逻辑不达标，禁止用于 CI 判定 ==="
  return 1
}

if [ "$MODE" = "selftest" ]; then
  run_selftest
  exit $?
fi

# ═══ 主流程 ═════════════════════════════════════════════════════════════
ROOT="${1:-.}"
[ -d "$ROOT" ] || { echo "X 目录不存在: $ROOT"; exit 2; }
ROOT=$(cd -- "$ROOT" && pwd)
[ -f "$ROOT/docs/README.md" ] || { echo "X 不是仓库根目录（缺 docs/README.md）: $ROOT"; exit 2; }

echo "=== 文档一致性检查 (check-docs) ==="
echo "仓库: $ROOT"
echo
echo "--- [A] 相对链接零死链 ---"
check_links "$ROOT"; rcA=$?
echo
echo "--- [B] 映射完整性 (docs/README.md 文档 ↔ 代码映射) ---"
check_mapping "$ROOT"; rcB=$?
echo
echo "--- [C] 反向指针可解析 (代码 → 文档) ---"
check_pointers "$ROOT"; rcC=$?
echo
echo "--- [D] ADR 记录结构 (ID · 唯一 · 序号 · 取代链 · 索引同步) ---"
check_adr_structure "$ROOT"; rcD=$?
echo
if [ "$rcA" -ne 0 ] || [ "$rcB" -ne 0 ] || [ "$rcC" -ne 0 ] || [ "$rcD" -ne 0 ]; then
  echo "=== 结论: 文档一致性检查失败 (A=$rcA B=$rcB C=$rcC D=$rcD) ==="
  exit 1
fi
echo "=== 结论: 文档一致性检查通过 ✅ (A 链接 / B 映射 / C 指针 / D ADR 结构 全部达标) ==="
exit 0
