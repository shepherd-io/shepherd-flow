#!/usr/bin/env bash
# install.sh — Shepherd 一键安装（九阶段）
#
# 目标：把「取代码 → 建解释器 → 装依赖 → 建配置骨架 → 建身份 → 生成并安装网关服务
#       → 验收 → 落完成标记」压成一条命令，且**可重复跑**（幂等只补差）。
#
# 设计依据（本层的每一处判断都能在下面的条款里找到出处）：
#   docs/design/configuration.md §7.1 创建 / §7.2 启动（服务定义由生成器产出）
#   / §7.4 路径钉死 / §7.5 启动自检
#
# ── 阶段顺序（九阶段，固定）─────────────────────────────────────────────
#   prerequisites → repository → venv → python-deps → config → profile
#                 → service → verify → complete
#
# ── 三条不可让步的原则 ────────────────────────────────────────────────
#   1) 单一完成路径：收尾（渲染并安装 unit + 落完成标记）是**同一个可单独调用的入口**
#      —— 即 `python -m shepherd.deploy.service_unit finalize`。安装器只调它，
#      不在这里自己拼 unit 文本、也不自己拼标记 JSON。
#   2) 幂等：已存在的检出 / 配置 / profile **不重建**；`shared.env` 已存在**不覆盖**；
#      用户改过的 unit **不覆盖**（要改走生成器的显式 `--force`）。
#   3) 在正确的层失败：配置类错误（profile 不存在 / 解释器没 editable 装本仓 /
#      缺环境文件）**立刻非零退出并说清**，不进退避重试；只有网络类才重试。
#
# ── 安全红线 ──────────────────────────────────────────────────────────
#   · 只写**键名**占位，永不写凭据值；生成的 env 文件权限 600
#   · 绝不出现在既有工作区上丢弃改动的 git 操作（无 clean / stash / restore，
#     也不对既有检出强制切换版本）
#   · 不碰数据：不删 $SHEPHERD_HOME 下任何库 / 记忆 / 会话
#   · 可重定向：HOME / SHEPHERD_HOME / --unit-dir / --dir 全部可重定向
#     （否则无法在隔离环境验证，也无法部署到非 ~ 场景）
#   · 日志 $SHEPHERD_HOME/logs/install.log 落盘后整体过一遍脱敏
#
# 用法 · Usage
#   bash scripts/install.sh                            # 零参数：有终端 ⇒ 进交互向导
#   bash scripts/install.sh --admin --model <模型> [--dir <落点>]          # 管理员实例
#   bash scripts/install.sh --profile <id> --model <模型> [--dir <落点>]   # 普通实例
#
# 选项
#   --dir DIR         安装目录（检出落点；默认 $HOME/.shepherd/shepherd-flow）
#   --profile ID      实例身份（未给时的默认值见下「身份默认值」）
#   --name NAME       显示名（未给时：取到框架默认身份 ⇒ 牧羊人；其余 ⇒ 同 --profile）
#   --model MODEL     默认模型（建身份时必填；--skip-profile 可省）
#   --repo-url URL    仓库来源（默认 $SHEPHERD_REPO_URL；都没有则用本脚本所在检出）
#   --commit SHA      锁定到某个提交（对齐「今天装的和昨天装的行为一致」）
#   --unit-dir DIR    unit 落盘目录（测试用；默认 $HOME/.config/systemd/user）
#   --admin           把该实例建成**管理员**：写 profile.yaml 顶层
#                     `role: platform-admin`（缺才写，已声明一个字不动）。
#                     单元名随之派生为 shepherd-listener.service —— 管理员一眼可辨。
#                     同时它是「框架默认身份」的开关（见下）。与 --skip-profile
#                     互斥（不建身份就无处声明角色）⇒ exit 2。
#   --skip-profile    只装框架，不建身份（同时跳过 service 阶段）
#   --no-enable       不执行 systemctl --user enable --now（只落 unit）
#   --dry-run         只说明会做什么，不落盘
#   -h | --help
#
# 身份默认值 · Identity defaults（**不立第三态**；显式给的一律尊重、绝不覆盖）
#   框架自带一个**默认管理员智能体身份**：profile id `muyangren`、可读名 `牧羊人`
#   —— 单一真源在代码（`src/shepherd/security/roles.py` 的 `DEFAULT_PROFILE_ID`），
#   本脚本的默认值靠行为断言与之钉死（tests/test_install_identity.py）。名字本身
#   不赋权：`role: platform-admin` 仍必须由 --admin 显式声明。
#     · --admin 且未给 --profile ⇒ profile = 框架默认身份的 id
#     · 未给 --name ⇒ 身份取的是框架默认时 name = 牧羊人；其余 ⇒ name = --profile
#     · 不带 --admin 又未给 --profile ⇒ 用法错误 **exit 2** —— 框架默认身份属管理员，
#       普通实例的身份是「这台部署特有」的，必须显式声明（消掉中间的 `default` 态）
#     · --skip-profile 不建身份 ⇒ 上述默认值不适用
#
# 单元名 · Unit name（**由角色派生**，单一真源，不另设参数）
#   role=platform-admin ⇒ shepherd-listener.service；其余 ⇒ shepherd-<profile>.service
#   bash 不自己拼名字 —— 一律向生成器 `service_unit resolve` 取（否则就是第二份真相）。
#
# 零参数范式 · Zero-parameter wizard（D5–D8；对齐 Hermes 的交互取向）
#   什么都不带、且有终端 ⇒ 进**三问向导**（身份 / 模型 / 安装目录），全部回车即用默认值；
#   向导只负责把参数问出来，产出直接喂给同一条九阶段流程 —— 等价于显式
#   `--admin --model … --dir …`，两套入口不分叉。
#     · 交互**读 fd 3**（默认 `exec 3</dev/tty`），**绝不读 stdin** —— `curl … | bash`
#       时 stdin 就是脚本本身。调用方若已显式打开 fd 3（`3< answers.txt`）则只读它，
#       这就是把「整条向导」做成可测试的缝（测试不需要 pty）。
#     · 无 /dev/tty（CI / 容器）⇒ **不失败、不挂起**：跳过向导，随后由「身份默认值」
#       块给出 exit 2 / 或按显式参数继续。
#     · 向导**不收集凭据值**（脚本只写键名，值由人在目标机注入）。
#     · 模型候选取自**框架侧**（供应商配置的 models / 实例配置的默认与 fallback）——
#       bash 里不写死任何模型名；框架未声明候选 ⇒ 手输（框架无模型默认值，不替你猜）。
#
# 凭据门 · Credential gate（D10）
#   装完检测 `shared.env` 里**该 profile 声明的键名**（`profile.yaml` 的
#   `model.api_key_env`，键名从框架问出来、不在 bash 里另抄）是否有值：
#     空 ⇒ 单元照落盘但**不 enable**（否则网关缺 key 反复退避重启），并打印启用命令；
#     非空 ⇒ 照常 enable；显式 `--no-enable` 仍保留为覆盖开关。
#
# 环境变量
#   HOME / SHEPHERD_HOME      路径重定向（SHEPHERD_HOME 默认 $HOME/.shepherd）
#   SHEPHERD_REPO_URL         仓库来源（等价 --repo-url）
#   SHEPHERD_INSTALL_VERBOSE  1 = 不折叠子进程输出（CI / 排障）
#
# 退出码: 0 = 成功; 1 = 安装失败; 2 = 用法/环境错误（含非交互缺 --model、向导输入非法 ——
#         **在任何落盘之前**退出 ⇒ 用法错误一个目录/文件都不产生）
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)"
SCRIPT_REPO="$(cd -- "$SCRIPT_DIR/.." && pwd)"

# ── 默认值 ────────────────────────────────────────────────────────────
INSTALL_DIR=""
# 实例身份：**不设内置默认**（旧默认 `default` 是与框架默认身份 muyangren 不一致的
# 第三态，已消除）。未显式给出时按 --admin 分流，见下方「身份默认值」。
PROFILE=""
NAME=""
MODEL=""
REPO_URL=""
COMMIT=""
UNIT_DIR=""
SKIP_PROFILE=0
ADMIN=0
ENABLE=1
#: 凭据为空导致自动不 enable（D10）—— 与显式 `--no-enable` 分开记，收尾文案才不说谎
ENABLE_SKIPPED=0
DRY_RUN=0
VERBOSE="${SHEPHERD_INSTALL_VERBOSE:-0}"

# 框架默认身份 · Framework default identity —— **不是**本实例专有命名，属框架公开约定：
#   profile id 与 `src/shepherd/security/roles.py` 的 `DEFAULT_PROFILE_ID` 对齐
#   （单一真源在 Python 侧；一致性**不靠人肉同步**，靠 tests/test_install_identity.py
#   的行为断言钉住 —— Python 那侧改默认值，该用例必然跟着炸）；
#   可读名 `牧羊人`（`src/shepherd/flute_target.py` 文档示例里的对端可读名）在 Python
#   侧**无常量**，故不为此新增常量（属另一议题），此处只加注释指回该处。
FRAMEWORK_DEFAULT_PROFILE="muyangren"
FRAMEWORK_DEFAULT_NAME="牧羊人"

# help = 脚本头部那段连续注释（`#` 开头），从第 2 行到第一行非注释为止。
usage() { awk 'NR>1 && /^#/ { sub(/^# ?/, ""); print; next } NR>1 { exit }' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)         INSTALL_DIR="${2:-}"; shift 2 ;;
    --profile)     PROFILE="${2:-}"; shift 2 ;;
    --name)        NAME="${2:-}"; shift 2 ;;
    --model)       MODEL="${2:-}"; shift 2 ;;
    --repo-url)    REPO_URL="${2:-}"; shift 2 ;;
    --commit)      COMMIT="${2:-}"; shift 2 ;;
    --unit-dir)    UNIT_DIR="${2:-}"; shift 2 ;;
    --admin)       ADMIN=1; shift ;;
    --skip-profile) SKIP_PROFILE=1; shift ;;
    --no-enable)   ENABLE=0; shift ;;
    --dry-run)     DRY_RUN=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *) printf '未知参数: %s（-h 看用法）\n' "$1" >&2; exit 2 ;;
  esac
done

# 用法错误（参数组合矛盾）⇒ 立刻 exit 2，不落到任何阶段：
# 管理员是一个**身份**，--skip-profile 又不建身份 ⇒ 没有地方可以声明角色。
if [ "$ADMIN" -eq 1 ] && [ "$SKIP_PROFILE" -eq 1 ]; then
  printf '⛔ --admin 与 --skip-profile 不能同时使用（管理员 = 一个身份；--skip-profile 不建身份）\n' >&2
  printf '   用法错误（exit 2）。\n' >&2
  exit 2
fi

# ── 路径重定向 · Path redirection（向导之前先解析：向导的默认落点要用 HOME）──
HOME="${HOME:-$(cd ~ && pwd)}"
SHEPHERD_HOME="${SHEPHERD_HOME:-$HOME/.shepherd}"
UNIT_DIR="${UNIT_DIR:-$HOME/.config/systemd/user}"
# D9 · 默认落点**单一出处**：向导提示与最终默认都取它（不写第二份字面量）。
# 对齐「代码库放 .shepherd 下」的目标形态（嵌套安全性已核查：仓库在
# SHEPHERD_HOME 内不影响任何阶段 —— 数据/日志/profile 均按显式路径读写）。
DEFAULT_INSTALL_DIR="$HOME/.shepherd/shepherd-flow"

# ══ 零参数交互向导 · Zero-parameter wizard（D5–D8）════════════════════════
# 触发条件：**身份未声明**（既无 --admin 也无 --profile）且非 --skip-profile ——
# 这正是「零参数范式」的场景；显式给了身份的调用不进向导（不把每次调用都变成问答）。
#
# 输入通道（D6）：真去打开 /dev/tty（不判设备节点存在 —— 容器里有节点但 open 报
# ENXIO）；调用方若已显式打开 fd 3（`3< answers.txt`）就**只读 fd 3**。
# **绝不读 stdin** —— `curl … | bash` 时 stdin 就是脚本本身。
has_terminal() { (: </dev/tty) 2>/dev/null; }
fd3_open() { (: <&3) 2>/dev/null; }

wizard_wanted() {
  [ "$SKIP_PROFILE" -eq 0 ] && [ "$ADMIN" -eq 0 ] && [ -z "$PROFILE" ]
}

# 接上一条可读的输入流；接不上 ⇒ 非交互（跳过向导，不失败、不挂起）。
attach_wizard_input() {
  if fd3_open; then return 0; fi          # 调用方显式给的 fd 3 优先（可测试的缝）
  if has_terminal; then exec 3</dev/tty; return 0; fi
  return 1
}

# ask <提示> <默认> —— 从 fd 3 读一行；空行 ⇒ 默认值（回车即用）
ask() {
  local prompt="$1" default="${2:-}" reply=""
  if [ -n "$default" ]; then
    printf '%s [%s]: ' "$prompt" "$default" >&2
  else
    printf '%s: ' "$prompt" >&2
  fi
  IFS= read -r -u 3 reply || reply=""
  printf '%s' "${reply:-$default}"
}

# 模型候选**只从框架侧问**（供应商配置的 models / 实例配置的默认与 fallback）——
# bash 里不写死任何模型名。用框架自己的解释器：优先安装落点里的 venv（重跑时已有），
# 否则本机 python3 + 调用方所在检出（零参数首装时 venv 还没建 ⇒ 那一刻候选通常为空
# ⇒ 直接手输，不造假默认）。
# 输出：第 1 行 = 默认项（可为空），其余行 = 候选。
model_candidates() {
  local py="" probe_venv="${INSTALL_DIR:-$DEFAULT_INSTALL_DIR}/.venv/bin/python"
  if [ -x "$probe_venv" ]; then py="$probe_venv"
  elif command -v python3 >/dev/null 2>&1; then py="python3"; fi
  [ -n "$py" ] || return 0
  PYTHONPATH="$SCRIPT_REPO/src${PYTHONPATH:+:$PYTHONPATH}" "$py" -c '
import sys
try:
    from shepherd.config_loader import load_instance_config
except Exception:
    raise SystemExit(0)
cfg = load_instance_config(sys.argv[1]) or {}
cands: list = []
for _pname, pdata in sorted((cfg.get("providers") or {}).items()):
    for m in ((pdata or {}).get("models") or []):
        if m and m not in cands:
            cands.append(m)
model = cfg.get("model") or {}
for m in (model.get("fallback") or []):
    if m and m not in cands:
        cands.append(m)
default = model.get("default") or ""
if default and default not in cands:
    cands.insert(0, default)
print(default)
for m in cands:
    print(m)
' "$SHEPHERD_HOME" 2>/dev/null || true
}

run_wizard() {
  local pick="" id="" name="" cands="" default_model="" identity_desc=""
  printf '\n🧭 Shepherd 安装向导（回车 = 用默认值；本向导**不收集任何凭据值**）\n' >&2

  # 问 1 · 身份（默认 = 框架默认身份，与 Python 单一真源同源）
  printf '   1) 默认管理员 · %s（platform-admin）【默认】\n' "$FRAMEWORK_DEFAULT_NAME" >&2
  printf '   2) 普通实例（身份是这台部署特有的）\n' >&2
  pick="$(ask '身份 1/2' '1')"
  case "$pick" in
    1)
      ADMIN=1                       # PROFILE 留给「身份默认值」块填框架默认身份
      ;;
    2)
      ADMIN=0
      id="$(ask '  实例 id（小写字母起头，只含小写字母/数字/连字符）' '')"
      case "$id" in
        [a-z]*) ;;
        *) printf '⛔ 实例 id 非法: %s（须以小写字母起头）\n' "$id" >&2; return 2 ;;
      esac
      case "$id" in
        *[!a-z0-9-]*) printf '⛔ 实例 id 非法: %s（只允许小写字母/数字/连字符）\n' "$id" >&2; return 2 ;;
      esac
      PROFILE="$id"
      name="$(ask '  显示名' "$id")"
      NAME="$name"
      ;;
    *)
      printf '⛔ 身份只能选 1 或 2（收到: %s）\n' "$pick" >&2
      return 2
      ;;
  esac

  # 问 2 · 模型（候选来自框架侧；候选为空则必须手输 —— 不造假默认）
  if [ -z "$MODEL" ]; then
    cands="$(model_candidates)"
    default_model="$(printf '%s\n' "$cands" | head -n 1)"
    if [ -n "$default_model" ]; then
      printf '   框架声明的候选模型（默认：%s）:\n' "$default_model" >&2
      printf '%s\n' "$cands" | tail -n +2 | while IFS= read -r _m; do
        [ -n "$_m" ] && printf '     - %s\n' "$_m" >&2
      done
      MODEL="$(ask '  模型名（回车 = 默认，或直接手输）' "$default_model")"
    else
      MODEL="$(ask '  模型名（框架未声明候选，请手输）' '')"
    fi
    if [ -z "$MODEL" ]; then
      printf '⛔ 模型名不能为空：框架无模型默认值，安装器**不替你猜**（用法错误 exit 2）。\n' >&2
      return 2
    fi
  fi

  # 问 3 · 安装目录（默认落点单一出处：DEFAULT_INSTALL_DIR）
  if [ -z "$INSTALL_DIR" ]; then
    INSTALL_DIR="$(ask '安装目录' "$DEFAULT_INSTALL_DIR")"
  fi

  if [ "$ADMIN" -eq 1 ]; then
    identity_desc="platform-admin（$FRAMEWORK_DEFAULT_PROFILE / $FRAMEWORK_DEFAULT_NAME）"
  else
    identity_desc="$PROFILE"
  fi
  printf '🧭 向导结果：身份=%s · 模型=%s · 安装目录=%s\n' "$identity_desc" "$MODEL" "$INSTALL_DIR"
}

if wizard_wanted; then
  # 向导产出的参数直接喂给同一条九阶段流程（D7）——不另开代码路径。
  # 接不上输入流（CI / 容器）⇒ 不进向导：随后由「身份默认值」块明确 exit 2。
  if attach_wizard_input; then
    run_wizard || exit $?
  fi
fi

# ── 身份默认值 · Identity defaults（D1 / D2，同属「用法/环境错 ⇒ exit 2」口径）──
# D1：--admin ⇒ 未显式给的身份取**框架默认身份**（roles.DEFAULT_PROFILE_ID / 牧羊人）。
# D2：不带 --admin 又未给 --profile ⇒ exit 2 —— 消掉与框架默认身份不一致的 `default`
#     第三态；框架默认身份属管理员，普通实例的身份是这台部署特有的，必须显式声明。
# 显式给出的 --profile / --name 一律尊重，**绝不覆盖**（也不在此处改写它们）。
# 注意顺序：本块在所有落盘之前 ⇒ 用法错误时一个目录/文件都不产生。
if [ -z "$PROFILE" ] && [ "$SKIP_PROFILE" -ne 1 ]; then
  if [ "$ADMIN" -eq 1 ]; then
    PROFILE="$FRAMEWORK_DEFAULT_PROFILE"
  else
    printf '⛔ 未指定 --profile：框架默认身份 %s（牧羊人）属管理员\n' "$FRAMEWORK_DEFAULT_PROFILE" >&2
    printf '   —— 要建这个身份请加 --admin；否则显式给出本实例的 --profile <id>\n' >&2
    printf '   （普通实例的身份是「这台部署特有」的，安装器不替你猜）。用法错误（exit 2）。\n' >&2
    exit 2
  fi
fi
if [ -z "$NAME" ] && [ -n "$PROFILE" ]; then
  if [ "$ADMIN" -eq 1 ] && [ "$PROFILE" = "$FRAMEWORK_DEFAULT_PROFILE" ]; then
    NAME="$FRAMEWORK_DEFAULT_NAME"
  else
    NAME="$PROFILE"
  fi
fi

# ── 模型前置检查 · Model pre-flight（D7）─────────────────────────────────
# 建身份必须知道用哪个模型；没有就**说清并 exit 2**（不造假默认）。放在任何落盘之前
# ⇒ 用法错误一个目录/文件都不产生。--dry-run 只印计划、不建身份 ⇒ 不要求 --model。
if [ "$DRY_RUN" -ne 1 ] && [ "$SKIP_PROFILE" -ne 1 ] && [ -z "$MODEL" ]; then
  printf '⛔ 未指定 --model：建身份必须知道默认模型（框架无模型默认值，不替你猜）。\n' >&2
  printf '   非交互环境无法进向导 ⇒ 显式给 --model <模型名>。用法错误（exit 2）。\n' >&2
  exit 2
fi

INSTALL_DIR="${INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
# NAME 的默认值在「身份默认值」块里定（框架默认身份 ⇒ 牧羊人，其余 ⇒ --profile）；
# 这里不再回落 —— 免得多出一份「显示名怎么来的」的真相。
VENV="$INSTALL_DIR/.venv"
VENV_PY="$VENV/bin/python"
LOG="$SHEPHERD_HOME/logs/install.log"

# 交互式把子进程输出**折叠成一行状态**；非终端 / CI 保留完整流（同脚本既能当人类
# 向导、也能当机器接口）。显式 VERBOSE=1 亦保留完整流。
IS_TTY=0
if [ -t 1 ]; then IS_TTY=1; fi
FOLD=0
if [ "$IS_TTY" -eq 1 ] && [ "$VERBOSE" != "1" ]; then FOLD=1; fi

if [ "$DRY_RUN" -ne 1 ]; then
  mkdir -p "$(dirname -- "$LOG")"
  printf '\n=== install.sh 起跑 %s（profile=%s dir=%s）===\n' "$(date -Is)" "$PROFILE" "$INSTALL_DIR" >>"$LOG"
fi

# ── 输出与日志 ────────────────────────────────────────────────────────

step() { printf '\n▶ %s\n' "$1"; }

# --dry-run：只印计划，不改系统（阶段 1 前提检查仍真跑 —— 它本来就只读）。
# 判据：dry-run 跑完，INSTALL_DIR / SHEPHERD_HOME 里不新增任何东西。
dry_skip() { printf '   ℹ️  [dry-run] 将 %s\n' "$1"; }

# run <标签> <命令...>：折叠模式只回一行状态；完整模式逐字流式（并落日志）
run() {
  local label="$1"; shift
  local rc
  if [ "$FOLD" -eq 1 ]; then
    printf '   ⏳ %s … ' "$label"
    "$@" >>"$LOG" 2>&1; rc=$?
    if [ "$rc" -eq 0 ]; then printf '✅\n'; else printf '❌ (rc=%s，详见 %s)\n' "$rc" "$LOG"; fi
  else
    printf '   → %s\n' "$label"
    "$@" 2>&1 | tee -a "$LOG"; rc=${PIPESTATUS[0]}
  fi
  return "$rc"
}

# 网络类重试（**只**用于 clone / fetch）；配置类错误绝不走这里
retry() {
  local n="$1"; shift
  local i=1
  while :; do
    "$@" && return 0
    [ "$i" -ge "$n" ] && return 1
    i=$((i + 1))
    sleep 2
  done
}

# 日志脱敏：值一律抹掉（只保留键名/结构）。落盘后整体过一遍。
redact_log() {
  [ -f "$LOG" ] || return 0
  sed -i -E \
    -e 's/([A-Za-z0-9_]{0,32}(TOKEN|SECRET|PASSWORD|API_KEY|APP_ID)[A-Za-z0-9_]{0,32}[[:space:]]*=[[:space:]]*)[^[:space:]]+/\1***/Ig' \
    -e 's#(https?://)[^/@[:space:]]+:[^/@[:space:]]+@#\1***:***@#g' \
    "$LOG" 2>/dev/null || true
}

# ── 1 prerequisites ───────────────────────────────────────────────────
stage_prerequisites() {
  local -a missing=() degraded=()
  command -v git >/dev/null 2>&1 || missing+=("git（必需）")
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null \
      || missing+=("python3 >= 3.11（当前 $(python3 -V 2>&1)）")
  else
    missing+=("python3 >= 3.11（必需）")
  fi
  command -v systemctl >/dev/null 2>&1 || degraded+=("systemctl —— 无用户级 systemd：服务不会常驻，其余可用")
  command -v loginctl >/dev/null 2>&1 || degraded+=("loginctl —— 无法检查 linger")
  command -v uv >/dev/null 2>&1 || degraded+=("uv —— 将回退 python3 -m venv + pip")

  # 一次列全（对齐仓库校验器「全量收集、一次性展示」的既有取向），不是首错即停
  if [ "${#missing[@]}" -gt 0 ]; then
    printf '⛔ 缺少必需前提（一次列全）：\n' >&2
    local m; for m in "${missing[@]}"; do printf '   - %s\n' "$m" >&2; done
    return 1
  fi
  if [ "${#degraded[@]}" -gt 0 ]; then
    printf '⚠️  降级项（不阻断安装）：\n'
    local d; for d in "${degraded[@]}"; do printf '   - %s\n' "$d"; done
  fi

  # 需要 sudo 的项**显式提示**，不在脚本里静默提权
  if command -v loginctl >/dev/null 2>&1; then
    local linger
    linger="$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || true)"
    if [ "$linger" != "yes" ]; then
      printf '   ⚠️  linger 未开：注销后用户级服务会随之停止。需要时自行执行（本脚本不静默提权）：\n'
      printf '        sudo loginctl enable-linger %s\n' "$(id -un)"
    fi
  fi
  printf '   ✅ 前提检查通过（git / python3 >= 3.11）\n'
}

# ── 2 repository ──────────────────────────────────────────────────────
resolve_repo_url() {
  if [ -n "$REPO_URL" ]; then printf '%s\n' "$REPO_URL"; return 0; fi
  if [ -n "${SHEPHERD_REPO_URL:-}" ]; then printf '%s\n' "$SHEPHERD_REPO_URL"; return 0; fi
  # 本脚本已在某个 git 检出内 ⇒ 用该检出作为来源（本地路径，离线可用）。
  # 参数化：脚本里**不写死**任何仓库地址（地址属部署信息）。
  if git -C "$SCRIPT_REPO" rev-parse --show-toplevel >/dev/null 2>&1; then
    printf '%s\n' "$SCRIPT_REPO"; return 0
  fi
  printf '⛔ 未指定仓库来源：请用 --repo-url 或设 SHEPHERD_REPO_URL（本脚本不在 git 检出内）\n' >&2
  return 1
}

stage_repository() {
  if [ "$DRY_RUN" -eq 1 ]; then dry_skip "取代码到 $INSTALL_DIR（已存在则复用，不重新 clone）"; return 0; fi
  if [ -e "$INSTALL_DIR" ]; then
    if [ ! -d "$INSTALL_DIR/.git" ]; then
      printf '⛔ %s 已存在且不是 git 检出 —— 拒绝覆盖（换个 --dir，或自行处理该目录）\n' "$INSTALL_DIR" >&2
      return 1
    fi
    printf '   ℹ️  复用既有检出（不重新 clone、不动任何本地改动）: %s\n' "$INSTALL_DIR"
    if [ -n "$COMMIT" ]; then
      if ! git -C "$INSTALL_DIR" cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
        run "取回目标提交（网络类，最多重试 3 次）" retry 3 git -C "$INSTALL_DIR" fetch --quiet origin || true
      fi
      if ! git -C "$INSTALL_DIR" cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
        printf '⛔ --commit %s 在既有检出里不存在且取不回来 —— 明确停下（不猜、不退回 HEAD）\n' "$COMMIT" >&2
        return 1
      fi
      if [ "$(git -C "$INSTALL_DIR" rev-parse HEAD)" != "$(git -C "$INSTALL_DIR" rev-parse "${COMMIT}^{commit}")" ]; then
        printf '   ⚠️  既有检出 HEAD 与 --commit 不一致；**不切换**（切换可能丢你的改动），请自行处理\n'
      fi
    fi
    return 0
  fi

  local url
  url="$(resolve_repo_url)" || return 1
  printf '   ℹ️  从 %s 取代码 → %s\n' "$url" "$INSTALL_DIR"
  mkdir -p "$(dirname -- "$INSTALL_DIR")"
  run "git clone" retry 3 git clone --quiet "$url" "$INSTALL_DIR" || return 1
  if [ -n "$COMMIT" ]; then
    # 只对**本次新建的检出**做版本锁定；既有工作区一律不切换
    run "锁定提交 $COMMIT" git -C "$INSTALL_DIR" checkout --detach "$COMMIT" || return 1
  fi
}

# ── 3 venv ────────────────────────────────────────────────────────────
stage_venv() {
  if [ "$DRY_RUN" -eq 1 ]; then dry_skip "在 $VENV 建解释器（uv 优先，回退 python3 -m venv）"; return 0; fi
  if [ -x "$VENV_PY" ]; then
    printf '   ℹ️  复用既有解释器: %s\n' "$VENV_PY"
    return 0
  fi
  if command -v uv >/dev/null 2>&1; then
    if run "uv venv（首选 3.11）" bash -c "cd '$INSTALL_DIR' && uv venv --python 3.11 '$VENV'"; then
      return 0
    fi
    run "uv venv（回退本机 python）" bash -c "cd '$INSTALL_DIR' && uv venv '$VENV'" || return 1
  else
    run "python3 -m venv" python3 -m venv "$VENV" || return 1
  fi
}

# ── 4 python-deps ─────────────────────────────────────────────────────
stage_python_deps() {
  if [ "$DRY_RUN" -eq 1 ]; then dry_skip "按锁文件装依赖，并 editable 装本仓库"; return 0; fi
  if [ -f "$INSTALL_DIR/uv.lock" ] && command -v uv >/dev/null 2>&1; then
    run "uv sync（按 uv.lock）" env UV_PROJECT_ENVIRONMENT="$VENV" bash -c "cd '$INSTALL_DIR' && uv sync --quiet" || return 1
  else
    run "pip install -e ." "$VENV_PY" -m pip install --quiet --editable "$INSTALL_DIR" || return 1
  fi
  # 硬闸：解释器存在 ≠ 装得上本仓库（configuration.md §7.2 点名的静默失败形态）
  if ! "$VENV_PY" -c 'import shepherd' >/dev/null 2>&1; then
    printf '⛔ 解释器里没有本仓库（import shepherd 失败）: %s\n' "$VENV_PY" >&2
    return 1
  fi
  printf '   ✅ 依赖装齐且本仓库可导入（editable）\n'
}

# ── 5 config ──────────────────────────────────────────────────────────
stage_config() {
  if [ "$DRY_RUN" -eq 1 ]; then dry_skip "生成键名骨架（已存在则不覆盖）: $SHEPHERD_HOME/shared.env"; return 0; fi
  local f="$SHEPHERD_HOME/shared.env"
  if [ -e "$f" ]; then
    printf '   ℹ️  %s 已存在 ⇒ 不覆盖（幂等；值是你注入的，脚本永不碰）\n' "$f"
    return 0
  fi
  # 键名从**代码内置 provider 注册表**推导（单一真源），不在这里另抄一份
  local keys
  keys="$("$VENV_PY" -c 'from shepherd.config_loader import DEFAULT_CONFIG as d; print("\n".join(sorted({(p or {}).get("api_key_env", "") for p in (d.get("providers") or {}).values()} - {""})))' 2>/dev/null || true)"
  if [ -z "$keys" ]; then
    keys="SHEPHERD_API_KEY"   # 推导失败时的保守兜底（默认 provider 的键名）
  fi
  (
    umask 077
    {
      printf '# Shepherd 共享环境骨架 · shared env skeleton\n'
      printf '# 只列**键名**：值由部署侧注入，本文件不进仓库、不进日志、权限 600。\n'
      printf '# 键名来源：代码内置 provider 注册表（config_loader.DEFAULT_CONFIG）\n\n'
      while IFS= read -r k; do
        [ -n "$k" ] && printf '%s=\n' "$k"
      done <<<"$keys"
      printf '\n# 默认工作区（未设时由 SHEPHERD_HOME 推导）\nSHEPHERD_WORKSPACE=\n'
    } >"$f"
  )
  chmod 600 "$f"
  printf '   ✅ 已生成键名骨架（**无任何凭据值**）: %s（权限 600）\n' "$f"
}

# ── 6 profile ─────────────────────────────────────────────────────────
stage_profile() {
  if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$SKIP_PROFILE" -eq 1 ]; then
      dry_skip "略过建身份（--skip-profile：只装框架）"
    elif [ "$ADMIN" -eq 1 ]; then
      dry_skip "建身份 $PROFILE（已存在则不重建）+ 声明 role: platform-admin"
    else
      dry_skip "建身份 $PROFILE（已存在则不重建）"
    fi
    return 0
  fi
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    printf '   ℹ️  --skip-profile：只装框架，不建身份\n'
    return 0
  fi
  local pdir="$SHEPHERD_HOME/profiles/$PROFILE"
  if [ -z "$MODEL" ]; then
    printf '⛔ 建身份需要 --model（本脚本不替你猜模型名）\n' >&2
    return 1
  fi
  if [ -d "$pdir" ]; then
    printf '   ℹ️  Profile 已存在 ⇒ 不重建: %s\n' "$PROFILE"
  else
    run "shepherd profile create $PROFILE" \
      "$VENV/bin/shepherd" profile create "$PROFILE" --name "$NAME" --model "$MODEL" \
      --gateway-mode standalone --base-dir "$SHEPHERD_HOME" || return 1
  fi
  # 实例级环境骨架（键名 only）+ 人格骨架 —— 都已存在则不覆盖
  local pf="$pdir/profile.env"
  if [ ! -e "$pf" ]; then
    (
      umask 077
      {
        printf '# Shepherd 实例环境骨架 · per-profile env skeleton\n'
        printf '# 只列**键名**：值由部署侧注入（权限 600，不进仓库、不进日志）。\n\n'
        printf 'FEISHU_APP_ID=\nFEISHU_APP_SECRET=\n'
      } >"$pf"
    )
    chmod 600 "$pf"
    printf '   ✅ 已生成实例环境骨架: %s\n' "$pf"
  fi
  local soul="$pdir/soul.md"
  if [ ! -e "$soul" ]; then
    {
      printf '# %s\n\n' "$NAME"
      printf '> 人格骨架 · 按需补充（本文件由安装器生成，之后归你维护）。\n\n'
      printf -- '- 档案 ID：%s\n' "$PROFILE"
      printf -- '- 角色：待补充\n'
    } >"$soul"
    printf '   ✅ 已生成人格骨架: %s\n' "$soul"
  fi
  # 管理员角色（**只在 --admin 时**，只补不覆盖）：写 profile.yaml 顶层
  # `role: platform-admin`。已声明 role（含 skill-admin 等）⇒ 一个字不动 ——
  # 防一次误跑的 --admin 把人悄悄降级。不带 --admin 时**永不**触碰 role。
  if [ "$ADMIN" -eq 1 ]; then
    local role_out
    role_out="$("$VENV_PY" -m shepherd.deploy.profile_role ensure \
      --profile-yaml "$pdir/profile.yaml" --role platform-admin 2>&1)" || {
      printf '⛔ 无法声明管理员角色: %s\n%s\n' "$pdir/profile.yaml" "$role_out" >&2
      return 1
    }
    printf '   ✅ %s\n' "$role_out"
    printf '%s\n' "$role_out" >>"$LOG"
  fi
  run "shepherd profile validate $PROFILE" \
    "$VENV/bin/shepherd" profile validate "$PROFILE" --base-dir "$SHEPHERD_HOME" || return 1
}

# ── 7 service ─────────────────────────────────────────────────────────
# bash **只调** 生成器，不自己拼 unit 文本（单一真源）
service_unit_call() {
  local action="$1"; shift
  local -a args=(-m shepherd.deploy.service_unit "$action"
    --profile "$PROFILE" --repo "$INSTALL_DIR" --venv "$VENV"
    --home "$HOME" --shepherd-home "$SHEPHERD_HOME"
    --unit-dir "$UNIT_DIR")
  [ "$ENABLE" -eq 1 ] && args+=(--enable)
  [ "$DRY_RUN" -eq 1 ] && args+=(--dry-run)
  args+=("$@")
  "$VENV_PY" "${args[@]}"
}

# 单元名**由生成器按角色派生**（单一真源）—— bash 只取它的输出，不自己拼名字。
# 否则「管理员叫 shepherd-listener」这条规则就又有一份真相。
service_unit_resolve() {
  "$VENV_PY" -m shepherd.deploy.service_unit resolve \
    --profile "$PROFILE" --repo "$INSTALL_DIR" --venv "$VENV" \
    --home "$HOME" --shepherd-home "$SHEPHERD_HOME" --unit-dir "$UNIT_DIR"
}

# ── 凭据门 · Credential gate（D10）─────────────────────────────────────
# 「键名为空 ⇒ 不 enable」：否则 enable 后网关会因缺 key 反复退避重启（"装了却起不来"）。
# 键名**从 profile 配置取**（profile.yaml 的 model.api_key_env —— 框架单一真源，
# 不在 bash 里另抄一份）；值只从安装器自己生成的 shared.env 读（脚本永不写值）。
credential_key() {
  local k=""
  k="$("$VENV_PY" -c '
import sys
try:
    from shepherd.config_loader import load_profile_config
    cfg = load_profile_config(sys.argv[1], sys.argv[2])
    print(((cfg.get("model") or {}).get("api_key_env") or ""))
except Exception:
    print("")
' "$PROFILE" "$SHEPHERD_HOME" 2>/dev/null || true)"
  # 回退 = 运行期兜底键名（与 profile create 写入的引用同源；见 profile_cli/profile.py）
  printf '%s' "${k:-SHEPHERD_API_KEY}"
}

# 从 env 骨架里取值：只认 `KEY=值` 形态（脚本自己生成的就是这个形态）。
# 空 / 键不存在 / 文件不存在 ⇒ 空输出（调用方据此判「未填」）。
env_value_of() {
  local f="$1" k="$2"
  [ -f "$f" ] || return 0
  awk -v k="$k" -F= '
    $1 == k { sub(/^[^=]*=[[:space:]]*/, ""); sub(/[[:space:]\r]+$/, ""); print; exit }
  ' "$f"
}

stage_service() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "渲染并安装网关 unit（单元名按 profile 角色派生）→ $UNIT_DIR"
    return 0
  fi
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    printf '   ℹ️  --skip-profile：跳过 service 阶段（没有身份就没有网关服务）\n'
    return 0
  fi
  # D10 · 凭据为空 ⇒ 自动不 enable（替代人肉 --no-enable）：单元照落盘，
  # 但先别让它常驻 —— 网关缺 key 只会反复退避重启。显式 --no-enable 仍照常生效。
  if [ "$ENABLE" -eq 1 ]; then
    local ckey cval
    ckey="$(credential_key)"
    cval="$(env_value_of "$SHEPHERD_HOME/shared.env" "$ckey")"
    if [ -z "$cval" ]; then
      ENABLE=0
      ENABLE_SKIPPED=1
      printf '   ⚠️  %s 尚无值（%s/shared.env）⇒ **本次不 enable**：先填值再启用，\n' "$ckey" "$SHEPHERD_HOME"
      printf '       免得网关因缺 key 反复退避重启。\n'
      printf '       填完值后：systemctl --user enable --now %s\n' \
        "$(basename -- "$(service_unit_resolve 2>/dev/null)")"
    fi
  fi
  if [ "$ENABLE" -eq 1 ]; then
    run "渲染并安装网关 unit（+ enable --now）" service_unit_call install || return 1
  else
    run "渲染并安装网关 unit" service_unit_call install || return 1
  fi
}

# ── 8 verify ──────────────────────────────────────────────────────────
stage_verify() {
  if [ "$DRY_RUN" -eq 1 ]; then dry_skip "验收（profile validate + unit 静态校验）"; return 0; fi
  # 解释器硬闸（每阶段反复确认这一条，因为它是「看起来装上了、其实跑不起来」的来源）
  "$VENV_PY" -c 'import shepherd' >/dev/null 2>&1 || { printf '⛔ 解释器不能 import shepherd\n' >&2; return 1; }
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    printf '   ✅ 框架解释器就绪（未建身份，跳过实例验收）\n'
    return 0
  fi
  run "shepherd profile validate $PROFILE" \
    "$VENV/bin/shepherd" profile validate "$PROFILE" --base-dir "$SHEPHERD_HOME" || return 1

  local unit
  unit="$(service_unit_resolve)" || return 1
  if [ ! -f "$unit" ]; then
    printf '⛔ unit 未生成: %s\n' "$unit" >&2
    return 1
  fi
  if command -v systemd-analyze >/dev/null 2>&1; then
    local bad
    bad="$(systemd-analyze verify "$unit" 2>&1 | grep -F "$unit" || true)"
    if [ -n "$bad" ]; then
      printf '⛔ unit 静态校验不通过:\n%s\n' "$bad" >&2
      return 1
    fi
    printf '   ✅ unit 静态校验通过（systemd-analyze verify 无本单元告警）\n'
  else
    printf '   ⚠️  无 systemd-analyze ⇒ 跳过 unit 静态校验\n'
  fi
  # 起服务与「WS connected」属真机验收（需在场），**不在**本阶段做：安装器不碰运行态
}

# ── 9 complete ────────────────────────────────────────────────────────
stage_complete() {
  if [ "$DRY_RUN" -eq 1 ]; then dry_skip "落完成标记: $SHEPHERD_HOME/.shepherd-bootstrap-complete"; return 0; fi
  # 收尾 = 调用生成器的 finalize（渲染并安装 unit + 落完成标记，同一个入口）
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    run "落完成标记（只装框架、未建身份）" service_unit_call mark || return 1
  else
    # 与将来的 update 复用同一段收尾：刚落完的末态 = 刚升级完的末态
    run "收尾（安装 unit + 落完成标记）" service_unit_call finalize || return 1
  fi
  # 单元名由生成器派生（单一真源）—— 提示语里的名字也取它，不另拼一份。
  # 只装框架（--skip-profile）没有身份、也没有单元 ⇒ 走一段不误导的收尾文案
  # （否则会打印出空 profile 的路径与一个并不存在的单元名）。
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    printf '\n✅ 安装完成（只装框架，未建身份）· %s\n' "$INSTALL_DIR"
    printf '   下一步：填凭据（值由你注入；脚本只写键名）\n'
    printf '     - %s/shared.env\n' "$SHEPHERD_HOME"
    printf '   重跑本脚本 = 幂等补差。\n'
    return 0
  fi
  local unit_name
  unit_name="$(basename -- "$(service_unit_resolve)")" || return 1
  printf '\n✅ 安装完成 · %s\n' "$INSTALL_DIR"
  if [ "$ENABLE_SKIPPED" -eq 1 ]; then
    printf '   注意：本次**未 enable**（凭据为空）—— 填完值再启用，见下面第 2 步。\n'
  fi
  printf '   下一步：\n'
  printf '     1) 填凭据（值由你注入；脚本只写键名）:\n'
  printf '          %s/shared.env\n' "$SHEPHERD_HOME"
  printf '          %s/profiles/%s/profile.env\n' "$SHEPHERD_HOME" "$PROFILE"
  if [ "$ENABLE_SKIPPED" -eq 1 ]; then
    printf '     2) 启用服务（本次未 enable：凭据还是空的）:\n'
    printf '          systemctl --user enable --now %s\n' "$unit_name"
  elif [ "$ENABLE" -eq 0 ]; then
    printf '     2) 启用服务（本次未 enable：--no-enable）:\n'
    printf '          systemctl --user enable --now %s\n' "$unit_name"
  else
    printf '     2) 服务已 enable（--now 已拉起）: systemctl --user status %s\n' "$unit_name"
  fi
  printf '     3) 真机验收（看到 WS connected ⇒ 网关已就绪，不是「进程起来了」）:\n'
  printf '          systemctl --user is-active %s\n' "$unit_name"
  printf '          journalctl --user -u %s -n 50 --no-pager\n' "$unit_name"
  printf '     重跑本脚本 = 幂等补差（不重建 profile / 不覆盖已改 unit）\n'
}

# ── 主流程 ────────────────────────────────────────────────────────────
main() {
  printf '🐑 Shepherd 一键安装 · profile=%s · dir=%s · unit-dir=%s%s\n' \
    "${PROFILE:-—}" "$INSTALL_DIR" "$UNIT_DIR" "$([ "$DRY_RUN" -eq 1 ] && printf ' · DRY-RUN')"

  step "1/9 prerequisites";  stage_prerequisites  || return 1
  step "2/9 repository";     stage_repository     || return 1
  step "3/9 venv";           stage_venv           || return 1
  step "4/9 python-deps";    stage_python_deps    || return 1
  step "5/9 config";         stage_config         || return 1
  step "6/9 profile";        stage_profile        || return 1
  step "7/9 service";        stage_service        || return 1
  step "8/9 verify";         stage_verify         || return 1
  step "9/9 complete";       stage_complete       || return 1
}

rc=0
main || rc=$?
redact_log
if [ "$rc" -ne 0 ]; then
  printf '\n❌ 安装失败（阶段 1-9 见上；日志已脱敏: %s）\n' "$LOG" >&2
  exit "$rc"
fi
exit 0
