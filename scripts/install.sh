#!/usr/bin/env bash
# install.sh — Shepherd 一键安装（九阶段）
#
# 一条命令把「取代码 → 建解释器 → 装依赖 → 建配置骨架 → 建身份 → 生成并安装网关服务
# → 验收 → 落完成标记」压成一条命令，且**可重复跑**（幂等只补差）。
# 九阶段顺序（固定）：
#   prerequisites → repository → venv → python-deps → config → profile → service → verify → complete
# 零参数 + 有终端 ⇒ 进交互向导：**先问安装目录**（九阶段之前），身份 / 模型在 config 之后问。
# 完整用法（选项 / 身份默认值 / 子命令 / 安全红线 / 自取工具链 …）在文件末段的
# `# >>> HELP` 注释块里；`-h | --help` 由 `usage()` 按起止标记抽取并逐字打印。
#
# 为什么头要短：`curl … | bash` 是**边下载边执行** —— 头越长，首屏空白越久。
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)"
SCRIPT_REPO="$(cd -- "$SCRIPT_DIR/.." && pwd)"

# ── 安装语言 · Installer language ─────────────────────────────────────
INSTALL_LANG="${SHEPHERD_INSTALL_LANG:-}"
INSTALL_LANG_EXPLICIT=0
[ -n "$INSTALL_LANG" ] && INSTALL_LANG_EXPLICIT=1

# ── 默认值 ────────────────────────────────────────────────────────────
INSTALL_DIR=""
# 实例身份：**不设内置默认**（旧默认 `default` 是与框架默认身份 muyangren 不一致的第三态，
# 已消除）。未显式给出时按 --admin 分流，见下方「身份默认值」。
PROFILE=""
NAME=""
MODEL=""
REPO_URL=""
COMMIT=""
UNIT_DIR=""
#: doctor 的源仓库显式落点（`--repo`）：部署拷贝按**同名**仓库比对（见 D8）
REPO_REF=""
SKIP_PROFILE=0
ADMIN=0
ENABLE=1
#: 子命令 doctor（D11）：与安装流程**平行**的一条只读路径（见下方 doctor 段）
DOCTOR=0
#: `doctor --deps`：只跑**运行期依赖闭包**这一层（A10 / A11 / A11b）的收口视图 ——
#: 「装完 / 卸包 / 升级后，依赖到底齐不齐」的可执行验证入口（issue #16 问题 3）。
#: 它不是独立子命令：必须配合 `doctor`（单独给 ⇒ 用法错误 exit 2，绝不悄悄开装）。
DOCTOR_DEPS_ONLY=0
#: 子命令 bundle（内置运行时的**单独探查入口**：解析 + 校验 + 解包自证，不装）
BUNDLE_PROBE=0
#: 内置运行时 bundle 的来源（`--bundle` / `SHEPHERD_BUNDLE`；空 ⇒ 按解析顺序继续往下找）
BUNDLE_PATH=""
#: bundle 的期望摘要（`--bundle-sha256` / `SHEPHERD_BUNDLE_SHA256`；空 ⇒ 用同目录 .sha256
#: 边车文件，仍没有则只记录实得摘要 —— 本地开发产物没有 pin 是常态）
BUNDLE_SHA256=""
#: --profile 是否由调用方显式给出（doctor 的身份默认值要如实说明来源）
PROFILE_GIVEN=0
#: 零参数向导：输入流是否已接上（1 = 接上了 ⇒ 「身份 / 模型」两问留到 config 之后；
#: 0 = 接不上 ⇒ 非交互路径就地收口）。见「零参数交互向导」段与 main 主流程。
WIZARD_PENDING=0
#: enable 前置预检未过导致自动不 enable（D10 演化）—— 与显式 `--no-enable` 分开记
ENABLE_SKIPPED=0
DRY_RUN=0
VERBOSE="${SHEPHERD_INSTALL_VERBOSE:-0}"
#: 子命令 flute（可选组件的单独委派入口）：与安装流程**平行的另一条路径（见 flute 段）
FLUTE_ONLY=0
#: 牧笛（可选组件）的委派决定："" = 未决定（收尾时问）; "yes" / "no" = 开关直答。
#: 开关与向导作答**写同一个变量** —— 「不成两套逻辑」就靠这一点。
FLUTE_MODE=""
#: 开关出现的次数（>1 ⇒ --with-flute 与 --skip-flute 同时给 = 用法错误 exit 2）
FLUTE_FLAGS=0
#: CLI 入口建链开关：`--no-link` ⇒ 0（**只跳过建链**，其余九阶段照旧）。见「CLI 入口」段。
LINK=1
#: 子命令 link（CLI 入口的**单独建链入口**，与收尾那条路径同一份实现）
LINK_ONLY=0
#: 身份与落点守卫的**显式放行**开关：`--allow-foreign-home` ⇒ 1（`$HOME` 与登录 home
#: 不一致时静默继续；root 身份也不再拒绝）。见「身份与落点守卫」段。
ALLOW_FOREIGN_HOME=0
#: 身份物料（装一次问清）：handle 后缀 + 注册口令（🔴 密钥：不进日志 / 不回显）+ `--force`。
#: 取值 / 落盘 / 校验见「本机 handle 后缀」段。
HANDLE_SUFFIX=""; HANDLE_SUFFIX_SRC=""; HANDLE_SUFFIX_GIVEN=0
INVITE_TOKEN=""; INVITE_TOKEN_GIVEN=0; FORCE_IDENTITY=0
#: 子命令 extensions（实例扩展：壳 / 垂类）—— 早段只识别，解析见 `extensions_parse_args`。
EXTENSIONS_ONLY=0
EXT_ARGS=()

# 框架默认身份 · Framework default identity —— 属框架公开约定（非本实例专有命名）：
# profile id 与 `src/shepherd/security/roles.py` 的 `DEFAULT_PROFILE_ID` 对齐（单一真源在
# Python 侧，一致性靠 tests/test_install_identity.py 的行为断言钉住）；可读名 `牧羊人`
# 在 Python 侧无常量（见 `src/shepherd/flute_target.py` 示例），故不为此新增常量。
FRAMEWORK_DEFAULT_PROFILE="muyangren"
FRAMEWORK_DEFAULT_NAME="牧羊人"

# 可选组件 · 牧笛引导件地址（常量默认 + `SHEPHERD_FLUTE_INSTALL_URL` 覆盖）：单一真源 ——
# 打印的「可重试命令」/ 执行 / doctor 修复提示都从 `flute_install_url()` 取，不另抄字面量。
# 可覆盖是为两仓各自上线：未上线期间 / 内网 / 测试都要能打桩（`file://…/stub.sh`）。
FLUTE_INSTALL_URL_DEFAULT="https://shepherd-flow.io/flute/install.sh"

# 自取工具链的 pin · Toolchain pins —— 单一真源：uv 版本 / URL / SHA256 与 Python 的 pin
# 只在这里出现一次（第二份真相 = 换版本时漏改一处）。放**默认值段**而非工具链段：doctor
# 早于工具链段就要报 pin 版本（`A2` / `A5` 结论行带版本号），且 SHA256 是现取真值（非估计）。
UV_PIN_VERSION="0.12.3"

# help = 文件末段 `# >>> HELP` / `# <<< HELP` 之间的注释块（`--help` 正文的**单一出处**）。
# 为什么不从头注释抽：头必须**短**（见脚本头「为什么头要短」），而 `--help` 正文很长
# ⇒ 正文放到文件末段，头只留摘要；抽取按标记 ⇒ 正文放哪里都不影响「首屏多黑」，
# `--help` 输出仍逐字不变（golden diff 为空）。
lang_is_en() { [ "${INSTALL_LANG:-en}" = "en" ]; }

lang_validate() {
  case "${INSTALL_LANG:-}" in
    '')
      if [ "${INSTALL_LANG_EXPLICIT:-0}" -eq 1 ]; then
        printf 'Invalid --lang value: (empty) (expected zh or en)\n' >&2
        exit 2
      fi
      return 0
      ;;
    zh|en) return 0 ;;
    *) printf 'Invalid --lang value: %s (expected zh or en)\n' "$INSTALL_LANG" >&2; exit 2 ;;
  esac
}


usage() {
  if lang_is_en; then
    awk '/^# >>> HELP-EN$/ { on = 1; next } /^# <<< HELP-EN$/ { exit } on { sub(/^# ?/, ""); print }' "$0"
    return 0
  fi
  awk '/^# >>> HELP$/ { on = 1; next } /^# <<< HELP$/ { exit } on { sub(/^# ?/, ""); print }' "$0"
}

# 原始参数快照（**参数解析之前**）：守卫 / doctor 的「以正确身份重跑」提示按它重建一条
# **可复制**的命令（`replay_install_cmd`）—— 提示里既有人话，也有一行能直接敲的命令。
ORIG_ARGS=("$@")

# ── 子命令 extensions：这里只**原样收走**整段参数（`extensions_parse_args` 再解析）──
# 为什么不在最前面全解：`curl … | bash` 边下边跑，首屏提问前每行都是黑屏
# （tests/test_install_wizard.py 钉字节预算）；通用循环届时看到空参数表。

while [ $# -gt 0 ]; do
  case "$1" in
    extensions)    EXTENSIONS_ONLY=1; shift; EXT_ARGS=("$@"); break ;;
    optional)      OPTIONAL_ONLY=1; shift ;;
    doctor)        DOCTOR=1; shift ;;
    --deps)        DOCTOR_DEPS_ONLY=1; shift ;;
    bundle)        BUNDLE_PROBE=1; shift ;;
    flute)         FLUTE_ONLY=1; shift ;;
    link)          LINK_ONLY=1; shift ;;
    --dir)         INSTALL_DIR="${2:-}"; shift 2 ;;
    --bundle)      BUNDLE_PATH="${2:-}"; shift 2 ;;
    --bundle-sha256) BUNDLE_SHA256="${2:-}"; shift 2 ;;
    --profile)     PROFILE="${2:-}"; PROFILE_GIVEN=1; shift 2 ;;
    --name)        NAME="${2:-}"; shift 2 ;;
    --model)       MODEL="${2:-}"; shift 2 ;;
    --repo-url)    REPO_URL="${2:-}"; shift 2 ;;
    --commit)      COMMIT="${2:-}"; shift 2 ;;
    --unit-dir)    UNIT_DIR="${2:-}"; shift 2 ;;
    --repo)        REPO_REF="${2:-}"; shift 2 ;;
    --admin)       ADMIN=1; shift ;;
    --skip-profile) SKIP_PROFILE=1; shift ;;
    --with-flute)  FLUTE_MODE=yes; FLUTE_FLAGS=$((FLUTE_FLAGS + 1)); shift ;;
    --skip-flute)  FLUTE_MODE=no;  FLUTE_FLAGS=$((FLUTE_FLAGS + 1)); shift ;;
    --optional)    OPTIONAL_SELECTION="${2:-}"; OPTIONAL_GIVEN=1; shift 2 ;;
    --update)      UPDATE_MODE="${2:-}"; shift 2 ;;
    --ext-version) EXT_VERSION_MODE="${2:-}"; shift 2 ;;
    --no-enable)   ENABLE=0; shift ;;
    --no-link)     LINK=0; shift ;;
    --allow-foreign-home) ALLOW_FOREIGN_HOME=1; shift ;;
    --handle-suffix) HANDLE_SUFFIX="${2:-}"; HANDLE_SUFFIX_GIVEN=1; HANDLE_SUFFIX_SRC="--handle-suffix"; shift 2 ;;
    --invite-token) INVITE_TOKEN="${2:-}"; INVITE_TOKEN_GIVEN=1; shift 2 ;;
    --force)       FORCE_IDENTITY=1; shift ;;
    --dry-run)     DRY_RUN=1; shift ;;
    --lang)        [ $# -ge 2 ] || { printf 'Invalid --lang value: (missing) (expected zh or en)\n' >&2; exit 2; }; INSTALL_LANG="$2"; INSTALL_LANG_EXPLICIT=1; shift 2 ;;
    --lang=*)      INSTALL_LANG="${1#--lang=}"; INSTALL_LANG_EXPLICIT=1; shift ;;
    -h|--help)     lang_validate; usage; exit 0 ;;
    *) printf '未知参数: %s（-h 看用法）\n' "$1" >&2; exit 2 ;;
  esac
done
lang_validate
[ -z "$INSTALL_LANG" ] && INSTALL_LANG="en"
# 委派牧笛时把语言选择传下去；显式设置的 FLUTE_INSTALL_LANG 优先。
# 注意：向导会在此之后改 INSTALL_LANG，所以本函数在向导结束后还要再调一次。
export_install_lang() {
  export SHEPHERD_INSTALL_LANG="$INSTALL_LANG"
  export FLUTE_INSTALL_LANG="${FLUTE_INSTALL_LANG:-$INSTALL_LANG}"
}
export_install_lang

# ── 首屏 banner · First-screen banner ─────────────────────────────────
if [ "$INSTALL_LANG" = "en" ]; then
  printf '🐑 Shepherd installer · loading install script (next: install directory)…\n' >&2
else
  printf '🐑 Shepherd 安装器 · 正在读取安装脚本（随后会先问安装目录）…\n' >&2
fi

# 用法错误（参数组合矛盾）⇒ 立刻 exit 2，不落到任何阶段：
# 管理员是一个**身份**，--skip-profile 又不建身份 ⇒ 没有地方可以声明角色。
if [ "$ADMIN" -eq 1 ] && [ "$SKIP_PROFILE" -eq 1 ]; then
  printf '⛔ --admin 与 --skip-profile 不能同时使用（管理员 = 一个身份；--skip-profile 不建身份）\n' >&2
  printf '   用法错误（exit 2）。\n' >&2
  exit 2
fi

# 同一个决定的两端同时给 ⇒ 谁赢都是猜 ⇒ 用法错误（不静默取后者）
if [ "$FLUTE_FLAGS" -gt 1 ]; then
  printf '⛔ --with-flute 与 --skip-flute 互斥（它们是对同一个问题「是否安装牧笛」的两种回答）\n' >&2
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

# ══ 身份与落点守卫 · Identity ↔ landing guard ════════════════════════════════
# 为什么有它：本安装器是**用户级**（免 sudo）—— 落点全从 `$HOME` 推、单元进
# `systemctl --user`；`sudo` 或 CI 改 HOME 会让它**静默**装到别处。判据以登录 home
# （passwd 口径）为参照；判不出 ⇒ 不猜不告警。设计见 `--help` 与该守卫段。

# 登录 home（passwd 口径）：getent passwd 为主，取不到退 `~user` 展开；判不出 ⇒ 空输出。
login_home() {  # <user>
  local _u="${1:-}" _h="" _s=""
  [ -n "$_u" ] || return 0
  if command -v getent >/dev/null 2>&1; then
    _h="$(getent passwd "$_u" 2>/dev/null | awk -F: 'NR == 1 { print $6 }')"
  fi
  if [ -z "$_h" ]; then
    # 兜底 = `~user` 展开；名字先**只留安全字符**再进 eval（假 `id` 可接管 PATH ⇒ 不信任其内容）。
    _s="$(printf '%s' "$_u" | tr -cd 'A-Za-z0-9._-')"
    if [ -n "$_s" ]; then
      _h="$(eval "printf '%s' ~$_s" 2>/dev/null || true)"
      case "$_h" in "~"*) _h="" ;; esac
    fi
  fi
  printf '%s' "$_h"
}

# root 身份：用 `id -u`（**不**用 `$EUID` —— 走 PATH 可被假 `id` 接管，同 doctor 的假
# `systemctl` 手法 ⇒ 这一分支可离线验收）。
is_root_identity() {
  [ "$(id -u 2>/dev/null || printf '')" = "0" ]
}

# 身份 ↔ 落点状态（守卫与 doctor **同源**的唯一判据；只读、不落盘、不外传）：
#   allow 显式放行（--allow-foreign-home）/ root root 身份 / unknown 判不出登录 home
#   match `$HOME` 与登录 home 一致 / foreign 不一致
identity_landing_state() {
  if [ "$ALLOW_FOREIGN_HOME" -eq 1 ]; then printf 'allow'; return 0; fi
  if is_root_identity; then printf 'root'; return 0; fi
  local _me="" _lh=""
  _me="$(id -un 2>/dev/null || printf '')"
  [ -n "$_me" ] || { printf 'unknown'; return 0; }
  _lh="$(login_home "$_me")"
  [ -n "$_lh" ] || { printf 'unknown'; return 0; }
  if [ "${HOME%/}" = "${_lh%/}" ]; then printf 'match'; else printf 'foreign'; fi
}

# 本安装器的路径（提示语要能被复制重跑）。`curl … | bash` 时 `$0` 是 `bash`、不可用
# ⇒ 退回用法头里那条文档化写法。
installer_self() {
  if [ -f "${0:-}" ]; then printf '%s' "$0"; else printf 'scripts/install.sh'; fi
}

# 重建「照原样重跑」的**可复制**命令行：前缀词（`sudo -u <u> -H` / `env HOME=<x>`）+
# 安装器 + 本次原始参数（ORIG_ARGS），无尾随换行；🔴 密钥类参数（`--invite-token`）在这里
# 打码 —— 提示语会进屏幕、也可能被复制进 issue / 日志。
replay_install_cmd() {  # [前缀词…]
  local _pre="" _a="" _i=0 _skip=0
  local -a _orig=(${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"})
  while [ $# -gt 0 ]; do _pre+="$1 "; shift; done
  printf '%s' "$_pre"
  printf 'bash %q' "$(installer_self)"
  while [ "$_i" -lt "${#_orig[@]}" ]; do
    _a="${_orig[_i]}"
    if [ "$_skip" -eq 1 ]; then _skip=0; _i=$((_i + 1)); continue; fi
    case "$_a" in
      --invite-token) printf ' %s %s' "--invite-token" "***"; _skip=1 ;;
      --invite-token=*) printf ' %s' "--invite-token=***" ;;
      *) printf ' %q' "$_a" ;;
    esac
    _i=$((_i + 1))
  done
}

# 守卫：**任何落盘之前**调用一次（返回 0 = 继续，2 = 拒绝）。落点语义**不因它而变**
# （仍按 `$HOME`）—— 它只负责把错位显式说出来，并拦下 root 这条必然错位的路。
identity_landing_guard() {
  local _st="" _me="" _lh="" _cmd=""
  _st="$(identity_landing_state)"
  case "$_st" in
    allow|match|unknown) return 0 ;;
    root)
      # 拒绝而非「告警后继续」：以 root 跑**必然**错位（服务挂到 root 的用户管理器），
      # 而用户级安装器本就免 sudo ⇒ 继续下去只会静默提权。两条出路都印出来。
      if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
        _cmd="sudo -u ${SUDO_USER} -H"
      else
        _cmd="sudo -u <登录用户> -H"
      fi
      printf '\n⛔ 身份与落点不一致：本安装器正以 root 身份运行（id -u = 0）。\n' >&2
      printf '   本安装器是**用户级**设计（免 sudo）：落点全部从 $HOME 推，单元进 `systemctl --user`\n' >&2
      printf '   的用户管理器。以 root 跑会静默落到 /root/.shepherd 与 /root/.config/systemd/user\n' >&2
      printf '   —— 服务属于 root 的用户管理器：登录用户侧 `systemctl --user` 看不到它，且 root 的\n' >&2
      printf '   用户管理器通常没开 linger ⇒ 注销即停。为免静默提权，这里**拒绝**（零落盘，exit 2）。\n' >&2
      printf '   以登录用户重跑（-H 让 HOME 指向该用户的登录 home）:\n' >&2
      printf '     %s\n' "$(replay_install_cmd "$_cmd")" >&2
      printf '   确实要在 root / 容器内装到这里（CI）:\n' >&2
      printf '     %s --allow-foreign-home\n' "$(replay_install_cmd)" >&2
      return 2
      ;;
    foreign)
      # 告警后**继续**：默认语义不变（落点仍按 `$HOME`，不自动改写）—— 只把后果说清，
      # 并给出「以登录身份重跑」那一行；CI / 容器要的就是现状 ⇒ 用开关静默。
      _me="$(id -un 2>/dev/null || printf '')"
      _lh="$(login_home "$_me")"
      printf '\n⚠️  身份与落点不一致：$HOME 与登录 home 不同 ⇒ 落点会跟着 $HOME 走。\n' >&2
      printf '     $HOME     : %s\n' "$HOME" >&2
      printf '     登录 home : %s（用户 %s）\n' "$_lh" "$_me" >&2
      printf '     ⇒ 默认行为不变（落点仍按 $HOME，不自动改写）:\n' >&2
      printf '         数据 : %s\n' "$SHEPHERD_HOME" >&2
      printf '         单元 : %s\n' "$UNIT_DIR" >&2
      printf '     后果：服务属于 `$HOME` 这个身份的用户管理器；登录用户侧 `systemctl --user`\n' >&2
      printf '           看不到它（该身份通常也没开 linger ⇒ 注销即停）。\n' >&2
      printf '     若这不是你要的，用登录身份重跑（让 HOME 指向登录 home）:\n' >&2
      printf '          %s\n' "$(replay_install_cmd "env HOME=$(printf '%q' "$_lh")")" >&2
      printf '     CI / 容器 / 确实要装到别处 ⇒ 加 `--allow-foreign-home` 静默放行。\n' >&2
      return 0
      ;;
  esac
  return 0
}

# ── 守卫调用点（**任何落盘之前**；root 不该先答完问再被拒）──────────────────
# 子命令（doctor / flute / link 等平行入口）显式排除：以前靠「分派块在守卫之前」保证。
if [ "$DOCTOR" -eq 0 ] && [ "$DOCTOR_DEPS_ONLY" -eq 0 ] && [ "$FLUTE_ONLY" -eq 0 ] && [ "$LINK_ONLY" -eq 0 ] \
   && [ "$BUNDLE_PROBE" -eq 0 ] && [ "$EXTENSIONS_ONLY" -eq 0 ] && [ "${OPTIONAL_ONLY:-0}" -eq 0 ]; then
  identity_landing_guard || exit $?
fi

# ══ 零参数交互向导 · Zero-parameter wizard（D5–D8）════════════════════════
# 触发：身份未声明（无 --admin / --profile）且非 --skip-profile。输入通道（D6）：只读
# fd 3（`3< answers.txt`，默认 /dev/tty），**绝不读 stdin**（`curl … | bash` 时 stdin 是
# 脚本本身）。四问分两处：①安装目录（九阶段之前）②handle 后缀（紧跟更新决策）
# ③身份 ④模型（config 之后 —— 那时才问得到落点 venv 的候选）。机制三件只有一份。
has_terminal() { (: </dev/tty) 2>/dev/null; }
fd3_open() { (: <&3) 2>/dev/null; }

wizard_wanted() {
  # 子命令（doctor / flute / link 等）**不进向导**：平行入口，与安装流程无关。
  # 以前靠「分派块在向导之前」保证；重排后必须显式排除（否则 doctor 先被问一句）。
  [ "$DOCTOR" -eq 0 ] && [ "$DOCTOR_DEPS_ONLY" -eq 0 ] && [ "$FLUTE_ONLY" -eq 0 ] && [ "$LINK_ONLY" -eq 0 ] && [ "$BUNDLE_PROBE" -eq 0 ] \
    && [ "$EXTENSIONS_ONLY" -eq 0 ] && [ "${OPTIONAL_ONLY:-0}" -eq 0 ] \
    && [ "$SKIP_PROFILE" -eq 0 ] && [ "$ADMIN" -eq 0 ] && [ -z "$PROFILE" ]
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
  if lang_is_en && [ "$prompt" = "安装目录" ]; then prompt="Install directory"; fi
  if [ -n "$default" ]; then
    printf '%s [%s]: ' "$prompt" "$default" >&2
  else
    printf '%s: ' "$prompt" >&2
  fi
  IFS= read -r -u 3 reply || reply=""
  printf '%s' "${reply:-$default}"
}

# 问 3 · 安装目录 —— **早期**一问（九阶段之前）。`INSTALL_DIR` 是 repository 阶段的输入
# （取代码前必须落定），默认落点单一出处：DEFAULT_INSTALL_DIR。
wizard_ask_install_dir() {
  if [ "$INSTALL_LANG_EXPLICIT" -eq 0 ] && [ -r /dev/tty ]; then
    local _lr=""
    printf '\n🌐 Language / 语言: 1) 中文  2) English [2]: ' >&2
    IFS= read -r -u 3 _lr || _lr=""
    case "$_lr" in
      1|zh|ZH|中文)             INSTALL_LANG="zh" ;;
      2|en|EN|English|english|"") INSTALL_LANG="en" ;;
      *)                        INSTALL_LANG="en" ;;
    esac
  fi
  if lang_is_en; then
    printf '\n🧭 Shepherd install wizard (Enter = accept defaults; this wizard never collects credentials)\n' >&2
  else
    printf '\n🧭 Shepherd 安装向导（回车 = 用默认值；本向导**不收集任何凭据值**）\n' >&2
  fi
  if [ -z "$INSTALL_DIR" ]; then
    INSTALL_DIR="$(ask '安装目录' "$DEFAULT_INSTALL_DIR")"
  fi
  if lang_is_en; then
    printf '🧭 Wizard result (install directory): %s\n' "$INSTALL_DIR"
  else
    printf '🧭 向导结果（安装目录）：安装目录=%s\n' "$INSTALL_DIR"
  fi
}

# ── 早期调用点 · 问 3（**任何落盘之前**）─────────────────────────────────
# 接了输入流 ⇒ 问安装目录，并把「身份 / 模型」两问留给 config 之后（WIZARD_PENDING=1）。
# 接不上（CI / 容器）⇒ 不进向导，就地由下面两个判据收口（用法错误**零落盘**）。
if wizard_wanted; then
  if attach_wizard_input; then
    WIZARD_PENDING=1
    wizard_ask_install_dir || exit $?
    # 向导可能刚把语言从默认 en 改成 zh ⇒ 重新导出，委派的 Flute 才拿得到。
    export_install_lang
  fi
fi

say() {  # say <中文> <English>
  if lang_is_en; then printf '%b\n' "$2"; else printf '%b\n' "$1"; fi
}

sayf() {  # sayf <中文格式> <English格式> [参数...]
  local _zh="$1" _en="$2"; shift 2
  if lang_is_en; then printf "$_en" "$@"; else printf "$_zh" "$@"; fi
}

bi() {  # bi <中文> <English> — 供数组 / 局部变量使用
  if lang_is_en; then printf '%s' "$2"; else printf '%s' "$1"; fi
}

# `--deps` 是 doctor 的**收口视图**，不是独立子命令：单独给 ⇒ 用法错误（exit 2，
# 未落任何东西）。为什么不静默忽略：忽略它就会按**安装**流程走下去 —— 一个只想
# 校验依赖齐不齐的人，会得到一次实打实的新装（最坏情况是覆盖既有实例）。
if [ "$DOCTOR_DEPS_ONLY" -eq 1 ] && [ "$DOCTOR" -eq 0 ]; then
  printf '%s\n' "$(bi "⛔ --deps 只能配合 doctor 子命令（它只跑依赖闭包那几条检查）" "⛔ --deps requires the doctor subcommand (it runs the dependency-closure checks only)")" >&2
  printf '%s\n' "$(bi "   用：bash $0 doctor --deps" "   run: bash $0 doctor --deps")" >&2
  printf '%s\n' "$(bi "   用法错误（exit 2，未落任何东西）。" "   usage error (exit 2, nothing was written).")" >&2
  exit 2
fi

# ── 身份物料来源 · Identity materials（CLI > 环境变量）────────────────────
# 后缀优先级：`--handle-suffix` > `SHEPHERD_HANDLE_SUFFIX` > shared.yaml 已有值 > 交互问一次。
# 口令优先级：`--invite-token` > `SHEPHERD_AGENT_INVITE`（**不**问人：密钥不进交互通道）。
# 环境变量是「非交互路径」的直答口子：给了就不再问，**默认一律为空**（不配 / 不写）。
# 这一段刻意放在首问调用点**之后**：首屏字节预算（≤ 22.5 KB 就要问出安装目录）是硬约束。
if [ "$HANDLE_SUFFIX_GIVEN" -eq 0 ] && [ -n "${SHEPHERD_HANDLE_SUFFIX:-}" ]; then
  HANDLE_SUFFIX="$SHEPHERD_HANDLE_SUFFIX"
  HANDLE_SUFFIX_GIVEN=1
  HANDLE_SUFFIX_SRC="SHEPHERD_HANDLE_SUFFIX"
fi
if [ "$INVITE_TOKEN_GIVEN" -eq 0 ] && [ -n "${SHEPHERD_AGENT_INVITE:-}" ]; then
  INVITE_TOKEN="$SHEPHERD_AGENT_INVITE"
  INVITE_TOKEN_GIVEN=1
fi

# ── 身份物料校验 · Identity materials validation（**任何落盘之前**）───────────
# 后缀形状（与 Python 侧 `deploy/agent_provisioning.SUFFIX_PATTERN` 同一条）：
# 只允许小写字母 / 数字 / 连字符，最长 8 位；`-` 结尾会拼出双连字符（如 `-a-` + 名字）
# ⇒ 直接判非法。空串 = 「不配」，合法。
handle_suffix_valid() {  # <后缀>
  case "$1" in
    "") return 0 ;;
    -) return 1 ;;
    *-) return 1 ;;
  esac
  printf '%s' "$1" | grep -Eq '^[a-z0-9-]{0,8}$'
}

# 归一人手输入：去首尾空白；漏了前导 `-` 的（如 `a`）补成 `-a`。
# 只做这两件**可解释**的修正；大小写 / 非法字符一律不偷偷改（交给校验去拒）。
normalize_handle_suffix() {  # <原值>
  local v="${1:-}"
  v="$(printf '%s' "$v" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  case "$v" in
    ""|-*) ;;
    *) v="-$v" ;;
  esac
  printf '%s' "$v"
}

# 用法错误收口：直答值（CLI / 环境变量）形状不对 ⇒ exit 2，**零落盘**。
# 只对安装路径生效（doctor 等子命令不认这两个开关，也不该因环境变量里的脏值报错）。
identity_materials_validate() {
  if [ "$HANDLE_SUFFIX_GIVEN" -eq 1 ]; then
    HANDLE_SUFFIX="$(normalize_handle_suffix "$HANDLE_SUFFIX")"
    if ! handle_suffix_valid "$HANDLE_SUFFIX"; then
      printf '⛔ handle 后缀非法（%s）: %s\n' "$HANDLE_SUFFIX_SRC" "${HANDLE_SUFFIX:-<空>}" >&2
      printf '   规则：只允许小写字母 / 数字 / 连字符，最长 8 位，不能以 `-` 结尾（如 `-a`）。\n' >&2
      printf '   用法错误（exit 2，未落任何东西）。\n' >&2
      return 2
    fi
  fi
  if [ "$INVITE_TOKEN_GIVEN" -eq 1 ] && [ -z "$INVITE_TOKEN" ]; then
    printf '⛔ --invite-token 不能为空（不想写就别给这条开关；口令不会再有别的入口）\n' >&2
    printf '   用法错误（exit 2，未落任何东西）。\n' >&2
    return 2
  fi
  return 0
}

# 校验本身仍在「任何落盘之前」（首问只问不写）；子命令平行路径不受环境变量脏值影响。
if [ "$DOCTOR" -eq 0 ] && [ "$DOCTOR_DEPS_ONLY" -eq 0 ] && [ "$FLUTE_ONLY" -eq 0 ] && [ "$LINK_ONLY" -eq 0 ] \
   && [ "$BUNDLE_PROBE" -eq 0 ] && [ "$EXTENSIONS_ONLY" -eq 0 ] && [ "${OPTIONAL_ONLY:-0}" -eq 0 ]; then
  identity_materials_validate || exit $?
fi

# ══ 本机 handle 后缀 · This machine's handle suffix ══════════════════════════
# 为什么在**安装期**问：7 个智能体要批量上机，handle = `<profile><后缀>`。后缀装机时
# 定一次（落在共享层），同机所有 profile 共用一个后缀 ⇒ 多机之间互不冲突，不必一个
# 实例一个实例起名。客户端侧只读（`shepherd.identity.handle_suffix`），不再猜主机名。
#
# 位置：紧挨 `update_ask_once` 那次一次性决策（见 main）—— 两件「装一次就该答完」的
# 事在同一处问清，之后重跑不再问（shared.yaml 已有值 ⇒ 沿用）。
#
# 取值顺序：`--handle-suffix` > `SHEPHERD_HANDLE_SUFFIX` > shared.yaml 已有值 > 交互问一次。
# 交互形态（fd 3，编号或直接输入，无方向键；回车 = 默认）：
#   1) 默认后缀（按主机名派生，如 `-a`）  2) 不要后缀  0) 手动输入
#
# 主机名派生规则（**只在这里**）：取首标签（点号前）、小写；有连字符取**末段**（云主机名
# 的区分位通常在后半段：`shepherd-a` ⇒ `a`、`ip-10-0-0-5` ⇒ `5`），没有连字符取末 6 位；
# 最后拼成 `-<token>`。判不出 / 派生的形状不合格 ⇒ 退回 `-agent`。
handle_suffix_default() {
  local host="" tok=""
  host="$(hostname 2>/dev/null || cat /proc/sys/kernel/hostname 2>/dev/null || true)"
  host="${host%%.*}"
  host="$(printf '%s' "$host" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9-' '\n' | awk 'NF { last = $0 } END { print last }')"
  if [ -z "$host" ]; then
    tok="agent"
  else
    tok="${host##*-}"
    if [ "$tok" = "$host" ]; then
      tok="${host: -6}"          # 没有连字符 ⇒ 取末 6 位（区分位通常在后面）
    fi
    tok="${tok: -6}"
    tok="$(printf '%s' "$tok" | sed -e 's/^-*//' -e 's/-*$//')"
    [ -n "$tok" ] || tok="agent"
  fi
  local candidate="-$tok"
  if handle_suffix_valid "$candidate"; then printf '%s' "$candidate"; else printf '%s' "-agent"; fi
}

# 读 shared.yaml 里**已有**的后缀（安装早期还没有 venv ⇒ 不借 Python）。
# 只认 `agent:` 块的直接子键；行内映射（`agent: {…}`）也认。读不到 / 键不存在 ⇒ 空输出。
shared_handle_suffix() {  # <shared.yaml>
  local f="${1:-}"
  [ -f "$f" ] || return 0
  awk '
    function strip(s) {
      gsub(/^[[:space:]]+/, "", s); gsub(/[[:space:]]+$/, "", s)
      gsub(/^["\047]/, "", s); gsub(/["\047]$/, "", s)
      return s
    }
    /^[^[:space:]#]/ {
      if ($0 ~ /^agent[[:space:]]*:/) {
        if (index($0, "handle_suffix") > 0) {
          v = $0
          sub(/^.*handle_suffix[[:space:]]*:[[:space:]]*/, "", v)
          sub(/[[:space:]]*[,}].*$/, "", v)
          print strip(v); exit
        }
        inagent = 1; next
      }
      inagent = 0; next
    }
    inagent && /^[[:space:]]+handle_suffix[[:space:]]*:/ {
      v = $0
      sub(/^[[:space:]]+handle_suffix[[:space:]]*:[[:space:]]*/, "", v)
      print strip(v); exit
    }
  ' "$f"
}

# 问一次（fd 3；编号或直接输入；非法值重问，3 次仍非法 ⇒ 按默认收口）。
ask_handle_suffix() {
  local default="" value="" raw="" attempt=0
  default="$(handle_suffix_default)"
  printf '📛 本机 handle 后缀 —— 本机**所有**智能体的 handle 都带它（如 `muyangren%s`）\n' "$default" >&2
  printf '   1) 用默认后缀 %s【默认】  2) 不要后缀（纯 profile 名）  0) 手动输入\n' "$default" >&2
  printf '   规则：小写字母 / 数字 / 连字符，最长 8 位，不能以 `-` 结尾（漏了前导 `-` 会自动补）。\n' >&2
  while :; do
    raw="$(ask '  本机 handle 后缀（编号或直接输入）' '1')"
    case "$raw" in
      1) value="$default" ;;
      2) value="" ;;
      0) value="$(normalize_handle_suffix "$(ask '  后缀（空 = 不要后缀）' "$default")")" ;;
      *) value="$(normalize_handle_suffix "$raw")" ;;
    esac
    if handle_suffix_valid "$value"; then
      printf '%s' "$value"
      return 0
    fi
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 3 ]; then
      printf '   ⚠️  输入仍不合法（%s）⇒ 按默认后缀 %s 继续\n' "$raw" "$default" >&2
      printf '%s' "$default"
      return 0
    fi
    printf '   ⚠️  后缀不合法：%s（只允许小写字母 / 数字 / 连字符，最长 8 位，不能以 `-` 结尾）\n' "$raw" >&2
  done
}

# 决定「这一跑要不要写后缀」并把结论放进 `HANDLE_SUFFIX_WANT`（空 = 不写）。
# 调用点：main 里**紧挨** `update_ask_once`（见下）。
identity_materials_prepare() {
  local shared="$SHEPHERD_HOME/shared.yaml" existing=""

  # ① 直答（CLI / 环境变量）—— 给了就不再问；`--skip-profile` 也照样记下
  #    （只装框架时为下次建身份预备，换个说法：值不因「这次没身份」而被丢掉）
  if [ "$HANDLE_SUFFIX_GIVEN" -eq 1 ]; then
    HANDLE_SUFFIX_WANT="$HANDLE_SUFFIX"
    printf '📛 本机 handle 后缀：%s（来源 %s）\n' "${HANDLE_SUFFIX_WANT:-（不配）}" "$HANDLE_SUFFIX_SRC"
    export SHEPHERD_HANDLE_SUFFIX="$HANDLE_SUFFIX_WANT"   # exec 重跑（框架自更新）不再问
    return 0
  fi

  # ② 已有配置 ⇒ 沿用（「只问一次」就靠这一条；要换走 --force）
  existing="$(shared_handle_suffix "$shared")"
  if [ -n "$existing" ]; then
    HANDLE_SUFFIX_WANT="$existing"
    printf '📛 本机 handle 后缀：%s（沿用 %s 已有值；要改用 --force）\n' "$existing" "$shared"
    export SHEPHERD_HANDLE_SUFFIX="$existing"
    return 0
  fi

  # ③ 不建身份（--skip-profile）⇒ 没有 handle 可言，不问
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    HANDLE_SUFFIX_WANT=""
    return 0
  fi

  # ④ 非交互（CI / 容器 / 无 tty）⇒ 不猜主机名、不问：不配
  if ! fd3_open && ! has_terminal; then
    HANDLE_SUFFIX_WANT=""
    return 0
  fi

  # ⑤ 交互 ⇒ 问**一次**
  fd3_open || exec 3</dev/tty
  HANDLE_SUFFIX_WANT="$(ask_handle_suffix)"
  printf '🧭 向导结果（handle 后缀）：后缀=%s\n' "${HANDLE_SUFFIX_WANT:-（不配）}"
  export SHEPHERD_HANDLE_SUFFIX="$HANDLE_SUFFIX_WANT"
}

# 口令打码：只报长度，**任何情况下都不回显值**。
mask_invite() {
  printf '***(%s 位)' "${#1}"
}

# 落盘（config 阶段调用；在此之前没有任何写入 —— 用法错误必须零落盘）。
# 两件事各自独立失败：后缀写不进去 = 配置坏了（YAML 都解析不了），必须停下；
# 口令写不进去 = 磁盘/权限问题，也必须停下（否则首次注册会静默不生效）。
identity_materials_apply() {
  local shared="$SHEPHERD_HOME/shared.yaml" out="" rc=0 inv="" tmp=""

  # 日志是排障入口：这一跑**总要**留一行 —— 即使两件材料都没给（不能「有时有日志有时没有」）。
  # 口令只记「给没给」，值一概不落盘。
  printf '%s identity-materials: handle_suffix=%s invite=%s\n' \
    "$(date -Is 2>/dev/null || true)" "${HANDLE_SUFFIX_WANT:-}" \
    "$([ -n "${INVITE_TOKEN:-}" ] && printf given || printf none)" >>"${LOG:-/dev/null}" 2>/dev/null || true

  if [ -n "${HANDLE_SUFFIX_WANT:-}" ]; then
    local -a _args=(ensure-handle-suffix --home "$SHEPHERD_HOME" "--suffix=$HANDLE_SUFFIX_WANT")
    [ "$FORCE_IDENTITY" -eq 1 ] && _args+=(--force)
    out="$("$VENV_PY" -m shepherd.deploy.agent_provisioning "${_args[@]}" 2>&1)" || rc=$?
    if [ "$rc" -ne 0 ]; then
      printf '⛔ 本机 handle 后缀写入失败（exit %s）\n%s\n' "$rc" "$out" >&2
      printf '   修法：修好 %s 的 YAML，或手工加一行 `agent: {handle_suffix: "%s"}`\n' \
        "$shared" "$HANDLE_SUFFIX_WANT" >&2
      return 1
    fi
    printf '%s\n' "$out" >>"$LOG"
    printf '   %s\n' "$out"
  fi

  if [ -n "${INVITE_TOKEN:-}" ]; then
    inv="$SHEPHERD_HOME/agent-invite"
    if [ -s "$inv" ]; then
      # 已存在 ⇒ **保留现值**（口令是密钥：安装器不替人换代）
      printf '   ℹ️  %s 已存在 ⇒ 沿用已有口令（不覆盖；要换口令删掉该文件后重跑）\n' "$inv"
    else
      tmp="$SHEPHERD_HOME/.agent-invite.tmp.$$"
      if (umask 077; printf '%s\n' "$INVITE_TOKEN" >"$tmp") && chmod 600 "$tmp" && mv -f "$tmp" "$inv"; then
        printf '   ✅ 已写入注册口令（打码 %s，权限 600）: %s\n' "$(mask_invite "$INVITE_TOKEN")" "$inv"
      else
        rm -f "$tmp" 2>/dev/null || true
        printf '⛔ 注册口令写入失败: %s（磁盘 / 权限）\n' "$inv" >&2
        return 1
      fi
    fi
  fi
  return 0
}

# ── 内置运行时（bundle）常量 · 为什么这块**不在文件头** ──────────────────
# 文件头必须短：`curl … | bash` 是边下载边执行，「问安装目录」的调用点必须落在
# 首屏字节预算内（tests/test_install_wizard.py 钉 ≤ 20 000 B），否则用户看到的是
# 一整块纯传输等待。这些常量只被阶段代码用，不参与参数解析 ⇒ 放在早期提问之后，
# 语义不变、首屏照旧很短。
#: uv 在实例 store 里的目录名（= bundle facts.json 的 entry；安装后
#: `$SHEPHERD_HOME/tools/$UV_ENTRY/uv`）
UV_ENTRY="uv-0.12.3-linux-x64"
#: uv 各 target 的产物摘要（现取自 astral-sh/uv <version> 的官方 release）。
#: 拆成具名常量是为了**单一真源**：`scripts/bundle/build.sh` 从这里读，不再抄第二份。
UV_SHA_LINUX_X86_64="600cf9a742aca00d292673b16b5acffaa7b8c269a364ad0c2e79498dcb1fe101"
UV_SHA_LINUX_AARCH64="bb66cb52e7b1823aed1183630d8d8e5c958840d584a4c55ec10a4cfc168dcca2"
UV_SHA_LINUX_X86_64_MUSL="0643b9fb8c9fb27458e709ce6ff939695013c41975ff7b02d3f3b138d8d4bdb3"
UV_SHA_LINUX_AARCH64_MUSL="fa513fca1eb2913334c944fe9adbdd410274a1cbe8dd05d03699a9eb85311d4e"
UV_SHA_DARWIN_X86_64="4c9f52262a14da336e4a42ed24992d12d0c956acde87619e4611d321dffa602b"
UV_SHA_DARWIN_AARCH64="546f7f8a6c70ff13a3a9d2bc958db3427298cebf3e0cb756f9177133b7068843"
#: Python 的**唯一**版本锚点：bundle / 兜底自取 / doctor / install.json 全用这一个精确
#: 补丁号，**不保留浮动的 major.minor**。
#: 为什么必须精确到补丁号：uv 的公共索引里 3.14 只解析到 3.14.5（docs/design/
#: bundled-runtime.md §3）⇒ 只写 3.14 时，兜底路径装到的补丁号由「哪天装的」决定，
#: 同一台机器会出现两个 3.14.x ——「统一版本」恰在最需要它兜底的场景失效。
#: 取不到这个精确版本 ⇒ 硬失败（两条出路：装 bundle / 确认上游有该版本资产），
#: 绝不退回 3.14 再装一个别的补丁号。
PY_PIN_VERSION="3.14.7"
#: 上游 python-build-standalone 的 release tag（产物 URL 的一段）
PY_PIN_RELEASE="20260901"
#: 上游产物文件名（install_only_stripped / x86_64-unknown-linux-gnu：35.9 MB 压缩 /
#: 解压 96 MB / 4568 个文件）
PY_PIN_TARBALL="cpython-3.14.7+20260901-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
#: 上游产物 sha256（2026-11-05 实测现算，与设计文档 §3 一致）
PY_PIN_SHA256="3959f92825141e04adf44982d3a83ee57af0877e893b0796e04c1468749d9b04"
#: Python 在实例 store 里的目录名（= bundle facts.json 的 entry）
PY_ENTRY="python-3.14.7-linux-x64"
#: bundle 目标：只做 linux-x64（跨平台留接口不实现 —— 见设计 §9）
BUNDLE_TARGET="linux-x64"
#: 上游 target 三元组（产物名与 facts.json 的 target 字段）
BUNDLE_UPSTREAM_TARGET="x86_64-unknown-linux-gnu"
#: 运行期依赖的**顶层**清单（与 pyproject `[project].dependencies` 同集；锁定闭包由
#: `scripts/bundle/requirements.lock.txt` 承载）。漂移闸门：两者不一致 ⇒ 测试红。
BUNDLE_DEPS="httpx lark-oapi pyyaml requests websockets croniter aiohttp mcp"
#: 运行期依赖的**导入名**（逐个 `import` 的判据；与上一条**逐位对应**：pyyaml → yaml、
#: lark-oapi → lark_oapi，其余同名）。doctor A11 用它；测试拿它跟 pyproject 的运行期
#: 依赖逐条比对 —— 「清单里写了、导入名却写错」会当场红，而不是等装完才发现某个包
#: 从没被真正 import 过（issue #16 的问题 3：缺可执行的验证入口）。
BUNDLE_IMPORT_NAMES="httpx lark_oapi yaml requests websockets croniter aiohttp mcp"
#: 发布地址上的 bundle 摘要（pin）。**空 ⇒ 不接受「发布地址」这一级下载**（拒绝未校验
#: 产物）；由 `scripts/bundle/build.sh --pin` 在发布流程里回填。
BUNDLE_PIN_SHA256=""
#: gzip 兜底产物的 pin（同样由 build.sh --pin 回填）。目标机没有 zstd 时安装器会选它；
#: 为空 ⇒ 不允许从发布地址下载 gzip 变体（未校验的产物不装）。
BUNDLE_GZ_PIN_SHA256=""
#: 发布地址（目录）—— bundle 文件名由 shepherd 版本拼出，不在这里写死
BUNDLE_URL_BASE="${SHEPHERD_BUNDLE_URL_BASE:-https://shepherd-flow.io/dist}"
#: 四类失败分因的**独立**退出码（设计 §5「失败分因」：各自有独立文案，不共用一句）
EXIT_BUNDLE_DIGEST=20   # bundle 摘要不符（产物被截断 / 篡改）
EXIT_BUNDLE_ARCHIVE=21  # 归档损坏（bundle 解不开 / dist 压缩包坏了）
EXIT_BUNDLE_VERSION=22  # 版本不符（产物与 pin / 自证不过）
EXIT_BUNDLE_OFFLINE=23  # 离线解析失败（uv cache 与锁定清单漂移）
EXIT_BUNDLE_TOOL=24     # 解压工具缺失/不可用（zstd、tar --zstd）—— 环境问题，不得报「包坏了」

# ══ doctor · 自检（D11–D15）════════════════════════════════════════════════
# 设计：docs/design/configuration.md §7.6「doctor 自检」（决策 D11–D15）
#
# 为什么是安装器的子命令（D11）
#   用户口径：「智能体本身也没有起来的情况下，可以简单查一下」⇒ 它**必须还能跑**：
#   不依赖网关进程、**不 import 网关**（无 lark_oapi 也要能跑完）。安装器本就是
#   「bash + 现成检出」，是最合适的宿主。两条入口：
#     ① bash <检出>/scripts/install.sh doctor                    （离线可用）
#     ② curl -fsSL https://shepherd-flow.io/install.sh | bash -s -- doctor
#        （引导文件把当前 main 取成临时检出再执行安装器 ⇒ doctor 仍看到「一个真检出」）
#
# 输出契约（D12）
#   一行一检查 `[OK]/[WARN]/[FAIL] <检查项> — <结论>`；非 OK 的行附**一条**修复命令，
#   一律**不自动修**（`--fix` 属 P1 议题：先「查得准」，再谈「修得对」）。
#   退出码：无 FAIL ⇒ 0；有 FAIL ⇒ 1。
#
# 只读（D14）
#   不改任何文件、不落任何值：env 文件只报「空 / 非空」（**绝不打印值**）；DB 用只读
#   URI + 2s 超时（照 Hermes doctor：短超时让它在写者持锁时也能秒回；只读连接还保证
#   我们不把 WAL 恢复动作变成一次写事务）。
#
# 委托优先（不重复实现）
#   单元名派生 ⇒ python -m shepherd.deploy.service_unit resolve（单一真源）
#   配置校验   ⇒ shepherd profile validate（背后是 config_validator）
#   「飞书长连接已建立」判据 ⇒ 与 shepherd.readiness.is_lark_connected_line 同判据
#                （`connected to ` 且**排除** `disconnected` —— 后者是同一句话的否定
#                 形态，判成就绪会得出「刚断线 = 已连上」的反向结论）

# doctor 的结论计数（只用于收尾合计与退出码）
DOCTOR_FAILS=0
DOCTOR_WARNS=0

doctor_ok() { printf '[OK]   %s — %s\n' "$1" "$2"; }
doctor_warn() {
  DOCTOR_WARNS=$((DOCTOR_WARNS + 1))
  printf '[WARN] %s — %s\n' "$1" "$2"
  [ -n "${3:-}" ] && printf "$(bi '       修复: %s\n' '       fix: %s\n')" "$3"
  return 0
}
doctor_fail() {
  DOCTOR_FAILS=$((DOCTOR_FAILS + 1))
  printf '[FAIL] %s — %s\n' "$1" "$2"
  [ -n "${3:-}" ] && printf "$(bi '       修复: %s\n' '       fix: %s\n')" "$3"
  return 0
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

# 框架解释器：本检出 venv **且真能 import 本仓库**才算可用 —— 委托 service_unit /
# profile validate / 读配置都要它。拿不到就逐项降级，**降级也要出结论**：不许崩、
# 不许挂（验收判据「依赖装不上时 doctor 仍能跑完并给出结论」）。
doctor_python() {
  if [ -x "$VENV_PY" ] && "$VENV_PY" -c 'import shepherd' >/dev/null 2>&1; then
    printf '%s' "$VENV_PY"
  fi
}

# ── venv 能力探测（A6 检查 + 第 1 步前提检查的**单一真源**）─────────────────
# 建解释器的路按优先级有三条：① 自取 pinned uv（不经 ensurepip）；② 机器上已有的 uv；
# ③ python3 -m venv（**依赖 ensurepip**，Debian/Ubuntu 把它拆进 python3-venv 包）。
# 只有「① 不可得（平台无产物 / 无下载工具）**且** ③ 不可用」时第 3 步才真的无路可走 ——
# 那一刻第 1 步 / doctor 就把结论摆出来（附可复制命令），不让用户到第 3 步去读 Python 的
# 英文原文（实测 2026-10-08）。
# 探针**只问「导入得到吗」**：不跑真 venv（doctor 只读、不落盘）。
venv_ensurepip_ok() { python3 -c 'import ensurepip' >/dev/null 2>&1; }

# apt 包名按**实际解释器版本**推导（python3.12-venv），不写死版本号；推导不出退回
# 发行版通用名。命令是给用户复制粘贴的，故与 fix 提示同源、只此一份。
venv_apt_pkg() {
  local v=""
  v="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  if [ -n "$v" ]; then printf 'python%s-venv' "$v"; else printf 'python3-venv'; fi
}

# 一条可复制的修复命令（doctor 的 A6 FAIL 与第 3 步失败共用同一措辞）
venv_fix_hint() {
  printf "$(bi 'sudo apt install -y %s（兜底 python3-venv） 或装 uv: curl -LsSf https://astral.sh/uv/install.sh | sh' 'sudo apt install -y %s (falls back to python3-venv) or install uv: curl -LsSf https://astral.sh/uv/install.sh | sh')" \
    "$(venv_apt_pkg)"
}

# 从框架侧读一个点分配置项（**单一真源**：bash 里不另抄键名/角色映射）。
# 无解释器 / profile 读不到 / 路径不存在 ⇒ 空输出（调用方据此降级，绝不猜）。
doctor_cfg() {  # <解释器> <点分路径>
  [ -n "$1" ] || return 0
  "$1" -c '
import sys
try:
    from shepherd.config_loader import load_profile_config
    cfg = load_profile_config(sys.argv[1], sys.argv[2])
except Exception:
    raise SystemExit(0)
cur = cfg
for part in sys.argv[3].split("."):
    cur = cur.get(part) if isinstance(cur, dict) else None
    if cur is None:
        raise SystemExit(0)
print(cur if isinstance(cur, str) else "")
' "$PROFILE" "$SHEPHERD_HOME" "$2" 2>/dev/null || true
}

# env 骨架里某个键的状态：missing（键不存在）/ empty（键在但无值）/ filled（有值）。
# **只回状态**，绝不输出值（红线：凭据值不进屏幕、不进日志）。
doctor_env_state() {  # <文件> <键名>
  local f="$1" k="$2"
  [ -f "$f" ] || { printf 'missing'; return 0; }
  grep -qE "^[[:space:]]*${k}=" "$f" 2>/dev/null || { printf 'missing'; return 0; }
  if [ -n "$(env_value_of "$f" "$k")" ]; then printf 'filled'; else printf 'empty'; fi
}

# 从一份**扁平** JSON 里取字符串字段（`agent.json` 就是这个形态）。不引 jq、不要求
# python3（doctor 的降级契约：解释器拿不到时这些检查也得给结论）。
doctor_json_str() {  # <文件> <字段名>
  local f="${1:-}" key="${2:-}"
  [ -f "$f" ] && [ -n "$key" ] || return 0
  grep -o "\"$key\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" "$f" 2>/dev/null \
    | head -n 1 \
    | sed -E "s/^\"$key\"[[:space:]]*:[[:space:]]*\"//; s/\"$//"
}

# 同一实例里**共用同一 uid** 的 profile（复制目录的典型后果）。
# 输出：每行 `<uid>: <profile> / <profile>`；没有重复 ⇒ 空输出。
doctor_duplicate_uids() {
  local f="" pid="" uid=""
  for f in "$SHEPHERD_HOME"/profiles/*/agent.json; do
    [ -f "$f" ] || continue
    pid="${f%/agent.json}"; pid="${pid##*/}"
    uid="$(doctor_json_str "$f" uid)"
    [ -n "$uid" ] || continue
    printf '%s\t%s\n' "$uid" "$pid"
  done | awk -F'\t' '
    { owners[$1] = (owners[$1] == "" ? $2 : owners[$1] " / " $2); n[$1]++ }
    END { for (u in n) if (n[u] > 1) printf "%s: %s\n", u, owners[u] }
  '
}

# 凭据类键名片段（**只在无框架解释器的降级路径用**）—— 与
# ``src/shepherd/config_schema.py`` 的 ``CREDENTIAL_KEY_WORDS`` 同一份词表；有解释器时
# 精确判据一律委托框架（:func:`is_credential_key`），不在这里另立真相。
# 🔴 匹配是**词段级**的（整键相等，或以 ``_<词>`` 结尾）：子串匹配会把
# ``max_tokens``（预算数字）误判成凭据 ⇒ doctor 对干净实例误报明文凭据。
# 有解释器时框架按 ``.`` 分段逐段比对；降级路径只认单行 ``key: 标量``，
# 因此退化成「键名以凭据词结尾」这一个等价条件。
DOCTOR_CRED_PATTERN='_(token|secret|api_key|apikey|password|passwd|private_key|credential)$'
DOCTOR_CRED_EXACT='^(token|secret|api_key|apikey|password|passwd|private_key|credential)$'

# 扫 ``profiles/*/profile.yaml`` 的**明文凭据**：逐行输出 ``<profile>\t<键路径>``，
# 解析不了的文件输出 ``!<profile>``。
# 🔴 只报**名字**：值连读都不读出函数（只判「空 / 非空」），任何分支都不许打印值。
doctor_plaintext_credentials() {  # <解释器|"">
  local py="$1" f=""
  if [ -n "$py" ]; then
    "$py" -c '
import pathlib
import sys
import yaml
from shepherd.config_schema import is_secret_value_key

def leaves(node, prefix, acc):
    if isinstance(node, dict):
        for k, v in node.items():
            leaves(v, f"{prefix}.{k}" if prefix else str(k), acc)
    elif prefix:
        acc.append((prefix, node))
    return acc

for cfg in sorted((pathlib.Path(sys.argv[1]) / "profiles").glob("*/profile.yaml")):
    try:
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    except Exception:
        print("!" + cfg.parent.name)
        continue
    for path, value in leaves(data, "", []):
        # ``is_secret_value_key`` 已把 ``*_env`` 引用排除（值是变量名，不是密钥）
        if not is_secret_value_key(path):
            continue
        if value in (None, "", [], {}):
            continue
        print(f"{cfg.parent.name}\t{path}")
' "$SHEPHERD_HOME" 2>/dev/null
    return 0
  fi
  # 降级（无框架解释器）：同一份词表的**保守**行扫描 —— 只认 `key: 单个标量` 形态，
  # 多行标量 / 折叠块内联的凭据扫不到（如实按「未发现」报，不假装扫全了）。
  for f in "$SHEPHERD_HOME"/profiles/*/profile.yaml; do
    [ -f "$f" ] || continue
    awk -v name="$(basename "$(dirname "$f")")" -v pat="$DOCTOR_CRED_PATTERN" -v exact="$DOCTOR_CRED_EXACT" '
      /^[[:space:]]*#/ { next }
      !/^[[:space:]]*[A-Za-z0-9_.-]+[[:space:]]*:/ { next }
      {
        key = $0; sub(/:.*/, "", key); gsub(/^[[:space:]]+|[[:space:]]+$/, "", key)
        val = $0; sub(/^[^:]*:/, "", val); gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
        if (key ~ /_env$/) next
        low = tolower(key)
        if (low !~ pat && low !~ exact) next
        if (val == "" || val == "~" || val == "null" || val == "\"\"" || val == "\047\047") next
        printf "%s\t%s\n", name, key
      }' "$f"
  done
}

# 「重启该身份的网关单元」—— 单元名从生成器取（单一真源）；取不到就明确写占位符。
doctor_restart_hint() {
  local unit_path="" unit_name=""
  # 与 D1 同源：从 unit-dir 里找出**声明了本 profile** 的网关单元（doctor 场景下
  # $VENV_PY 可能不可用，故不依赖 service_unit_resolve）
  unit_path="$(doctor_units_for_profile 2>/dev/null | head -n 1)"
  if [ -z "$unit_path" ]; then
    unit_path="$(service_unit_resolve 2>/dev/null | head -n 1)"
  fi
  unit_name="${unit_path##*/}"
  [ -n "$unit_name" ] || unit_name="$(bi "<单元名>" "<unit-name>")"
  printf 'systemctl --user restart %s' "$unit_name"
}

# 该身份在 unit-dir 下的单元文件。身份由**单元自己声明的** SHEPHERD_PROFILE 认 ——
# 不是文件名（文件名恰恰是被检查的对象）。
doctor_units_for_profile() {
  local f
  [ -d "$UNIT_DIR" ] || return 0
  for f in "$UNIT_DIR"/*.service; do
    [ -f "$f" ] || continue
    grep -qxF "Environment=SHEPHERD_PROFILE=$PROFILE" "$f" 2>/dev/null && printf '%s\n' "$f"
  done
}

# 单元文件里某个 Environment= 的值（取首个匹配）。
doctor_unit_var() {  # <单元文件> <变量名>
  sed -n -E "s/^Environment=$2=(.*)$/\1/p" "$1" 2>/dev/null | head -n 1
}

# 单元文件里任意**行首键**的值（ExecStart / WorkingDirectory 等；首个匹配）。
doctor_unit_key() {  # <单元文件> <键名>
  sed -n -E "s/^$2=(.*)$/\1/p" "$1" 2>/dev/null | head -n 1
}

# 路径是否落在某个根之内（**字面**比较，尾斜杠归一）。
# 不解析符号链接、不做 realpath：这是「显眼提示」不是权限判据 —— 解析符号链接会让
# 判据随机器上的链接布局而变（同一份 unit 在两台机器上给出两种结论）。
doctor_path_within() {  # <path> <root>
  local p="${1%/}" r="${2%/}"
  [ -n "$p" ] && [ -n "$r" ] || return 1
  [ "$p" = "$r" ] && return 0
  case "$p" in "$r"/*) return 0 ;; esac
  return 1
}

# ── D8 取数原语：unit 跑的是**哪个目录里的代码** ─────────────────────────────
# `python <脚本>` ⇒ 第二个 token 是脚本路径。只认这一种形态：`-m <模块>`（拿不到文件
# 路径）、`hermes …` / `/bin/bash <脚本>`（不是本实例的部署拷贝）一律不出结论 —— 不猜。
doctor_python_script() {  # <单元文件>
  local unit="$1" exec_start="" tok1="" tok2=""
  exec_start="$(doctor_unit_key "$unit" ExecStart)"
  case "$exec_start" in *" "*) ;; *) return 0 ;; esac   # 只有解释器、没有脚本 ⇒ 不判
  tok1="${exec_start%% *}"
  tok2="${exec_start#* }"
  tok2="${tok2%% *}"
  case "${tok1##*/}" in
    python|python3|python[0-9]*|python[0-9]*.[0-9]*) ;;
    *) return 0 ;;
  esac
  case "$tok2" in
    /*) printf '%s' "$tok2" ;;
  esac
}

# 从脚本路径向上找**最近的** `.git` ⇒ 部署目录（只读、不解析符号链接）。
# 以 `$HOME` 为界：再往上就是 /home、/ —— 「部署拷贝」的语义到那里就没了。
doctor_deploy_root() {  # <脚本路径>
  local dir="${1%/*}" i=0
  [ -n "$dir" ] || dir="/"
  while [ "$i" -lt 40 ]; do
    if [ -e "$dir/.git" ]; then printf '%s' "$dir"; return 0; fi
    [ "$dir" = "${HOME%/}" ] && return 0
    doctor_path_within "$dir" "${HOME%/}" || return 0
    dir="${dir%/*}"
    [ -n "$dir" ] || dir="/"
    i=$((i + 1))
  done
  return 0
}

# 检出对应的**项目名**：取 origin 的仓库名（`git@host:org/repo.git` 与 URL 同解），
# 没有 origin ⇒ 用目录名。只读本地 git 配置，**不联网**。
doctor_repo_name() {  # <检出目录>
  local d="${1%/}" url="" name=""
  url="$(git -C "$d" config --get remote.origin.url 2>/dev/null || true)"
  if [ -n "$url" ]; then
    name="${url%/}"
    name="${name%.git}"
    name="${name##*[:/]}"
  else
    name="${d##*/}"
  fi
  printf '%s' "$name"
}

# 部署拷贝对应的**源仓库**（你改代码的那份）：按**同名**在几个固定落点里找，
# 找不到不猜（宁可报「无从比对」，也不拿另一个项目的 HEAD 去比）。
# 顺序：`--repo` 显式（同名才认）→ 本检出 `$INSTALL_DIR`（同名才认）
#       → `$SHEPHERD_HOME/<名>` → `$HOME/<名>`。
doctor_source_repo() {  # <部署目录>
  local d="${1%/}" name="" cand=""
  name="$(doctor_repo_name "$d")"
  [ -n "$name" ] || return 0
  for cand in "${REPO_REF%/}" "${INSTALL_DIR%/}" "${SHEPHERD_HOME%/}/$name" "${HOME%/}/$name"; do
    [ -n "$cand" ] || continue
    [ "$cand" = "$d" ] && continue
    [ -e "$cand/.git" ] || continue
    [ "$(doctor_repo_name "$cand")" = "$name" ] || continue
    printf '%s' "$cand"
    return 0
  done
}

# 启用态的**文件系统痕迹**（`*.wants/` 下的链接）。只在 unit-dir 被重定向时用：
# systemctl 只认它启动时固定的搜索路径，重定向它看不见该单元（与 service_unit
# 里「刻意不调 systemctl」同一理由）。lexists 含悬空链接（链接在 = 曾 enable 过）。
doctor_unit_enabled_fs() {  # <单元名>
  local d
  for d in "$UNIT_DIR"/*.wants "$UNIT_DIR"/*.requires; do
    [ -d "$d" ] || continue
    [ -e "$d/$1" ] || [ -L "$d/$1" ] || continue
    return 0
  done
  return 1
}

# 出站原语：**只握手、不调用**（不花钱、无副作用），一律带超时（doctor 不许挂）。
doctor_dns() { timeout 5 getent hosts "$1" >/dev/null 2>&1; }
doctor_tcp() { timeout 5 bash -c "exec 3<>/dev/tcp/$1/$2" >/dev/null 2>&1; }
doctor_tls() {
  timeout 8 openssl s_client -connect "$1:${2:-443}" -servername "$1" -brief </dev/null \
    >/dev/null 2>&1
}

# 牧笛端点（**可选组件**）：按**运行期同一口径**解析 —— `deployment.platforms` 是否
# 含 flute + `deployment.flute.endpoint`（清单默认值参与解析：网关老路径的默认端点就是
# 清单默认值 ⇒ 不能用「配置里没写 endpoint」当成「未部署」，那是把默认值当缺失）。
# 输出（机器可读，一行）：
#   disabled          未启用该平台（platforms 未含 flute）
#   endpoint=<url>    端点（可为清单默认值）
#   unresolved        配置读不到（无解释器 / profile 取不到）
doctor_flute_state() {  # <解释器>
  [ -n "$1" ] || { printf 'unresolved'; return 0; }
  "$1" -c '
import sys
try:
    from shepherd.config_loader import load_profile_config
    cfg = load_profile_config(sys.argv[1], sys.argv[2])
except Exception:
    print("unresolved")
    raise SystemExit(0)
dep = cfg.get("deployment") or {}
if "flute" not in (dep.get("platforms") or []):
    print("disabled")
    raise SystemExit(0)
endpoint = ""
try:
    from shepherd.plugins.manifest import load_manifest
    endpoint = load_manifest("flute").resolve_config(dep.get("flute") or {}).get("endpoint") or ""
except Exception:
    endpoint = ((dep.get("flute") or {}) or {}).get("endpoint") or ""
print("endpoint=" + endpoint if endpoint else "endpoint-missing")
' "$PROFILE" "$SHEPHERD_HOME" 2>/dev/null || printf 'unresolved'
}

# ══ 运行期依赖闭包 · Runtime dependency closure（A10 / A11 / A11b）════════════
# 为什么要有这一组（issue #16）：A8 / A9 只证「被钉住的解释器与 uv **就在那儿**」，
# 不证「运行期依赖真的装齐了」。真实故障形态是「cache 目录在、venv 里少一个包」——
# 手工卸包、中断的安装、半途的升级都会落到这个形态，而它在此之前一路绿灯。
# 三条判据（契约，tests/test_install_doctor_deps.py 逐条钉住）：
#   A10   cache 目录在 ⇒ OK；不在 ⇒ WARN（离线重装 / 升级解析不到依赖）
#   A11   逐个 import 运行期顶层包（BUNDLE_IMPORT_NAMES）；任一失败 ⇒ FAIL + 修法
#   A11b  `uv pip check`；依赖版本不兼容 ⇒ WARN（元数据级信号，不是导入级硬失败）
# `doctor --deps` 与全量 doctor 走**同一份实现**：两套判据迟早漂移成「一个说绿一个说红」。

# 落点解析（**单一真源**）：doctor_main 与 doctor_deps_main 都用它。
# 默认 = 脚本自己所在的检出（跑的就是它）；脚本不在检出内 ⇒ 安装器默认落点（B1 会如实报）。
doctor_install_dir() {
  if [ -z "${INSTALL_DIR:-}" ]; then
    if [ -n "${SCRIPT_REPO:-}" ] && git -C "$SCRIPT_REPO" rev-parse --show-toplevel >/dev/null 2>&1; then
      INSTALL_DIR="$SCRIPT_REPO"
    else
      INSTALL_DIR="$DEFAULT_INSTALL_DIR"
    fi
  fi
}

# 「补齐运行期依赖」的**可复制**命令：**不带** doctor / --deps —— 照原样重跑只会再查一次，
# 补不了任何东西。落点显式给出（--dir），免得顺手装到默认目录去。
deps_reinstall_cmd() {
  printf 'bash %q --dir %q --bundle <PATH>' "$(installer_self)" "$INSTALL_DIR"
}

# uv 可执行（**单一真源**）：install.json 记的那个（bundle 自带）> 安装期自取的 UV_CMD
# > PATH 上的 uv。三级都取不到 ⇒ 空（调用方据此降级，不猜）。
doctor_uv_bin() {
  local _ij="$SHEPHERD_HOME/install.json" _u=""
  if [ -f "$_ij" ]; then _u="$(json_obj_str "$_ij" uv path)"; fi
  if [ -n "$_u" ] && [ -x "$_u" ]; then printf '%s' "$_u"; return 0; fi
  if [ -n "${UV_CMD:-}" ] && [ -x "${UV_CMD:-}" ]; then printf '%s' "$UV_CMD"; return 0; fi
  command -v uv 2>/dev/null || true
}

# A10 · 离线依赖：cache 目录在 ⇒ OK；不在 / 没记录 ⇒ WARN（**永不 FAIL**）
# 为什么不 FAIL：cache 只影响「离线重装 / 升级」，不挡正在跑的实例；判死会让
# 一次重装把用户吓成「装坏了」。
doctor_deps_cache() {  # $1 = uv cache 目录（空 ⇒ 判不出，如实说）
  local _c="${1:-}"
  if [ -n "$_c" ] && [ -d "$_c" ]; then
    doctor_ok "$(bi "A10 离线依赖" "A10 offline dependencies")" \
      "$(bi "uv cache 在实例目录下（$_c）" "uv cache lives under the instance dir ($_c)")"
  else
    doctor_warn "$(bi "A10 离线依赖" "A10 offline dependencies")" \
      "$(bi "uv cache 不在（${_c:-install.json 未记录}）—— 离线重装 / 升级会解析不到依赖" "uv cache is missing (${_c:-not recorded in install.json}) — offline reinstall / upgrade cannot resolve dependencies")" \
      "$(bi "重装并带 bundle（cache 随 bundle 分发）：$(deps_reinstall_cmd)" "reinstall with a bundle (the cache ships inside it): $(deps_reinstall_cmd)")"
  fi
}

# A11 · 依赖闭包：逐个 import 运行期顶层包。任一失败 ⇒ FAIL（这是硬判据）。
# 为什么 import 而不是只看 dist-info：`pip install` 半途失败会留下「元数据在、文件缺」
# 的形态；只有真 import 才知道「能不能跑起来」。
doctor_deps_imports() {  # $1 = 实例解释器（空 / 不可执行 ⇒ WARN 取不到）
  local _p="${1:-}" _miss="" _rc=0 _names="$BUNDLE_IMPORT_NAMES" _n=0 _detail=""
  set -- $_names
  _n=$#
  if [ -z "$_p" ] || [ ! -x "$_p" ]; then
    doctor_warn "$(bi "A11 依赖闭包" "A11 dependency closure")" \
      "$(bi "实例解释器不在（${_p:-未定位}）⇒ 判不了依赖能否导入（取不到）" "the instance interpreter is missing (${_p:-unresolved}) ⇒ cannot judge importable dependencies (unavailable)")" \
      "$(bi "先装（或重装）：$(deps_reinstall_cmd)" "install (or reinstall) first: $(deps_reinstall_cmd)")"
    return 0
  fi
  _miss="$("$_p" -c '
import importlib, sys
missing = []
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except Exception as exc:
        missing.append("%s(%s)" % (name, type(exc).__name__))
print(" ".join(missing))
' $_names 2>/dev/null)"
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    doctor_fail "$(bi "A11 依赖闭包" "A11 dependency closure")" \
      "$(bi "实例解释器跑不起来（$_p -c import … 退出码 $_rc）—— 依赖闭包判不了，按不通处理" "the instance interpreter cannot run ($_p -c import … exit code $_rc) — the closure is unjudgeable, treated as broken")" \
      "$(bi "重装并带 bundle（解释器与依赖一起补齐）：$(deps_reinstall_cmd)" "reinstall with a bundle (interpreter and dependencies come together): $(deps_reinstall_cmd)")"
    return 0
  fi
  if [ -n "$_miss" ]; then
    _detail="$_miss"
    doctor_fail "$(bi "A11 依赖闭包" "A11 dependency closure")" \
      "$(bi "运行期依赖缺 $_detail（共 $_n 个顶层包）—— 装完也跑不起来" "runtime dependencies missing: $_detail (of $_n top-level packages) — the install will not run")" \
      "$(bi "重装并带 bundle（缺包说明 bundle 的 uv-cache 与本清单漂移）：$(deps_reinstall_cmd)；或重建 bundle：bash scripts/bundle/build.sh" "reinstall with a bundle (a missing package means the bundle's uv-cache drifted from this lockfile): $(deps_reinstall_cmd); or rebuild the bundle: bash scripts/bundle/build.sh")"
    return 0
  fi
  doctor_ok "$(bi "A11 依赖闭包" "A11 dependency closure")" \
    "$(bi "$_n 个运行期顶层包全部可导入（$_names）" "all $_n runtime top-level packages import ($_names)")"
}

# A11b · 依赖一致性：`uv pip check`（版本约束是否互相满足）
# 分级 **WARN 不 FAIL**：这是元数据级信号（装了互相不兼容的版本），导入本身可能仍然
# 通得过；硬失败留给 A11（导入失败 = 一定跑不起来）。
doctor_deps_pipcheck() {  # $1 = uv（空 ⇒ 跳过并如实说明）$2 = 实例解释器
  local _u="${1:-}" _p="${2:-}" _out="" _rc=0 _first=""
  if [ -z "$_p" ] || [ ! -x "$_p" ]; then
    return 0   # 解释器都不在：A11 已经如实报了「取不到」，这里不重复刷屏
  fi
  if [ -z "$_u" ]; then
    doctor_warn "$(bi "A11b 依赖一致性" "A11b dependency consistency")" \
      "$(bi "取不到 uv ⇒ 跳过 uv pip check（导入闭包已单独判；这里不猜）" "no uv ⇒ uv pip check skipped (the import closure is judged separately; no guessing here)")" \
      "$(bi "装 uv（或重装并带 bundle）后再跑这条" "install uv (or reinstall with a bundle) and rerun this check")"
    return 0
  fi
  _out="$("$_u" pip check --python "$_p" 2>&1)"
  _rc=$?
  if [ "$_rc" -eq 0 ]; then
    doctor_ok "$(bi "A11b 依赖一致性" "A11b dependency consistency")" \
      "$(bi "uv pip check 通过（已装包之间的版本约束互相满足）" "uv pip check passed (installed packages satisfy each other's version constraints)")"
  else
    _first="$(printf '%s' "$_out" | grep -v '^[[:space:]]*$' | head -n 2 | tr '\n' ' ')"
    doctor_warn "$(bi "A11b 依赖一致性" "A11b dependency consistency")" \
      "$(bi "uv pip check 未通过: ${_first:-（无输出）}" "uv pip check did not pass: ${_first:-(no output)}")" \
      "$(bi "按锁定清单重装依赖：$(deps_reinstall_cmd)；dev 环境用 uv sync --extra dev" "reinstall dependencies from the lockfile: $(deps_reinstall_cmd); for a dev env use uv sync --extra dev")"
  fi
}

# `doctor --deps` · 收口视图：只跑上面三条（装完 / 卸包 / 升级后的最快验证入口）
doctor_deps_main() {
  doctor_install_dir
  VENV="$INSTALL_DIR/.venv"
  VENV_PY="$VENV/bin/python"
  local _ij="$SHEPHERD_HOME/install.json" _cache="" _uv=""
  if [ -f "$_ij" ]; then
    _cache="$(awk -F'"' '/"uv_cache"/ { print $4; exit }' "$_ij" 2>/dev/null)"
  fi
  _uv="$(doctor_uv_bin)"
  printf "$(bi '\n🩺 Shepherd doctor --deps · 运行期依赖闭包（只读）\n' '\n🩺 Shepherd doctor --deps · runtime dependency closure (read-only)\n')"
  printf "$(bi '   检出: %s\n   数据: %s\n   解释器: %s\n\n' '   checkout: %s\n   data: %s\n   interpreter: %s\n\n')" \
    "$INSTALL_DIR" "$SHEPHERD_HOME" "${VENV_PY}"
  doctor_deps_cache "$_cache"
  doctor_deps_imports "$VENV_PY"
  doctor_deps_pipcheck "$_uv" "$VENV_PY"
  printf "$(bi '\n— 合计: %d FAIL · %d WARN（只读检查，未改动任何东西）\n' '\n— total: %d FAIL · %d WARN (read-only checks, nothing was changed)\n')" \
    "$DOCTOR_FAILS" "$DOCTOR_WARNS"
  if [ "$DOCTOR_FAILS" -gt 0 ]; then
    printf "$(bi '🩺 结论: 有 FAIL ⇒ 退出码 1（每行上方附修复命令；doctor 不自动修）\n' '🩺 verdict: FAIL present ⇒ exit code 1 (each line carries its fix command above; doctor never auto-fixes)\n')"
    return 1
  fi
  printf "$(bi '🩺 结论: 全绿（或仅 WARN）⇒ 退出码 0\n' '🩺 verdict: all green (or WARN only) ⇒ exit code 0\n')"
  return 0
}

doctor_main() {
  # 落点默认 = **脚本自己所在的检出**（跑的就是它，不必再告诉它）；脚本不在检出内
  # ⇒ 回落到安装器默认落点（B1 行会如实报出来）。**先定落点**：下面所有路径都由它派生。
  # （解析规则在 doctor_install_dir：`doctor --deps` 用的是同一份）
  doctor_install_dir
  VENV="$INSTALL_DIR/.venv"
  VENV_PY="$VENV/bin/python"

  local py="" fixpy="" f="" unit="" actual_name="" expected_name=""
  local pyaml="$SHEPHERD_HOME/profiles/$PROFILE/profile.yaml"
  local env_shared="$SHEPHERD_HOME/shared.env"
  local env_profile="$SHEPHERD_HOME/profiles/$PROFILE/profile.env"
  local role="" u_profile="" u_home="" u_sh="" key="" kstate=""
  local mig_dir="$INSTALL_DIR/src/shepherd/migrations" mig_count=0 sqltool=""
  local db="" val="" applied="" vout="" vrc="" h="" ws_ts="" log_recent=""
  local ddir="" ddir_perm=""
  local -a units=() dbs=() drift=()
  # G 段（出站可达性）：一行一个目标端点；`w` 行 = 端点**形态**告警（不是可达性结论）
  local g_t_lines=0 gkind="" glabel="" gscheme="" gh="" gport="" gtls="" gstyle=""
  local gtarget="" gsuffix=""

  fixpy="$VENV_PY"
  [ -x "$fixpy" ] || fixpy="python3"

  printf "$(bi '\n🩺 Shepherd doctor · 自检（只读 · 不自动修）\n' "\n🩺 Shepherd doctor · self-check (read-only · no auto-fix)\n")"
  printf "$(bi '   身份: %s（%s）\n' "   identity: %s (%s)\n")" "$PROFILE" "$(bi "${PROFILE_ORIGIN:---profile 显式给出}" "${PROFILE_ORIGIN:---profile given explicitly}")"
  printf "$(bi '   检出: %s\n' "   checkout: %s\n")" "$INSTALL_DIR"
  printf "$(bi '   数据: %s\n' "   data: %s\n")" "$SHEPHERD_HOME"
  printf "$(bi '   单元: %s\n\n' "   units: %s\n\n")" "$UNIT_DIR"

  py="$(doctor_python)"

  # ── A 环境 ──────────────────────────────────────────────────────────
  if command -v git >/dev/null 2>&1; then
    doctor_ok "A1 git" "$(git --version 2>&1 | head -n 1)"
  else
    doctor_fail "A1 git" "$(bi "未安装 git" "git is not installed")" "$(bi "apt-get install -y git（或用发行版包管理器）" "apt-get install -y git (or use your distro package manager)")"
  fi

  # A2 · 系统 python3 —— **不再是硬前提**（没有也能装：安装器用 uv 取 PY_PIN_VERSION 的托管
  # 解释器）。有则报版本（低于 3.11 也只是提醒），没有也不 FAIL。
  if command -v python3 >/dev/null 2>&1; then
    local sys_py=""
    sys_py="$(python3 -V 2>&1)"
    if python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      doctor_ok "$(bi "A2 系统 python3" "A2 system python3")" "$sys_py"
    else
      doctor_warn "$(bi "A2 系统 python3" "A2 system python3")" \
        "$(bi "$sys_py（低于 3.11）—— 不影响安装：安装器将自取 Python $PY_PIN_VERSION（uv 托管）" "$sys_py (below 3.11) — not a blocker: the installer fetches Python $PY_PIN_VERSION (uv-managed)")" ""
    fi
  else
    doctor_warn "$(bi "A2 系统 python3" "A2 system python3")" \
      "$(bi "本机无 python3 —— 不影响安装：安装器将自取 Python $PY_PIN_VERSION（uv 托管，免 sudo）" "no python3 on this host — not a blocker: the installer fetches Python $PY_PIN_VERSION (uv-managed, no sudo)")" ""
  fi

  if command -v systemctl >/dev/null 2>&1; then
    doctor_ok "$(bi "A3 用户级 systemd" "A3 user-level systemd")" "$(bi "systemctl 可用" "systemctl available")"
  else
    doctor_warn "$(bi "A3 用户级 systemd" "A3 user-level systemd")" "$(bi "无 systemctl ⇒ 服务不会常驻（其余可用）" "no systemctl ⇒ services will not stay resident (the rest still works)")" \
      "$(bi "装 systemd（或改为前台运行网关）" "install systemd (or run the gateway in the foreground)")"
  fi

  if command -v loginctl >/dev/null 2>&1; then
    if [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || true)" = "yes" ]; then
      doctor_ok "A4 linger" "$(bi "已开启（注销后用户级服务仍常驻）" "enabled (user services keep running after logout)")"
    else
      doctor_warn "A4 linger" "$(bi "未开启：注销后用户级服务会随之停止" "not enabled: user services stop when you log out")" \
        "sudo loginctl enable-linger $(id -un)"
    fi
  else
    doctor_warn "A4 linger" "$(bi "无 loginctl ⇒ 无法检查 linger（取不到）" "no loginctl ⇒ cannot check linger (unavailable)")" ""
  fi

  # A5 · uv —— 有就报版本；没有但**能自取**（本平台有产物 + 有下载工具）也不是问题：
  # 安装器会用 pinned 产物自取（免 sudo · SHA256 校验）。两条都不成立才 WARN。
  if command -v uv >/dev/null 2>&1; then
    doctor_ok "A5 uv" "$(uv --version 2>&1 | head -n 1)"
  elif uv_self_fetch_available; then
    doctor_ok "A5 uv" "$(bi "本机无 uv ⇒ 安装时将自取 uv $UV_PIN_VERSION（免 sudo · SHA256 校验）" "no uv on this host ⇒ the installer fetches uv $UV_PIN_VERSION (no sudo · SHA256 verified)")"
  else
    doctor_warn "A5 uv" "$(bi "本机无 uv 且无法自取（平台无对应产物 / 无 curl 或 wget）" "no uv and it cannot be fetched (no artifact for this platform / no curl or wget)")" "$(venv_fix_hint)"
  fi

  # A6 · **建 venv 的能力**（第 3 步的硬闸，提前到这里报）。三态：
  #   ① 有 uv（含安装时自取）⇒ 建 venv 不经 ensurepip ⇒ OK
  #   ② 无 uv 且不能自取，但 ensurepip 就位 ⇒ 回退 python3 -m venv ⇒ OK
  #   ③ 三者皆无 ⇒ FAIL（保留可复制的修复命令作最后手段）
  if command -v uv >/dev/null 2>&1; then
    doctor_ok "$(bi "A6 venv 能力" "A6 venv capability")" "$(bi "$(uv --version 2>&1 | head -n 1)（建 venv 不依赖 ensurepip）" "$(uv --version 2>&1 | head -n 1) (building a venv does not need ensurepip)")"
  elif uv_self_fetch_available; then
    doctor_ok "$(bi "A6 venv 能力" "A6 venv capability")" \
      "$(bi "无 uv ⇒ 安装时将自取 uv $UV_PIN_VERSION 建 venv（免 sudo · 不依赖 ensurepip）" "no uv ⇒ the installer fetches uv $UV_PIN_VERSION to build the venv (no sudo · no ensurepip)")"
  elif venv_ensurepip_ok; then
    doctor_ok "$(bi "A6 venv 能力" "A6 venv capability")" "$(bi "python3 -m venv 可用（ensurepip 就位）" "python3 -m venv works (ensurepip is present)")"
  else
    doctor_fail "$(bi "A6 venv 能力" "A6 venv capability")" \
      "$(bi "无 uv、无法自取（平台无对应产物 / 无 curl 或 wget）、且缺 ensurepip（python3-venv 未装）—— 第 3 步建 venv 必失败" "no uv, cannot fetch it (no artifact for this platform / no curl or wget), and ensurepip is missing (python3-venv not installed) — step 3 (venv) will fail")" \
      "$(venv_fix_hint)"
  fi

  # A8 · 内置运行时（bundle）—— 新判据（设计 §5 第 8 步）：解释器必须落在
  #      `$SHEPHERD_HOME/tools/` 下、版本 3.14.7；uv 版本 0.12.3。
  #      为什么要这一条：「解释器能跑」不等于「跑的是被钉住的那一个」—— 旧路径会把
  #      uv 托管的任意 3.14.x 装进来，版本漂移是静默的。
  #      install.json 不存在 ⇒ **WARN 不 FAIL**：那是「旧版联网安装」或没装完，如实说明，
  #      并给出能得到内置运行时的重跑命令（不把历史实例判死）。
  local ij="$SHEPHERD_HOME/install.json" ijpy="" ijpyver="" ijuv="" ijuvver="" ijcache="" ijbad=0
  if [ -f "$ij" ]; then
    ijpy="$(json_obj_str "$ij" python path)"
    ijpyver="$(json_obj_str "$ij" python version)"
    ijuv="$(json_obj_str "$ij" uv path)"
    ijuvver="$(json_obj_str "$ij" uv version)"
    ijcache="$(awk -F'"' '/"uv_cache"/ { print $4; exit }' "$ij" 2>/dev/null)"
    case "$ijpy" in
      "$SHEPHERD_HOME"/tools/*) ijbad=0 ;;
      *) ijbad=1 ;;
    esac
    if [ "$ijbad" -eq 1 ]; then
      doctor_fail "$(bi "A8 内置解释器" "A8 bundled interpreter")" \
        "$(bi "install.json 里的解释器不在实例目录下（$ijpy）—— 内置运行时必须全部落在 \$SHEPHERD_HOME/tools/" "the interpreter in install.json is outside the instance dir ($ijpy) — the bundled toolchain must live under \$SHEPHERD_HOME/tools/")" \
        "$(bi "重跑安装器并带 bundle：$(replay_install_cmd) --bundle <产物>" "rerun the installer with a bundle: $(replay_install_cmd) --bundle <artifact>")"
    elif [ -n "$ijpy" ] && [ -x "$ijpy" ]; then
      local ijreal=""
      ijreal="$("$ijpy" -V 2>&1 | head -n 1)"
      if [ "$ijreal" = "Python $PY_PIN_VERSION" ]; then
        doctor_ok "$(bi "A8 内置解释器" "A8 bundled interpreter")" "$(bi "$ijpy（$ijreal，落在 tools/ 下）" "$ijpy ($ijreal, under tools/)")"
      else
        doctor_fail "$(bi "A8 内置解释器" "A8 bundled interpreter")" \
          "$(bi "内置解释器自证为「$ijreal」，pin 要求 Python $PY_PIN_VERSION（install.json 记的是 $ijpyver）" "the bundled interpreter reports $ijreal but the pin requires Python $PY_PIN_VERSION (install.json recorded $ijpyver)")" \
          "$(bi "重装（换与该安装器同 pin 的产物）：$(replay_install_cmd) --bundle <产物>" "reinstall with an artifact matching this installer's pin: $(replay_install_cmd) --bundle <artifact>")"
      fi
    else
      doctor_fail "$(bi "A8 内置解释器" "A8 bundled interpreter")" "$(bi "install.json 指向的解释器不存在 / 不可执行（$ijpy）" "the interpreter install.json points at is missing / not executable ($ijpy)")" \
        "$(bi "重跑安装器（tools/ 被删了）：$(replay_install_cmd) --bundle <产物>" "rerun the installer (tools/ was deleted): $(replay_install_cmd) --bundle <artifact>")"
    fi
    if [ -n "$ijuv" ] && [ -x "$ijuv" ]; then
      local ijuvreal=""
      ijuvreal="$("$ijuv" --version 2>&1 | head -n 1)"
      case "$ijuvreal" in
        "uv $UV_PIN_VERSION"|"uv $UV_PIN_VERSION "*) doctor_ok "$(bi "A9 内置 uv" "A9 bundled uv")" "$(bi "$ijuv（$ijuvreal）" "$ijuv ($ijuvreal)")" ;;
        *) doctor_fail "$(bi "A9 内置 uv" "A9 bundled uv")" "$(bi "内置 uv 自证为「$ijuvreal」，pin 要求 uv $UV_PIN_VERSION" "the bundled uv reports $ijuvreal but the pin requires uv $UV_PIN_VERSION")" \
             "$(bi "重装（换与该安装器同 pin 的产物）：$(replay_install_cmd) --bundle <产物>" "reinstall with an artifact matching this installer's pin: $(replay_install_cmd) --bundle <artifact>")" ;;
      esac
    else
      doctor_fail "$(bi "A9 内置 uv" "A9 bundled uv")" "$(bi "install.json 指向的 uv 不存在 / 不可执行（$ijuv）" "the uv install.json points at is missing / not executable ($ijuv)")" \
        "$(bi "重跑安装器（tools/ 被删了）：$(replay_install_cmd) --bundle <产物>" "rerun the installer (tools/ was deleted): $(replay_install_cmd) --bundle <artifact>")"
    fi
    doctor_deps_cache "$ijcache"
  else
    doctor_warn "$(bi "A8 内置解释器" "A8 bundled interpreter")" \
      "$(bi "无 install.json ⇒ 不是内置运行时实例（旧版联网安装 / 没装完）：解释器可能不在实例目录下、版本不受 $PY_PIN_VERSION 约束" "no install.json ⇒ this is not a bundled-runtime instance (legacy online install / unfinished): the interpreter may sit outside the instance dir and is not pinned to $PY_PIN_VERSION")" \
      "$(bi "重跑安装器并带 bundle：$(replay_install_cmd) --bundle <产物>" "rerun the installer with a bundle: $(replay_install_cmd) --bundle <artifact>")"
  fi

  # A11 / A11b · 运行期依赖闭包 —— **不依赖 install.json**：bundle 实例、旧版联网实例、
  # 手工 venv 一律要过这一关。这是 issue #16 的缺口本体：A10 只证 cache **目录在**，
  # 不证「解释器里真能 import」—— 少一个包，实例照样起不来，而 doctor 全绿。
  doctor_deps_imports "$VENV_PY"
  doctor_deps_pipcheck "$(doctor_uv_bin)" "$VENV_PY"

  # A7 · 身份与落点一致性 —— 与安装器守卫**同源判据**（identity_landing_state），只读。
  #     分级 **WARN（永不 FAIL）**：错位不挡主通道（网关照跑），但**必须被看见** ——
  #     「装了却找不到服务」的常见根因正是「以另一个身份装到了另一个家」。
  #     判不出登录 home ⇒ 不判、不猜（如实说明，不编结论）。
  local il_state="" il_me="" il_lh=""
  il_state="$(identity_landing_state)"
  case "$il_state" in
    allow)
      doctor_ok "$(bi "A7 身份与落点" "A7 identity vs landing")" "$(bi "已显式放行（--allow-foreign-home）：落点按 \$HOME" "explicitly allowed (--allow-foreign-home): the landing follows \$HOME")"
      ;;
    match)
      doctor_ok "$(bi "A7 身份与落点" "A7 identity vs landing")" "$(bi "身份与落点一致（\$HOME == 登录 home: $HOME）" "identity matches landing (\$HOME == login home: $HOME)")"
      ;;
    unknown)
      doctor_ok "$(bi "A7 身份与落点" "A7 identity vs landing")" "$(bi "判不出登录 home ⇒ 不判（不猜；落点仍按 \$HOME: $HOME）" "cannot determine the login home ⇒ not judged (no guessing; the landing still follows \$HOME: $HOME)")"
      ;;
    root)
      il_me="${SUDO_USER:-}"
      if [ -n "$il_me" ] && [ "$il_me" != "root" ]; then
        doctor_warn "$(bi "A7 身份与落点" "A7 identity vs landing")" \
          "$(bi "以 root 身份运行（id -u = 0）—— 本安装器是用户级（免 sudo）：装下去会落到 /root/…，服务挂在 root 的用户管理器（登录用户侧看不到、通常无 linger ⇒ 注销即停）" "running as root (id -u = 0) — this installer is user-level (no sudo): it would land in /root/… and the service would hang off root's user manager (invisible to the login user, usually no linger ⇒ stops at logout)")" \
          "$(replay_install_cmd "sudo -u $il_me -H")"
      else
        doctor_warn "$(bi "A7 身份与落点" "A7 identity vs landing")" \
          "$(bi "以 root 身份运行（id -u = 0）—— 本安装器是用户级（免 sudo）：装下去会落到 /root/…，服务挂在 root 的用户管理器" "running as root (id -u = 0) — this installer is user-level (no sudo): it would land in /root/… and the service would hang off root's user manager")" \
          "$(replay_install_cmd) --allow-foreign-home"
      fi
      ;;
    foreign)
      il_me="$(id -un 2>/dev/null || printf '')"
      il_lh="$(login_home "$il_me")"
      doctor_warn "$(bi "A7 身份与落点" "A7 identity vs landing")" \
        "$(bi "\$HOME($HOME) != 登录 home($il_lh) ⇒ 落点跟着 \$HOME 走，服务属于 \$HOME 的用户管理器（登录用户侧 systemctl --user 看不到）" "\$HOME($HOME) != login home($il_lh) ⇒ the landing follows \$HOME and the service belongs to \$HOME's user manager (invisible to systemctl --user on the login side)")" \
        "$(replay_install_cmd "env HOME=$(printf '%q' "$il_lh")")"
      ;;
  esac

  # ── B 检出与运行环境 ────────────────────────────────────────────────
  if git -C "$INSTALL_DIR" rev-parse --show-toplevel >/dev/null 2>&1; then
    doctor_ok "$(bi "B1 检出" "B1 checkout")" "$(bi "git 检出（HEAD $(git -C "$INSTALL_DIR" rev-parse --short HEAD 2>/dev/null)）" "git checkout (HEAD $(git -C "$INSTALL_DIR" rev-parse --short HEAD 2>/dev/null))")"
    if git -C "$INSTALL_DIR" rev-parse --verify --quiet "refs/remotes/origin/main" >/dev/null 2>&1; then
      local behind=""
      behind="$(git -C "$INSTALL_DIR" rev-list --count HEAD..origin/main 2>/dev/null || printf '?')"
      if [ "$behind" = "0" ]; then
        doctor_ok "$(bi "B2 与 origin/main" "B2 vs origin/main")" "$(bi "已同步" "in sync")"
      elif [ "$behind" = "?" ]; then
        doctor_warn "$(bi "B2 与 origin/main" "B2 vs origin/main")" "$(bi "比较失败（取不到）" "comparison failed (unavailable)")" "git -C $INSTALL_DIR fetch origin"
      else
        doctor_warn "$(bi "B2 与 origin/main" "B2 vs origin/main")" "$(bi "落后 $behind 个提交（代码不是最新，可能缺修复）" "$behind commit(s) behind (the code is stale, fixes may be missing)")" \
          "$(bi "bash $INSTALL_DIR/scripts/upgrade.sh --check（确认后去掉 --check）" "bash $INSTALL_DIR/scripts/upgrade.sh --check (drop --check once confirmed)")"
      fi
    else
      doctor_warn "$(bi "B2 与 origin/main" "B2 vs origin/main")" "$(bi "本地无 origin/main 引用 ⇒ 无法比较（取不到）" "no local origin/main ref ⇒ cannot compare (unavailable)")" \
        "git -C $INSTALL_DIR fetch origin"
    fi
  else
    doctor_fail "$(bi "B1 检出" "B1 checkout")" "$(bi "$INSTALL_DIR 不是 git 检出" "$INSTALL_DIR is not a git checkout")" \
      "$(bi "bash scripts/install.sh --dir <落点> --profile $PROFILE --model <模型>（或把检出放到该落点）" "bash scripts/install.sh --dir <landing> --profile $PROFILE --model <model> (or put the checkout there)")"
  fi

  if [ -x "$VENV_PY" ]; then
    doctor_ok "$(bi "B3 解释器" "B3 interpreter")" "$(bi "$VENV_PY（$("$VENV_PY" -V 2>&1)）" "$VENV_PY ($("$VENV_PY" -V 2>&1))")"
  else
    doctor_fail "$(bi "B3 解释器" "B3 interpreter")" "$(bi "缺 $VENV_PY（venv 没建 / 被删）" "missing $VENV_PY (venv never built / deleted)")" \
      "$(bi "重跑安装器的 venv + python-deps 阶段: bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <模型>" "rerun the installer's venv + python-deps stages: bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <model>")"
  fi
  if [ -n "$py" ]; then
    doctor_ok "B4 import shepherd" "$(bi "解释器里已装好本仓库（editable）" "this repo is installed in the interpreter (editable)")"
  else
    doctor_fail "B4 import shepherd" "$(bi "解释器不能 import shepherd" "the interpreter cannot import shepherd")" \
      "$(bi "重跑安装器的 python-deps 阶段（editable 装本仓库）: bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <模型>" "rerun the installer's python-deps stage (editable install of this repo): bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <model>")"
  fi

  # B5 · CLI 入口（`command -v shepherd`）—— 本卡要消灭的形态：「装完找不到命令」
  #     （牧笛有全局 flute、Hermes 有 hermes，框架的 CLI 只在落点 venv 里）。
  #     分级 **WARN** 而非 FAIL：缺它不挡网关（主通道照常），与 C5 牧笛同一「非阻塞
  #     不进 FAIL」哲学；不通过时给**一句可复制**的修正命令（建链 + PATH，与安装器
  #     `link` 那段**同源**）。
  local cli_resolved=""
  if cli_resolved="$(command -v shepherd 2>/dev/null)" && [ -n "$cli_resolved" ]; then
    doctor_ok "$(bi "B5 CLI 入口" "B5 CLI entry")" "$(bi "shepherd 已解析: $cli_resolved" "shepherd resolves to: $cli_resolved")"
  else
    doctor_warn "$(bi "B5 CLI 入口" "B5 CLI entry")" "$(bi "shepherd 不在 PATH（command -v shepherd 取不到）" "shepherd is not on PATH (command -v shepherd finds nothing)")" \
      "$(cli_link_fix_command)"
  fi

  # ── C 身份与配置 ────────────────────────────────────────────────────
  # 只报「空 / 非空」—— **任何情况下都不打印值**（红线）。
  if [ -f "$pyaml" ]; then
    role="$(doctor_cfg "$py" "role")"
    if [ -n "$py" ]; then
      if "$py" -c '
import sys
from shepherd.config_loader import load_profile_config
load_profile_config(sys.argv[1], sys.argv[2])
' "$PROFILE" "$SHEPHERD_HOME" >/dev/null 2>&1; then
        doctor_ok "C1 profile.yaml" "$(bi "可解析${role:+（role=$role）}" "parses${role:+ (role=$role)}")"
      else
        doctor_fail "C1 profile.yaml" "$(bi "$pyaml 解析失败（YAML 语法 / 合并层出错）" "$pyaml failed to parse (YAML syntax / merge layer)")" \
          "$(bi "检查 $pyaml 与 $SHEPHERD_HOME/shared.yaml" "check $pyaml and $SHEPHERD_HOME/shared.yaml")"
      fi
    else
      doctor_warn "C1 profile.yaml" "$(bi "文件在，但无框架解释器 ⇒ 无法解析校验（取不到）" "the file exists but there is no framework interpreter ⇒ cannot validate (unavailable)")" ""
    fi
  else
    doctor_fail "C1 profile.yaml" "$(bi "身份 $PROFILE 未创建（缺 $pyaml）" "identity $PROFILE was never created (no $pyaml)")" \
      "$(bi "bash scripts/install.sh --profile $PROFILE --model <模型>" "bash scripts/install.sh --profile $PROFILE --model <model>")"
  fi

  if [ ! -f "$env_shared" ]; then
    doctor_fail "$(bi "C2 shared.env 权限" "C2 shared.env permissions")" "$(bi "缺 $env_shared" "missing $env_shared")" \
      "$(bi "重跑安装器的 config 阶段（只写键名骨架）: bash scripts/install.sh --profile $PROFILE --model <模型>" "rerun the installer's config stage (writes the key skeleton only): bash scripts/install.sh --profile $PROFILE --model <model>")"
  else
    local shared_perm=""
    shared_perm="$(stat -c '%a' "$env_shared" 2>/dev/null || printf '?')"
    if [ "$shared_perm" = "600" ]; then
      doctor_ok "$(bi "C2 shared.env 权限" "C2 shared.env permissions")" "600"
    else
      doctor_fail "$(bi "C2 shared.env 权限" "C2 shared.env permissions")" "$(bi "当前 $shared_perm（应 600：里面是凭据）" "currently $shared_perm (expected 600: it holds credentials)")" \
        "chmod 600 $env_shared"
    fi
  fi

  key="$(doctor_cfg "$py" "model.api_key_env")"
  if [ -z "$py" ]; then
    doctor_warn "$(bi "C3 模型凭据" "C3 model credentials")" "$(bi "无框架解释器 ⇒ 取不到 api_key_env 键名（取不到）" "no framework interpreter ⇒ cannot read the api_key_env key name (unavailable)")" ""
  elif [ -z "$key" ]; then
    doctor_warn "$(bi "C3 模型凭据" "C3 model credentials")" "$(bi "profile 未声明 model.api_key_env" "the profile does not declare model.api_key_env")" \
      "$(bi "在 $pyaml 声明 model.api_key_env，或重跑安装器建身份" "declare model.api_key_env in $pyaml, or rerun the installer to create the identity")"
  else
    local st_shared st_profile
    st_shared="$(doctor_env_state "$env_shared" "$key")"
    st_profile="$(doctor_env_state "$env_profile" "$key")"
    kstate="$st_shared"
    [ "$st_profile" = "filled" ] && kstate="filled"
    case "$kstate" in
      filled) doctor_ok "$(bi "C3 模型凭据" "C3 model credentials")" "$(bi "$key 已有值（shared.env: $st_shared · profile.env: $st_profile）" "$key has a value (shared.env: $st_shared · profile.env: $st_profile)")" ;;
      empty)  doctor_fail "$(bi "C3 模型凭据" "C3 model credentials")" "$(bi "$key 的值为空（未填）—— 模型调用会失败" "$key is empty (never filled in) — model calls will fail")" \
                "$(bi "往 $env_shared 里给 $key 填上值" "put a value for $key into $env_shared")" ;;
      *)      doctor_fail "$(bi "C3 模型凭据" "C3 model credentials")" "$(bi "shared.env / profile.env 里都没有键 $key" "neither shared.env nor profile.env has the key $key")" \
                "$(bi "往 $env_shared 补一行 $key=<值>" "add a line $key=<value> to $env_shared")" ;;
    esac
  fi

  key="$(doctor_cfg "$py" "deployment.feishu.app_id_env")"
  if [ -z "$py" ]; then
    doctor_warn "$(bi "C4 飞书凭据引用" "C4 Feishu credential reference")" "$(bi "无框架解释器 ⇒ 取不到 app_id_env 键名（取不到）" "no framework interpreter ⇒ cannot read the app_id_env key name (unavailable)")" ""
  elif [ -z "$key" ]; then
    doctor_ok "$(bi "C4 飞书凭据引用" "C4 Feishu credential reference")" "$(bi "profile 未声明 deployment.feishu.app_id_env（非飞书实例）" "the profile does not declare deployment.feishu.app_id_env (not a Feishu instance)")"
  else
    # `profile.env` 里有那一行**不等于**网关读得到：网关真正读的只有两种形态 ——
    #   ① systemd 经 EnvironmentFile=（shared.env → profile.env）注进来的**环境变量**；
    #   ② 凭据 JSON：feishu-creds-<profile>.json → feishu-creds.json。
    # 旧判据只看 profile.env 的键有没有值 ⇒ 假绿（文件为空却报 OK / 值在 JSON 里却报
    # 缺值）。判据统一走运行期同一个 resolver（经框架解释器），按**来源**报告。
    local csrc=""
    csrc="$("$py" -m shepherd.feishu_credentials describe --profile "$PROFILE" \
      --shepherd-home "$SHEPHERD_HOME" \
      --env-file "$env_shared" --env-file "$env_profile" 2>/dev/null || true)"
    case "$csrc" in
      env:*)
        doctor_ok "$(bi "C4 飞书凭据引用" "C4 Feishu credential reference")" \
          "$(bi "来源=环境变量 ${csrc#env:}（shared.env / profile.env 经 systemd 注入）" "source=environment variable ${csrc#env:} (shared.env / profile.env injected via systemd)")" ;;
      json:*)
        doctor_ok "$(bi "C4 飞书凭据引用" "C4 Feishu credential reference")" "$(bi "来源=凭据文件 ${csrc#json:}" "source=credential file ${csrc#json:}")" ;;
      *)
        doctor_fail "$(bi "C4 飞书凭据引用" "C4 Feishu credential reference")" \
          "$(bi "网关读不到凭据：环境变量 $key 为空，且 $SHEPHERD_HOME 下无 feishu-creds-$PROFILE.json / feishu-creds.json（网关只认这两种形态）" "the gateway cannot see credentials: env var $key is empty and $SHEPHERD_HOME holds no feishu-creds-$PROFILE.json / feishu-creds.json (only these two forms are read)")" \
          "$(bi "往 $env_profile 填 $key 与其 secret 键的值，或生成 $SHEPHERD_HOME/feishu-creds-$PROFILE.json（app_id + app_secret，chmod 600）" "fill $key and its secret key in $env_profile, or generate $SHEPHERD_HOME/feishu-creds-$PROFILE.json (app_id + app_secret, chmod 600)")" ;;
    esac
  fi

  # ── C5 牧笛（**可选组件** · A2A 消息总线）────────────────────────────
  # 未部署 / 端点不通 ⇒ **显式 WARN**（此前是静默的「未连接」）。判据分三态：
  #   platforms 未含 flute ⇒ 未部署（未启用该平台）；端点不可达 ⇒ 未连接；可达 ⇒ OK。
  # 🔴 **不得升级为 FAIL**：牧笛是可选组件，缺它不影响主通道（§7.3 / §7.5 的分级）。
  # 端点按**运行期同一口径**解析（清单默认值参与）—— 否则「有默认端点」会被误报成未部署。
  local fl_state="" fl_ep="" fl_rest="" fl_auth="" fl_host="" fl_port=""
  if [ -z "$py" ]; then
    doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "无框架解释器 ⇒ 取不到端点（取不到）—— A2A 不可用（可选组件，见 README）" "no framework interpreter ⇒ cannot read the endpoint (unavailable) — A2A unavailable (optional component, see README)")" ""
  else
    fl_state="$(doctor_flute_state "$py")"
    case "$fl_state" in
      disabled)
        doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "未部署（platforms 未含 flute）—— A2A 不可用（可选组件，见 README）" "not deployed (platforms has no flute) — A2A unavailable (optional component, see README)")" \
          "$(flute_retry_command)" ;;
      endpoint=*)
        fl_ep="${fl_state#endpoint=}"
        # 只取 authority 段（路径不参与探测）：scheme://host[:port][/path]
        fl_rest="${fl_ep#*://}"; fl_auth="${fl_rest%%/*}"
        fl_host="${fl_auth%%:*}"
        case "$fl_auth" in
          *:*) fl_port="${fl_auth##*:}" ;;
          *)   case "$fl_ep" in https://*) fl_port=443 ;; *) fl_port=80 ;; esac ;;
        esac
        if [ -z "$fl_host" ]; then
          doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "端点取不出主机名: $fl_ep —— A2A 不可用（见 README）" "cannot extract a host from the endpoint: $fl_ep — A2A unavailable (see README)")" \
            "$(flute_retry_command)"
        elif command -v getent >/dev/null 2>&1 && ! doctor_dns "$fl_host"; then
          doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "端点主机名解析失败: $fl_host（$fl_ep）—— A2A 不可用（见 README）" "endpoint host does not resolve: $fl_host ($fl_ep) — A2A unavailable (see README)")" \
            "$(flute_retry_command)"
        elif ! doctor_tcp "$fl_host" "$fl_port"; then
          doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "端点不可达 $fl_host:$fl_port —— A2A 不可用（未启动 / 未监听，见 README）" "endpoint unreachable $fl_host:$fl_port — A2A unavailable (not running / not listening, see README)")" \
            "$(bi "启动牧笛，或重新部署: $(flute_retry_command)" "start Flute, or redeploy it: $(flute_retry_command)")"
        else
          doctor_ok "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "端点可达 $fl_host:$fl_port（$fl_ep）" "endpoint reachable $fl_host:$fl_port ($fl_ep)")"
        fi ;;
      endpoint-missing)
        doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "取不到端点（deployment.flute.endpoint 缺失且无默认值）—— A2A 不可用（见 README）" "no endpoint (deployment.flute.endpoint missing and no default) — A2A unavailable (see README)")" \
          "$(flute_retry_command)" ;;
      *)
        doctor_warn "$(bi "C5 牧笛" "C5 Flute (A2A)")" "$(bi "配置读不到 ⇒ 取不到端点（取不到）—— A2A 不可用（见 README）" "configuration unreadable ⇒ no endpoint (unavailable) — A2A unavailable (see README)")" "" ;;
    esac
  fi

  # ── C6–C8 身份物料（agent.json / 注册口令 / uid 唯一）—— **只 WARN，不 FAIL** ──
  # 为什么单列一组：注册决定的是**跨机通信**（uid / handle / agent_key），不是主通道。
  # 未注册时网关照跑（`agent_id` 有 legacy 兜底）⇒ 一律 WARN；但「有端点却缺物料」会让
  # A2A **静默**不可用 —— 必须被看见，并给一行可复制的下一步。
  # 判据与客户端 `shepherd.identity` 同一口径（uid = 16 位 Crockford Base32、文件 0600、
  # 口令是实例级 0600 文件），但**不 import 它**：doctor 不许因依赖缺失而崩（D11），
  # 故这里只读文件 + 正则；绝不打印口令值（只报空 / 非空）。
  local aj="$SHEPHERD_HOME/profiles/$PROFILE/agent.json"
  local inv="$SHEPHERD_HOME/agent-invite"
  local aj_uid="" aj_perm="" inv_perm="" ep_configured=0 restart_hint=""
  case "${fl_state:-}" in
    endpoint=*|endpoint-missing) ep_configured=1 ;;
  esac
  restart_hint="$(doctor_restart_hint)"

  if [ -f "$aj" ]; then
    aj_uid="$(doctor_json_str "$aj" uid)"
    aj_perm="$(stat -c '%a' "$aj" 2>/dev/null || printf '?')"
    if [ -z "$aj_uid" ]; then
      doctor_warn "C6 agent.json" \
        "$(bi "没有 uid（首次启动才会写入；或文件被手工改坏）" "no uid (written on the first start; or the file was hand-edited)")" "$restart_hint"
    elif ! printf '%s' "$aj_uid" | grep -Eq '^[0-9A-HJKMNP-TV-Z]{16}$'; then
      doctor_warn "C6 agent.json" \
        "$(bi "uid 形状不合格（$aj_uid）—— 合法值是 16 位 Crockford Base32（不含 I / L / O / U）" "uid has the wrong shape ($aj_uid) — expected 16 chars of Crockford Base32 (no I / L / O / U)")" \
        "$(bi "删掉后重启网关重新注册: rm -f $aj && $restart_hint" "delete it and restart the gateway to re-register: rm -f $aj && $restart_hint")"
    elif [ "$aj_perm" != "600" ]; then
      doctor_warn "C6 agent.json" \
        "$(bi "权限 $aj_perm（应 600：文件里有出站凭据 agent_key）" "permissions $aj_perm (expected 600: the file holds the outbound credential agent_key)")" "chmod 600 $aj"
    else
      doctor_ok "C6 agent.json" "$(bi "uid $aj_uid · 权限 600" "uid $aj_uid · permissions 600")"
    fi
  elif [ "$ep_configured" -eq 1 ]; then
    # 有端点 = 跨机通信是部署意图 ⇒ 缺哪一项都说清（agent.json / agent-invite）
    if [ -s "$inv" ]; then
      doctor_warn "C6 agent.json" \
        "$(bi "未注册（无 agent.json）—— 跨机通信不可用；口令已就位 ⇒ 重启网关即自动注册" "not registered (no agent.json) — cross-host messaging unavailable; the invite token is in place ⇒ restarting the gateway registers automatically")" "$restart_hint"
    else
      doctor_warn "C6 agent.json" \
        "$(bi "未注册（无 agent.json）—— 跨机通信不可用；还缺 agent-invite（注册口令）" "not registered (no agent.json) — cross-host messaging unavailable; agent-invite (the registration token) is also missing")" \
        "$(bi "printf '%s\\n' <邀请码> > $inv && chmod 600 $inv，然后 $restart_hint" "printf '%s\\n' <invite-token> > $inv && chmod 600 $inv, then $restart_hint")"
    fi
  else
    doctor_ok "C6 agent.json" "$(bi "未注册（无 agent.json）—— 未启用牧笛 ⇒ 不需要跨机身份" "not registered (no agent.json) — Flute is off ⇒ no cross-host identity is needed")"
  fi

  if [ -f "$inv" ]; then
    inv_perm="$(stat -c '%a' "$inv" 2>/dev/null || printf '?')"
    if [ ! -s "$inv" ]; then
      doctor_warn "$(bi "C7 注册口令" "C7 registration token")" "$(bi "空文件 $inv（首次注册会读不到口令）" "$inv is empty (the first registration would read no token)")" \
        "$(bi "printf '%s\\n' <邀请码> > $inv && chmod 600 $inv" "printf '%s\\n' <invite-token> > $inv && chmod 600 $inv")"
    elif [ "$inv_perm" != "600" ]; then
      doctor_warn "$(bi "C7 注册口令" "C7 registration token")" "$(bi "权限 $inv_perm（应 600：里面是邀请码）" "permissions $inv_perm (expected 600: it holds the invite token)")" "chmod 600 $inv"
    else
      doctor_ok "$(bi "C7 注册口令" "C7 registration token")" "$(bi "$inv（0600 · 非空 · 值不回显）" "$inv (0600 · non-empty · the value is never echoed)")"
    fi
  elif [ "$ep_configured" -eq 1 ] && [ ! -f "$aj" ]; then
    doctor_warn "$(bi "C7 注册口令" "C7 registration token")" \
      "$(bi "缺 $inv —— 有牧笛端点却没有注册口令 ⇒ 首次启动无法注册（跨机通信不可用）" "missing $inv — a Flute endpoint is configured but there is no registration token ⇒ the first start cannot register (cross-host messaging unavailable)")" \
      "$(bi "printf '%s\\n' <邀请码> > $inv && chmod 600 $inv" "printf '%s\\n' <invite-token> > $inv && chmod 600 $inv")"
  elif [ "$ep_configured" -eq 1 ]; then
    doctor_ok "$(bi "C7 注册口令" "C7 registration token")" "$(bi "未配置（已注册 ⇒ 不再需要；要换身份时再写）" "not configured (already registered ⇒ no longer needed; write it again to switch identity)")"
  else
    doctor_ok "$(bi "C7 注册口令" "C7 registration token")" "$(bi "未配置（未启用牧笛 ⇒ 不需要）" "not configured (Flute is off ⇒ not needed)")"
  fi

  local dup_uids=""
  dup_uids="$(doctor_duplicate_uids)"
  if [ -n "$dup_uids" ]; then
    doctor_warn "$(bi "C8 uid 唯一" "C8 unique uid")" \
      "$(bi "同一实例里有 profile 共用同一 uid（复制目录的典型后果）: $(printf '%s' "$dup_uids" | tr '\n' ';')" "profiles in this instance share one uid (typical of copied directories): $(printf '%s' "$dup_uids" | tr '\n' ';')")" \
      "$(bi "删掉复制来的 agent.json（rm -f $SHEPHERD_HOME/profiles/<被复制的>/agent.json）后重启，让各自注册" "delete the copied agent.json (rm -f $SHEPHERD_HOME/profiles/<copied>/agent.json) and restart so each registers on its own")"
  else
    doctor_ok "$(bi "C8 uid 唯一" "C8 unique uid")" "$(bi "各 profile 的 uid 互不相同（或未注册）" "every profile has its own uid (or is unregistered)")"
  fi

  # ── C9 / C10 · 模型窗口来源 + 压缩触发点（设计 §2.3：三个数都要能查）──
  # 委托框架：窗口解析与压缩策略的唯一算子都在 shepherd/context/window.py，
  # 这里**不重算**任何数字（bash 里再抄一份 = 第二份真相）。
  local ctx_facts="" win_source="" win_desc="" trig_desc=""
  if [ -n "$py" ]; then
    ctx_facts="$("$py" -c '
import sys
from shepherd.config_loader import load_profile_config
from shepherd.context.window import compression_policy, resolve_context_window
cfg = load_profile_config(sys.argv[1], sys.argv[2])
lang = sys.argv[3] if len(sys.argv) > 3 else "zh"
w = resolve_context_window(cfg, warn=lambda _m: None)
p = compression_policy(cfg, window=w)
print(w.source)
if lang == "en":
    src = {"explicit": "explicitly declared", "catalog": "model catalog",
           "family": "model family", "fallback": "fallback default"}.get(w.source, w.source)
    print("%s · %s tokens" % (src, format(w.context_length, ",")))
    print("%s · threshold %.2f→%.2f · triggers at %s tokens"
          % ("compression on" if p.enabled else "compression off",
             p.threshold, p.effective_threshold, format(p.threshold_tokens, ",")))
else:
    print(w.describe())
    print(("压缩开" if p.enabled else "压缩关")
          + " · 阈值 %.2f→%.2f · 触发点 %s tokens"
          % (p.threshold, p.effective_threshold, format(p.threshold_tokens, ",")))
' "$PROFILE" "$SHEPHERD_HOME" "$INSTALL_LANG" 2>/dev/null)"
  fi
  win_source="$(printf '%s\n' "$ctx_facts" | sed -n 1p)"
  win_desc="$(printf '%s\n' "$ctx_facts" | sed -n 2p)"
  trig_desc="$(printf '%s\n' "$ctx_facts" | sed -n 3p)"
  if [ -z "$win_desc" ]; then
    doctor_warn "$(bi "C9 模型窗口" "C9 model window")" "$(bi "无框架解释器 / 配置读不到 ⇒ 取不到窗口来源（取不到）" "no framework interpreter / unreadable config ⇒ window source unavailable (unavailable)")" ""
    doctor_warn "$(bi "C10 压缩触发点" "C10 compression trigger")" "$(bi "同上 ⇒ 取不到触发点（取不到）" "same ⇒ trigger point unavailable (unavailable)")" ""
  else
    case "$win_source" in
      fallback|family)
        doctor_warn "$(bi "C9 模型窗口" "C9 model window")" "$(bi "$win_desc（未核验 ⇒ 推断值）" "$win_desc (unverified ⇒ inferred value)")" \
          "$(bi "在 profile.yaml 显式声明 model.context_length，确认后置 model.context_length_verified: true" "declare model.context_length in profile.yaml explicitly, then set model.context_length_verified: true once confirmed")"
        ;;
      *)
        doctor_ok "$(bi "C9 模型窗口" "C9 model window")" "$win_desc"
        ;;
    esac
    doctor_ok "$(bi "C10 压缩触发点" "C10 compression trigger")" "$trig_desc"
  fi

  # ── C11 · 明文凭据扫（D5：密钥只许写 *_env 引用）──────────────────────
  # 扫**所有** profile（不只本身份）：明文令牌随备份 / ``git diff`` / 任何一次
  # ``cat profile.yaml`` 外泄，泄漏面跨 profile 都算数。
  # 🔴 **只报 profile 名与键路径，值一律不打印**（D14：env 只报空 / 非空）。
  local cred_all="" cred_hits="" cred_unreadable=""
  cred_all="$(doctor_plaintext_credentials "$py")"
  cred_hits="$(printf '%s\n' "$cred_all" | awk -F'\t' 'NF > 1 && $1 !~ /^!/ { print $1 ":" $2 }' | sort -u | tr '\n' ' ')"
  cred_unreadable="$(printf '%s\n' "$cred_all" | awk '/^!/ { n++ } END { print n + 0 }')"
  [ "$cred_unreadable" = "0" ] && cred_unreadable=""
  if [ -n "${cred_hits// /}" ]; then
    doctor_warn "$(bi "C11 明文凭据" "C11 plaintext credentials")" \
      "$(bi "profile.yaml 里有明文凭据（随备份 / git diff / cat 外泄）: ${cred_hits% }" "profile.yaml holds plaintext credentials (they leak via backups / git diff / cat): ${cred_hits% }")" \
      "$(bi "改成引用：配置里写 <本键>_env: <变量名>，值搬进 profiles/<id>/profile.env（chmod 600）后删明文键" "switch to a reference: write <key>_env: <var-name> in the config, move the value into profiles/<id>/profile.env (chmod 600), then delete the plaintext key")"
  else
    doctor_ok "$(bi "C11 明文凭据" "C11 plaintext credentials")" \
      "$(bi "未发现明文凭据（profiles/*/profile.yaml${cred_unreadable:+，另 $cred_unreadable 份解析不了}）" "no plaintext credentials found (profiles/*/profile.yaml${cred_unreadable:+, $cred_unreadable more could not be parsed})")"
  fi

  # ── D 服务 ──────────────────────────────────────────────────────────
  while IFS= read -r f; do [ -n "$f" ] && units+=("$f"); done < <(doctor_units_for_profile)
  # 「同一身份的多个单元 = 双连风险」只对**跑网关的**单元成立。可选组件上线后，同一个
  # 身份下合法地存在第二个单元：`shepherd-web.service` 跑的是网页通道
  # （`-m shepherd.plugins.platforms.web.runner`，只装配 WebAdapter、不连飞书）。
  # 按 **ExecStart 的内容**分流（不按文件名判：文件名恰恰可能是被检查的对象），把网页端
  # 单元从双连判据里摘出去 —— 否则「照 deploy/README §3 起了网页端」会被判成双连 FAIL，
  # 恰好把 D7 要报的缺口盖住（同一个身份下两个进程，一个连飞书、一个起 HTTP）。
  local -a gw_units=() web_units=()
  for f in ${units[@]+"${units[@]}"}; do
    if doctor_unit_key "$f" ExecStart 2>/dev/null | grep -q 'plugins\.platforms\.web\.runner'; then
      web_units+=("$f")
    else
      gw_units+=("$f")
    fi
  done
  if [ "${#gw_units[@]}" -eq 0 ]; then
    doctor_fail "$(bi "D1 单元" "D1 unit")" "$(bi "未找到身份 $PROFILE 的网关单元（$UNIT_DIR 下无声明 SHEPHERD_PROFILE=$PROFILE 的 .service，或其中只有网页端单元）" "no gateway unit for identity $PROFILE ($UNIT_DIR holds no .service declaring SHEPHERD_PROFILE=$PROFILE, or only the web unit)")" \
      "$(bi "bash scripts/install.sh --profile $PROFILE --model <模型>" "bash scripts/install.sh --profile $PROFILE --model <model>")"
  elif [ "${#gw_units[@]}" -gt 1 ]; then
    doctor_fail "$(bi "D1 单元" "D1 unit")" "$(bi "同一身份有多个网关单元（双连风险）: $(printf '%s ' "${gw_units[@]##*/}")" "several gateway units for one identity (double-connect risk): $(printf '%s ' "${gw_units[@]##*/}")")" \
      "$(bi "只保留一个：systemctl --user disable --now <多余的那个>" "keep only one: systemctl --user disable --now <the-extra-one>")"
  else
    unit="${gw_units[0]}"
    actual_name="${unit##*/}"
    if [ "${#web_units[@]}" -gt 0 ]; then
      doctor_ok "$(bi "D1 单元" "D1 unit")" "$(bi "$actual_name（另有网页端单元 $(printf '%s ' "${web_units[@]##*/}")—— 跑网页通道，不计入双连判据）" "$actual_name (plus the web unit $(printf '%s ' "${web_units[@]##*/}")— it serves the web channel and is not part of the double-connect check)")"
    else
      doctor_ok "$(bi "D1 单元" "D1 unit")" "$actual_name"
    fi
  fi

  if [ -n "$unit" ]; then
    # D2 · 单元名与角色 —— 判据**委托生成器**（`service_unit name-check`）：
    # 规范名 / 历史 `-gateway` 形态（认得，D5c 报风格漂移）/ 与角色冲突（FAIL）。
    # 不在这里重抄命名规则：线上六个单元是历史命名，把「认得」判成 FAIL 只会天天误报；
    # 反过来，管理员跑在 `shepherd-<p>.service` 下仍是真错位，必须 FAIL。
    if [ -z "$py" ]; then
      doctor_warn "$(bi "D2 单元名与角色" "D2 unit name vs role")" "$(bi "无框架解释器 ⇒ 无法派生期望单元名（实际: $actual_name，取不到）" "no framework interpreter ⇒ cannot derive the expected unit name (actual: $actual_name, unavailable)")" ""
    else
      d2_out="$("$py" -m shepherd.deploy.service_unit name-check \
        --profile "$PROFILE" --repo "$INSTALL_DIR" --venv "$VENV" \
        --home "$HOME" --shepherd-home "$SHEPHERD_HOME" --unit-dir "$UNIT_DIR" \
        --actual "$actual_name" 2>/dev/null)"
      d2_state="$(printf '%s\n' "$d2_out" | sed -n 1p)"
      d2_detail="$(printf '%s\n' "$d2_out" | sed -n 2p)"
      # 生成器（service_unit name-check）的「人话」只有中文 ⇒ en 模式按状态字自己成句
      # （状态集由框架固定：ok / legacy / mismatch，见 NAME_* 常量）。
      local d2_msg="$d2_detail"
      if lang_is_en; then
        case "$d2_state" in
          ok)       d2_msg="$actual_name matches the name derived from the role" ;;
          legacy)   d2_msg="$actual_name is a legacy unit name for this role (recognised, not a generator artifact)" ;;
          mismatch) d2_msg="$actual_name does not match the name derived from the role" ;;
          *)        d2_msg="no verdict (state=${d2_state:-no output}; actual: $actual_name)" ;;
        esac
      fi
      case "$d2_state" in
        ok|legacy)
          doctor_ok "$(bi "D2 单元名与角色" "D2 unit name vs role")" "$d2_msg" ;;
        mismatch)
          doctor_fail "$(bi "D2 单元名与角色" "D2 unit name vs role")" "$d2_msg" \
            "$(bi "按角色重渲染单元名：bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <模型>（已 enabled 的旧名需先 systemctl --user disable --now $actual_name）" "re-render the unit name for the role: bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <model> (an enabled old name needs systemctl --user disable --now $actual_name first)")" ;;
        *)
          doctor_warn "$(bi "D2 单元名与角色" "D2 unit name vs role")" "$(bi "取不到结论（${d2_state:-无输出}${d2_detail:+: $d2_detail}；实际: $actual_name）" "no verdict (state=${d2_state:-no output}; actual: $actual_name)")" "" ;;
      esac
    fi

    if [ "$UNIT_DIR" = "$HOME/.config/systemd/user" ] && command -v systemctl >/dev/null 2>&1; then
      if systemctl --user is-enabled "$actual_name" >/dev/null 2>&1; then
        doctor_ok "$(bi "D3 启用态" "D3 enabled state")" "enabled"
      else
        doctor_warn "$(bi "D3 启用态" "D3 enabled state")" "$(bi "未 enable（开机/登录不会自动拉起）" "not enabled (it will not start at boot / login)")" \
          "systemctl --user enable --now $actual_name"
      fi
      local act=""
      act="$(systemctl --user is-active "$actual_name" 2>/dev/null || true)"
      if [ "$act" = "active" ]; then
        doctor_ok "$(bi "D4 运行态" "D4 running state")" "active"
      else
        doctor_warn "$(bi "D4 运行态" "D4 running state")" "$(bi "未运行（is-active: ${act:-unknown}）" "not running (is-active: ${act:-unknown})")" \
          "systemctl --user start $actual_name"
      fi
    else
      if doctor_unit_enabled_fs "$actual_name"; then
        doctor_ok "$(bi "D3 启用态" "D3 enabled state")" "$(bi "enabled（按 $UNIT_DIR 下的 .wants 链接判定）" "enabled (judged from the .wants links under $UNIT_DIR)")"
      else
        doctor_warn "$(bi "D3 启用态" "D3 enabled state")" "$(bi "未 enable（$UNIT_DIR 下无 .wants 链接）" "not enabled (no .wants link under $UNIT_DIR)")" \
          "systemctl --user enable --now $actual_name"
      fi
      doctor_warn "$(bi "D4 运行态" "D4 running state")" "$(bi "unit-dir 被重定向 ⇒ 无从判定 systemd 运行态（取不到）" "unit-dir is redirected ⇒ cannot judge the systemd run state (unavailable)")" ""
    fi

    u_profile="$(doctor_unit_var "$unit" SHEPHERD_PROFILE)"
    u_home="$(doctor_unit_var "$unit" HOME)"
    u_sh="$(doctor_unit_var "$unit" SHEPHERD_HOME)"
    # 只钉 HOME 不钉 SHEPHERD_HOME **不等于**漂移：框架从 HOME 派生 $HOME/.shepherd。
    # 所以判据是「单元会解析出的 SHEPHERD_HOME」与实际是否一致（§7.4）：
    #   钉了 SHEPHERD_HOME ⇒ 用它；否则钉了 HOME ⇒ 用 $HOME/.shepherd；
    #   都没钉 ⇒ 服务管理器给用户的 HOME ⇒ 用 $HOME/.shepherd。
    if [ -n "$u_sh" ]; then
      eff_sh="${u_sh%/}"
    elif [ -n "$u_home" ]; then
      eff_sh="${u_home%/}/.shepherd"
    else
      eff_sh="${HOME%/}/.shepherd"
    fi
    actual_sh="${SHEPHERD_HOME%/}"
    drift=()
    [ -n "$u_profile" ] && [ "$u_profile" != "$PROFILE" ] \
      && drift+=("$(bi "SHEPHERD_PROFILE=$u_profile（期望 $PROFILE）" "SHEPHERD_PROFILE=$u_profile (expected $PROFILE)")")
    [ -n "$u_home" ] && [ "${u_home%/}" != "${HOME%/}" ] \
      && drift+=("$(bi "HOME=$u_home（实际 $HOME）" "HOME=$u_home (actual $HOME)")")
    [ "$eff_sh" != "$actual_sh" ] \
      && drift+=("$(bi "SHEPHERD_HOME 单元口径=$eff_sh（实际 $actual_sh）" "SHEPHERD_HOME in the unit=$eff_sh (actual $actual_sh)")")
    if [ "${#drift[@]}" -gt 0 ]; then
      doctor_fail "$(bi "D5 单元变量" "D5 unit variables")" "$(bi "与实际不一致（§7.4 静默陷阱）: $(printf '%s；' "${drift[@]}")" "differs from reality (the §7.4 silent trap): $(printf '%s; ' "${drift[@]}")")" \
        "$(bi "bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <模型>（重渲染 unit）" "bash scripts/install.sh --dir $INSTALL_DIR --profile $PROFILE --model <model> (re-render the unit)")"
    elif [ -n "$u_sh" ]; then
      doctor_ok "$(bi "D5 单元变量" "D5 unit variables")" "$(bi "SHEPHERD_PROFILE / HOME / SHEPHERD_HOME 与实际一致" "SHEPHERD_PROFILE / HOME / SHEPHERD_HOME match reality")"
    else
      doctor_ok "$(bi "D5 单元变量" "D5 unit variables")" "$(bi "SHEPHERD_PROFILE / HOME 一致（SHEPHERD_HOME 未钉，单元按 \$HOME/.shepherd 派生 = $actual_sh）" "SHEPHERD_PROFILE / HOME match (SHEPHERD_HOME is not pinned, so the unit derives \$HOME/.shepherd = $actual_sh)")"
    fi

    # D5b · ExecStartPost 的解释器（**只 WARN，不 FAIL**）——
    # 判据：已装单元的 `ExecStartPost` 解释器必须是**该实例自己的 venv 解释器**。
    # 为什么这算「服务面」而不是「播报面」：`Type=simple` 下 `ExecStartPost` 非零退出
    # 会把**整个单元**判 failed 并杀掉主进程（2026-12-03 实测：单元 failed、服务掉线
    # 约 70 秒）。而这次是「生成器早就是 venv，线上 unit 是旧产物」——只有漂移检查
    # 能发现，§7.6 因此新增这一项。
    # 判据**委托生成器**（`service_unit check-notify`，单一真源），它自己按 systemd
    # 语义合并主文件 + `<unit>.d/*.conf`（空赋值清零）—— 所以才看得见 drop-in 的覆盖。
    if [ -z "$py" ]; then
      doctor_warn "$(bi "D5b 播报解释器" "D5b announcement interpreter")" "$(bi "无框架解释器 ⇒ 取不到期望解释器（取不到）" "no framework interpreter ⇒ expected interpreter unavailable (unavailable)")" ""
    else
      local d5b_state="" d5b_detail="" d5b_out=""
      d5b_out="$("$py" -m shepherd.deploy.service_unit check-notify \
        --profile "$PROFILE" --repo "$INSTALL_DIR" --venv "$VENV" \
        --home "$HOME" --shepherd-home "$SHEPHERD_HOME" --unit-dir "$UNIT_DIR" \
        --unit "$unit" 2>/dev/null)"
      d5b_state="$(printf '%s\n' "$d5b_out" | sed -n 1p)"
      d5b_detail="$(printf '%s\n' "$d5b_out" | sed -n 2p)"
      # check-notify 的「人话」只有中文 ⇒ en 模式按状态字自己成句（状态集见 NOTIFY_* 常量）。
      local d5b_msg="$d5b_detail"
      if lang_is_en; then
        case "$d5b_state" in
          ok)    d5b_msg="every announcement ExecStartPost points at the venv interpreter" ;;
          none)  d5b_msg="the unit has no announcement ExecStartPost (custom shape)" ;;
          drift) d5b_msg="an announcement ExecStartPost does not point at the venv interpreter (the helper would miss dependencies)" ;;
          *)     d5b_msg="no verdict (state=${d5b_state:-no output})" ;;
        esac
      fi
      case "$d5b_state" in
        ok|none)
          doctor_ok "$(bi "D5b 播报解释器" "D5b announcement interpreter")" "$d5b_msg" ;;
        drift)
          doctor_warn "$(bi "D5b 播报解释器" "D5b announcement interpreter")" "$d5b_msg" \
            "$fixpy -m shepherd.deploy.service_unit install --profile $PROFILE --repo $INSTALL_DIR --venv $VENV --force && systemctl --user daemon-reload && systemctl --user restart $actual_name" ;;
        *)
          doctor_warn "$(bi "D5b 播报解释器" "D5b announcement interpreter")" "$(bi "取不到结论（${d5b_state:-无输出}${d5b_detail:+: $d5b_detail}）" "no verdict (state=${d5b_state:-no output})")" "" ;;
      esac
    fi

    # D5c · 单元**产物**漂移（逐 profile，**只 WARN，不 FAIL**）——
    # 判据：线上单元的「名字 + ExecStartPost 解释器」应当与生成器产物一致。
    # 为什么不能只看本 profile：`D2` 只判本身份的名字、`D5b` 只判本身份的解释器 ——
    # 2026-12 的事故正是「单 profile 验收覆盖不到命名分叉」：线上六个单元全叫
    # `shepherd-<p>-gateway.service`，而验收只在管理员身上跑过一次。所以这里**扫全部
    # profile**（行协议由 `service_unit audit` 给：状态<TAB>profile<TAB>期望名<TAB>实际名<TAB>人话）。
    # 委托 Python：命名派生、身份认领（按 unit 里声明的 SHEPHERD_PROFILE）、解释器判据
    # 全在生成器一个地方，bash 不重抄（§7.6 的「委托既有真源」）。
    if [ -z "$py" ]; then
      doctor_warn "$(bi "D5c 单元产物" "D5c unit artifacts")" "$(bi "无框架解释器 ⇒ 取不到逐 profile 的产物比对（取不到）" "no framework interpreter ⇒ per-profile artifact comparison unavailable (unavailable)")" ""
    else
      local d5c_out="" d5c_drift="" d5c_first="" d5c_missing=0 d5c_undeployed=0 d5c_ok=0
      local d5c_state="" d5c_profile="" d5c_expected="" d5c_actual="" d5c_detail=""
      d5c_out="$("$py" -m shepherd.deploy.service_unit audit \
        --repo "$INSTALL_DIR" --venv "$VENV" --home "$HOME" \
        --shepherd-home "$SHEPHERD_HOME" --unit-dir "$UNIT_DIR" 2>/dev/null)"
      if [ -z "$d5c_out" ]; then
        doctor_warn "$(bi "D5c 单元产物" "D5c unit artifacts")" \
          "$(bi "没有可比的 profile（$SHEPHERD_HOME/profiles 下无 profile.yaml，单元目录里也无声明身份的单元）" "no profile to compare ($SHEPHERD_HOME/profiles holds no profile.yaml and no unit declares an identity)")" ""
      else
        while IFS="$(printf '\t')" read -r d5c_state d5c_profile d5c_expected d5c_actual d5c_detail; do
          case "$d5c_state" in
            drift)
              # audit 的「人话」字段只有中文 ⇒ en 模式改用机器字段（期望名 / 实际名）。
              if lang_is_en; then
                d5c_drift="${d5c_drift}${d5c_profile}: expected ${d5c_expected:-?} / actual ${d5c_actual:-?}; "
              else
                d5c_drift="${d5c_drift}${d5c_profile}：${d5c_detail}；"
              fi
              [ -n "$d5c_first" ] || d5c_first="$d5c_profile" ;;
            missing) d5c_missing=$((d5c_missing + 1)) ;;
            not_deployed) d5c_undeployed=$((d5c_undeployed + 1)) ;;
            ok) d5c_ok=$((d5c_ok + 1)) ;;
          esac
        done <<< "$d5c_out"
        if [ -n "$d5c_drift" ]; then
          doctor_warn "$(bi "D5c 单元产物" "D5c unit artifacts")" \
            "$(bi "生成器产物与线上单元不一致: $d5c_drift" "generator output and live units disagree: $d5c_drift")" \
            "$(bi "$fixpy -m shepherd.deploy.service_unit install --profile $d5c_first --repo $INSTALL_DIR --venv $VENV --dry-run（先预览；换名会把旧单元一起停用，属高风险操作，别自动做）" "$fixpy -m shepherd.deploy.service_unit install --profile $d5c_first --repo $INSTALL_DIR --venv $VENV --dry-run (preview first; renaming also disables the old unit, which is high risk — do not automate it)")"
        elif [ "$d5c_missing" -gt 0 ]; then
          # 有就绪标记 ⇒ 这个身份确实跑过，单元不见了就是真缺口（被删 / 被改成别的名字）。
          doctor_warn "$(bi "D5c 单元产物" "D5c unit artifacts")" \
            "$(bi "$d5c_missing 个 profile 有就绪标记但找不到声明自己的网关单元（曾启动过，单元被删或改名）" "$d5c_missing profile(s) have a ready marker but no gateway unit declares them (started once, unit deleted or renamed)")" \
            "$(bi "systemctl --user list-unit-files 'shepherd-*' 对照 $SHEPHERD_HOME/profiles/*/gateway.ready.json" "compare systemctl --user list-unit-files 'shepherd-*' with $SHEPHERD_HOME/profiles/*/gateway.ready.json")"
        else
          local d5c_note=""
          [ "$d5c_undeployed" -gt 0 ] && d5c_note="$(bi "；$d5c_undeployed 个 profile 未部署（无单元、无就绪标记，如模板 profile）" "; $d5c_undeployed profile(s) are not deployed (no unit, no ready marker, e.g. a template profile)")"
          doctor_ok "$(bi "D5c 单元产物" "D5c unit artifacts")" "$(bi "$d5c_ok 个 profile 的单元名与解释器都与生成器产物一致$d5c_note" "$d5c_ok profile(s) match the generator's unit names and interpreters$d5c_note")"
        fi
      fi
    fi

    # D6 · 部署路径自检（实例自包含）—— 只 WARN，不 FAIL。
    # 判据：unit 的 ExecStart / WorkingDirectory 与扩展变量（WEB_UI_DIR /
    # SHEPHERD_VERTICAL）都只允许落在 $SHEPHERD_HOME 之内。落在外面说明「这台实例
    # 仍在跑工作区（开发检出）」—— 迁移期的常态，不挡主通道，但必须被看见：
    # 开发时改一行代码就影响生产，正是「工作区 ≠ 实例」要消灭的形态（§7.4）。
    # 输出要能**直接抄下来改**：给一条按实例路径重渲染 unit 的命令 + 一条装扩展的命令。
    local d6_tok="" d6_off=() d6_env_off=() d6_exec="" d6_wd="" d6_web="" d6_vert=""
    local d6_self="" d6_repo="" d6_fix_unit="" d6_fix_web="" d6_fix_vert=""
    d6_exec="$(doctor_unit_key "$unit" ExecStart)"
    d6_wd="$(doctor_unit_key "$unit" WorkingDirectory)"
    for d6_tok in $d6_exec $d6_wd; do
      [ -n "$d6_tok" ] || continue
      case "$d6_tok" in /*) ;; *) continue ;; esac   # 只判绝对路径
      doctor_path_within "$d6_tok" "${SHEPHERD_HOME%/}" && continue
      d6_off+=("$d6_tok")
    done
    d6_web="$(doctor_unit_var "$unit" WEB_UI_DIR)"
    d6_vert="$(doctor_unit_var "$unit" SHEPHERD_VERTICAL)"
    if [ -n "$d6_web" ] && ! doctor_path_within "$d6_web" "${SHEPHERD_HOME%/}"; then
      d6_env_off+=("WEB_UI_DIR=$d6_web")
    fi
    if [ -n "$d6_vert" ] && ! doctor_path_within "$d6_vert" "${SHEPHERD_HOME%/}"; then
      d6_env_off+=("SHEPHERD_VERTICAL=$d6_vert")
    fi
    if [ "${#d6_off[@]}" -gt 0 ]; then
      d6_repo="${SHEPHERD_HOME%/}/shepherd-flow"
      d6_fix_unit="$fixpy -m shepherd.deploy.service_unit install --profile $PROFILE --repo $d6_repo --venv $d6_repo/.venv --shepherd-home ${SHEPHERD_HOME%/} --force && systemctl --user daemon-reload"
      doctor_warn "$(bi "D6 部署路径" "D6 deploy path")" \
        "$(bi "该实例仍跑在实例目录之外（开发检出？）: $(printf '%s ' "${d6_off[@]}")—— 期望落在 ${SHEPHERD_HOME%/} 之内" "this instance still runs outside the instance dir (a dev checkout?): $(printf '%s ' "${d6_off[@]}")— expected under ${SHEPHERD_HOME%/}")" \
        "$d6_fix_unit"
    elif [ -z "$d6_exec" ]; then
      doctor_ok "$(bi "D6 部署路径" "D6 deploy path")" "$(bi "单元没有 ExecStart（自定义形态）⇒ 无从判部署路径（取不到）" "the unit has no ExecStart (custom shape) ⇒ cannot judge the deploy path (unavailable)")"
    else
      doctor_ok "$(bi "D6 部署路径" "D6 deploy path")" "$(bi "ExecStart / WorkingDirectory 都在实例目录内（${SHEPHERD_HOME%/}）" "ExecStart / WorkingDirectory both live under the instance dir (${SHEPHERD_HOME%/})")"
    fi
    if [ "${#d6_env_off[@]}" -gt 0 ]; then
      d6_self="$(installer_self)"
      d6_fix_web="$(bi "bash $d6_self extensions install web --from <壳仓目录> --force（或显式设 WEB_UI_DIR=${SHEPHERD_HOME%/}/extensions/web）" "bash $d6_self extensions install web --from <shell-repo-dir> --force (or set WEB_UI_DIR=${SHEPHERD_HOME%/}/extensions/web explicitly)")"
      d6_fix_vert="$(bi "bash $d6_self extensions install game --from <垂类仓目录> --force（或显式设 SHEPHERD_VERTICAL=${SHEPHERD_HOME%/}/extensions/game）" "bash $d6_self extensions install game --from <vertical-repo-dir> --force (or set SHEPHERD_VERTICAL=${SHEPHERD_HOME%/}/extensions/game explicitly)")"
      for d6_tok in "${d6_env_off[@]}"; do
        case "$d6_tok" in
          WEB_UI_DIR=*)       doctor_warn "$(bi "D6 扩展变量" "D6 extension variables")" "$(bi "$d6_tok 指向实例目录之外（期望 ${SHEPHERD_HOME%/}/extensions/web）—— 壳仍是工作区里的那份" "$d6_tok points outside the instance dir (expected ${SHEPHERD_HOME%/}/extensions/web) — the shell is still the workspace copy")" "$d6_fix_web" ;;
          SHEPHERD_VERTICAL=*) doctor_warn "$(bi "D6 扩展变量" "D6 extension variables")" "$(bi "$d6_tok 指向实例目录之外（期望 ${SHEPHERD_HOME%/}/extensions/game）—— 垂类仍是工作区里的那份" "$d6_tok points outside the instance dir (expected ${SHEPHERD_HOME%/}/extensions/game) — the vertical is still the workspace copy")" "$d6_fix_vert" ;;
        esac
      done
    elif [ -n "$d6_web" ] || [ -n "$d6_vert" ]; then
      doctor_ok "$(bi "D6 扩展变量" "D6 extension variables")" "$(bi "$(printf '%s ' ${d6_web:+"WEB_UI_DIR=$d6_web"} ${d6_vert:+"SHEPHERD_VERTICAL=$d6_vert"})都在实例目录内" "$(printf '%s ' ${d6_web:+"WEB_UI_DIR=$d6_web"} ${d6_vert:+"SHEPHERD_VERTICAL=$d6_vert"})are all under the instance dir")"
    fi
  fi

  # D7 · 网页端接线 —— 只 WARN，不 FAIL。
  # 判据**必须指向真正消费扩展的那个进程**：`shepherd-web.service`
  # （plugins/platforms/web/server.py 读 WEB_UI_DIR / SHEPHERD_VERTICAL）。网关进程
  # 不起 HTTP 服务、也不 import WebAdapter ⇒ 网关 unit 里的这两个变量**没有消费者**；
  # 拿网关 unit 判「浏览器端看不看得到」会得出反向结论（§7.3 / §7.4）。
  # 与 D6 的分工：D6 判「路径在不在实例内」，D7 判「网页服务在不在、启用没启用、指对没
  # 指对」。要抓的静默失败有两种：装了壳却没有网页服务（浏览器端看不到）、网页服务在但
  # 没启用 / 没指向已装的壳或垂类（改了没生效）。
  # 网页端不是主通道 ⇒ **一律 WARN**；且**绝不改写用户的 unit**（只给一行修法）。
  # 一处有意的收窄：unit 存在但 WEB_UI_DIR 为空、且**没装**壳 ⇒ 是「用包内自带的脸」这个
  # 合法形态（server.py 的 _load_shell 明确回落），不 WARN —— 只有「装了壳却没指」才是缺口。
  local d7_unit="${UNIT_DIR%/}/shepherd-web.service"
  local d7_web_dir="${SHEPHERD_HOME%/}/extensions/web"
  local d7_vert_dir="${SHEPHERD_HOME%/}/extensions/game"
  local d7_reload="systemctl --user daemon-reload && systemctl --user try-restart shepherd-web.service"
  local d7_has_web=0 d7_has_vert=0 d7_enabled=0
  local d7_webui="" d7_vert="" d7_en=""
  [ -d "$d7_web_dir" ] && d7_has_web=1
  [ -d "$d7_vert_dir" ] && d7_has_vert=1
  if [ ! -f "$d7_unit" ]; then
    if [ "$d7_has_web" -eq 1 ] || [ "$d7_has_vert" -eq 1 ]; then
      doctor_warn "$(bi "D7 网页端" "D7 web endpoint")" \
        "$(bi "壳已装（${SHEPHERD_HOME%/}/extensions），网页服务未部署（浏览器端看不到）—— 缺 $d7_unit" "the shell is installed (${SHEPHERD_HOME%/}/extensions) but the web service is not deployed (nothing shows in the browser) — missing $d7_unit")" \
        "$(bi "cp $SCRIPT_REPO/deploy/shepherd-web.service ${UNIT_DIR%/}/ && systemctl --user daemon-reload && systemctl --user enable --now shepherd-web.service（见 deploy/README.md §3）" "cp $SCRIPT_REPO/deploy/shepherd-web.service ${UNIT_DIR%/}/ && systemctl --user daemon-reload && systemctl --user enable --now shepherd-web.service (see deploy/README.md §3)")"
    else
      doctor_ok "$(bi "D7 网页端" "D7 web endpoint")" "$(bi "未部署（可选组件：没有 extensions/web，也没有 $d7_unit）" "not deployed (optional component: no extensions/web and no $d7_unit)")"
    fi
  else
    # 启用态：unit-dir 被重定向时 systemctl 看不见该单元（同 D3 的理由），改看 .wants 链接。
    # 真 systemd 下按**输出**判（is-enabled 对 disabled 也返回 0，只看退出码会判反）。
    if [ "$UNIT_DIR" = "$HOME/.config/systemd/user" ] && command -v systemctl >/dev/null 2>&1; then
      d7_en="$(systemctl --user is-enabled shepherd-web.service 2>/dev/null || true)"
      case "$d7_en" in enabled|enabled-runtime|static|alias) d7_enabled=1 ;; esac
    else
      doctor_unit_enabled_fs shepherd-web.service && d7_enabled=1
    fi
    d7_webui="$(doctor_unit_var "$d7_unit" WEB_UI_DIR)"
    d7_vert="$(doctor_unit_var "$d7_unit" SHEPHERD_VERTICAL)"
    if [ "$d7_enabled" -ne 1 ]; then
      doctor_warn "$(bi "D7 网页端" "D7 web endpoint")" \
        "$(bi "网页服务未启用（$d7_unit 不在 enabled 状态 ⇒ 开机 / 登录不会拉起）" "web service not enabled ($d7_unit is not enabled ⇒ it will not start at boot / login)")" \
        "systemctl --user enable --now shepherd-web.service"
    else
      doctor_ok "$(bi "D7 网页端" "D7 web endpoint")" "$(bi "shepherd-web.service 已启用" "shepherd-web.service is enabled")"
    fi
    if [ "$d7_has_web" -eq 1 ] && [ -z "$d7_webui" ]; then
      doctor_warn "$(bi "D7 网页壳" "D7 web shell")" \
        "$(bi "网页服务没指向已装的壳（unit 未设 WEB_UI_DIR ⇒ 静默回落到包内自带的壳）" "the web service does not point at the installed shell (no WEB_UI_DIR in the unit ⇒ silently falls back to the bundled shell)")" \
        "$(bi "在 $d7_unit 里加一行 Environment=WEB_UI_DIR=$d7_web_dir，然后 $d7_reload" "add a line Environment=WEB_UI_DIR=$d7_web_dir to $d7_unit, then $d7_reload")"
    elif [ -n "$d7_webui" ] && [ ! -d "$d7_webui" ]; then
      doctor_warn "$(bi "D7 网页壳" "D7 web shell")" \
        "$(bi "网页服务指向不存在的目录（$d7_webui ⇒ 静默回落到包内自带的壳）" "the web service points at a directory that does not exist ($d7_webui ⇒ silently falls back to the bundled shell)")" \
        "$(bi "把 unit 的 WEB_UI_DIR 改成 $d7_web_dir（或删掉该行用包内自带的壳），然后 $d7_reload" "set WEB_UI_DIR in the unit to $d7_web_dir (or drop the line to use the bundled shell), then $d7_reload")"
    elif [ -n "$d7_webui" ]; then
      doctor_ok "$(bi "D7 网页壳" "D7 web shell")" "WEB_UI_DIR=$d7_webui"
    else
      doctor_ok "$(bi "D7 网页壳" "D7 web shell")" "$(bi "未装壳（用包内自带的壳，unit 未设 WEB_UI_DIR）" "no shell installed (using the bundled shell; the unit sets no WEB_UI_DIR)")"
    fi
    if [ "$d7_has_vert" -eq 1 ]; then
      if [ -z "$d7_vert" ]; then
        doctor_warn "$(bi "D7 网页垂类" "D7 web vertical")" \
          "$(bi "垂类已装（$d7_vert_dir），网页服务未挂载（unit 没有 SHEPHERD_VERTICAL）" "the vertical is installed ($d7_vert_dir) but the web service does not mount it (no SHEPHERD_VERTICAL in the unit)")" \
          "$(bi "在 $d7_unit 里加一行 Environment=SHEPHERD_VERTICAL=$d7_vert_dir，然后 $d7_reload" "add a line Environment=SHEPHERD_VERTICAL=$d7_vert_dir to $d7_unit, then $d7_reload")"
      elif [ ! -d "$d7_vert" ]; then
        doctor_warn "$(bi "D7 网页垂类" "D7 web vertical")" \
          "$(bi "网页服务的 SHEPHERD_VERTICAL 指向不存在的目录（$d7_vert）" "SHEPHERD_VERTICAL in the web service points at a directory that does not exist ($d7_vert)")" \
          "$(bi "把它改成 $d7_vert_dir，然后 $d7_reload" "change it to $d7_vert_dir, then $d7_reload")"
      else
        doctor_ok "$(bi "D7 网页垂类" "D7 web vertical")" "SHEPHERD_VERTICAL=$d7_vert"
      fi
    fi
  fi

  # D8 · 部署拷贝与仓库 commit 的一致性 —— 只 WARN，不 FAIL。
  # 要抓的静默坑：改完代码、重启服务，接口还是旧行为 —— 重启不报错、日志正常、端口也
  # 200，**唯一**的症状是「新接口不存在」。根因是 systemd 跑的是**另一份拷贝**：unit 的
  # ExecStart 指向一个独立 clone，而你在另一个检出里改代码（实测：两边差 11 天，排查成本
  # 极高 —— 所以必须由 doctor 主动说出来）。
  # 只读：不 fetch、不 merge、不改任何 unit（副作用留给人和 runbook）。
  # 判据：ExecStart 的脚本 → 向上找最近的 `.git` ⇒ 部署目录；与「你改代码的那份」
  #   （`--repo` 显式，或同名仓库：本检出 / `$SHEPHERD_HOME/<名>` / `$HOME/<名>`）比 HEAD。
  # 范围只限**本实例相关**的单元：声明了 `SHEPHERD_PROFILE` 的单元，或部署目录与某个同名
  #   仓库成对存在的单元 —— 同机的 dashboard / 定时脚本不归本 doctor 管（不制造噪音）。
  local -a d8_roots=()
  local d8_unit="" d8_script="" d8_root="" d8_own=0 d8_ref="" d8_copy=""
  local d8_dfull="" d8_rfull="" d8_dhead="" d8_rhead="" d8_behind="" d8_ahead=""
  local d8_rel="" d8_short="" d8_fix=""
  if command -v git >/dev/null 2>&1 && [ -d "$UNIT_DIR" ]; then
    for d8_unit in "$UNIT_DIR"/*.service; do
      [ -f "$d8_unit" ] || continue
      d8_script="$(doctor_python_script "$d8_unit")"
      [ -n "$d8_script" ] || continue
      d8_short="${d8_unit##*/}"
      d8_root="$(doctor_deploy_root "$d8_script")"
      # 本实例的网关单元（D1 解析出的那个）= 「这个身份跑的是哪份代码」，它的结论必须出；
      # 同机其它单元（别的身份 / dashboard / 定时脚本 / 牧笛）只在**能对上同名仓库**时
      # 才判 —— 否则会替不归本 doctor 管的服务制造噪音。
      d8_own=0
      if [ -n "$unit" ] && [ "$d8_unit" = "$unit" ]; then d8_own=1; fi

      if [ -z "$d8_root" ]; then
        [ "$d8_own" -eq 1 ] || continue       # 不是本实例的服务 ⇒ 不归它管
        doctor_warn "$(bi "D8 部署与仓库" "D8 deploy vs repo")" \
          "$(bi "$d8_short: 部署目录无版本信息（${d8_script%/*} 及上层都不是 git 检出）—— 无法确认跑的是哪份代码" "$d8_short: the deploy dir carries no version info (neither ${d8_script%/*} nor its parents is a git checkout) — cannot tell which code is running")" \
          "$(bi "把该服务改成从 git 检出启动（bash scripts/install.sh --dir <检出> --profile $PROFILE --model <模型> 重渲染 unit）" "start that service from a git checkout (bash scripts/install.sh --dir <checkout> --profile $PROFILE --model <model> re-renders the unit)")"
        continue
      fi
      # 同一部署目录只报一次（listener / web / 多身份网关常常指向同一份拷贝）
      case " ${d8_roots[*]-} " in *" $d8_root "*) continue ;; esac
      d8_roots+=("$d8_root")
      d8_dhead="$(git -C "$d8_root" rev-parse --short HEAD 2>/dev/null || true)"

      # 部署目录**就是**本检出（没有第二份拷贝）⇒ 漂移无从发生，报清楚就够。
      # 判在「找源仓库」之后：`--repo` 若指同一项目，就该按它比（医生可以拿一份更新
      # 的检出当参照），只有**找不到第二份**时才落到这句。
      d8_ref="$(doctor_source_repo "$d8_root")"
      if [ -z "$d8_ref" ]; then
        if [ "${d8_root%/}" = "${INSTALL_DIR%/}" ]; then
          doctor_ok "$(bi "D8 部署与仓库" "D8 deploy vs repo")" "$(bi "$d8_short: 部署目录就是本检出（${d8_dhead:-HEAD 取不到}）" "$d8_short: the deploy dir is this checkout (${d8_dhead:-HEAD unavailable})")"
        elif [ "$d8_own" -eq 1 ]; then
          doctor_ok "$(bi "D8 部署与仓库" "D8 deploy vs repo")" \
            "$(bi "$d8_short: 部署目录 $d8_root（${d8_dhead:-HEAD 取不到}），未找到同名仓库副本 ⇒ 无从比对" "$d8_short: deploy dir $d8_root (${d8_dhead:-HEAD unavailable}), no same-named repo copy found ⇒ nothing to compare")"
        fi
        continue
      fi
      d8_rhead="$(git -C "$d8_ref" rev-parse --short HEAD 2>/dev/null || true)"
      if [ -z "$d8_dhead" ] || [ -z "$d8_rhead" ]; then
        doctor_warn "$(bi "D8 部署与仓库" "D8 deploy vs repo")" \
          "$(bi "$d8_short: 读不到 HEAD（部署 $d8_root / 仓库 $d8_ref，取不到）" "$d8_short: cannot read HEAD (deploy $d8_root / repo $d8_ref, unavailable)")" \
          "git -C $d8_root rev-parse --short HEAD; git -C $d8_ref rev-parse --short HEAD"
        continue
      fi
      d8_copy=""
      [ "${d8_root%/}" = "${d8_ref%/}" ] \
        || d8_copy="$(bi "；两者是独立副本（$d8_root ≠ $d8_ref），更新后需同步" "; the two are separate copies ($d8_root ≠ $d8_ref) — updates must be synced")"
      if [ "$d8_dhead" = "$d8_rhead" ]; then
        doctor_ok "$(bi "D8 部署与仓库" "D8 deploy vs repo")" "$(bi "$d8_short: 部署与仓库同版本（$d8_dhead）$d8_copy" "$d8_short: deploy and repo are the same version ($d8_dhead)$d8_copy")"
        continue
      fi
      # 差几个提交？在**源仓库**里数（部署拷贝是旧 clone，常常还没有新提交的对象）：
      d8_dfull="$(git -C "$d8_root" rev-parse HEAD 2>/dev/null || true)"
      d8_rfull="$(git -C "$d8_ref" rev-parse HEAD 2>/dev/null || true)"
      if [ -n "$d8_dfull" ] && [ -n "$d8_rfull" ]; then
        d8_behind="$(git -C "$d8_ref" rev-list --count "$d8_dfull..$d8_rfull" 2>/dev/null || true)"
        d8_ahead="$(git -C "$d8_ref" rev-list --count "$d8_rfull..$d8_dfull" 2>/dev/null || true)"
      fi
      if [ -n "$d8_behind" ] && [ "$d8_behind" -gt 0 ] 2>/dev/null; then
        d8_rel="$(bi "落后 $d8_behind 个提交" "$d8_behind commit(s) behind")"
      elif [ -n "$d8_ahead" ] && [ "$d8_ahead" -gt 0 ] 2>/dev/null; then
        d8_rel="$(bi "领先 $d8_ahead 个提交" "$d8_ahead commit(s) ahead")"
      else
        d8_rel="$(bi "提交不同（数不出差距：两边历史无关 / 对方仓库没有这个提交）" "different commits (gap not countable: unrelated histories / the other repo lacks this commit)")"
      fi
      d8_fix="git -C $d8_root fetch $d8_ref main && git -C $d8_root merge --ff-only FETCH_HEAD"
      doctor_warn "$(bi "D8 部署与仓库" "D8 deploy vs repo")" \
        "$(bi "$d8_short: 部署拷贝$d8_rel（部署 $d8_dhead ≠ 仓库 $d8_rhead）—— 重启不会生效$d8_copy" "$d8_short: the deploy copy is $d8_rel (deploy $d8_dhead ≠ repo $d8_rhead) — a restart will not pick it up$d8_copy")" \
        "$d8_fix"
    done
  fi
  if [ "${#d8_roots[@]}" -eq 0 ]; then
    # 没有可判的对象也要出结论（doctor 的契约：降级也要给一行，不许静默）
    doctor_ok "$(bi "D8 部署与仓库" "D8 deploy vs repo")" \
      "$(bi "没有可比的部署单元（无 git，或没有单元以「python <脚本>」形态启动）⇒ 无从比对（取不到）" "no deploy unit to compare (no git, or no unit starts as python <script>) ⇒ nothing to compare (unavailable)")"
  fi

  # ── E 日志特征（最有用的档）──────────────────────────────────────────
  if [ -z "$unit" ] || ! command -v journalctl >/dev/null 2>&1; then
    doctor_warn "$(bi "E 日志特征" "E log signatures")" "$(bi "无单元或本机无 journalctl ⇒ 读不到日志（取不到）" "no unit or no journalctl on this host ⇒ cannot read logs (unavailable)")" ""
  else
    log_recent="$(journalctl --user -u "$actual_name" -n 50 --no-pager -o short-iso 2>/dev/null || true)"
    if [ -z "$log_recent" ]; then
      doctor_warn "$(bi "E1 日志特征" "E1 log signatures")" "$(bi "读不到该单元的 journal（取不到，如实报）" "cannot read that unit's journal (unavailable; reported as is)")" \
        "journalctl --user -u $actual_name -n 50 --no-pager"
    elif printf '%s' "$log_recent" | grep -qF "Traceback"; then
      doctor_fail "$(bi "E1 日志特征" "E1 log signatures")" "$(bi "最近 50 行有 Traceback（Python 异常）" "Traceback in the last 50 lines (a Python exception)")" \
        "journalctl --user -u $actual_name -n 200 --no-pager"
    elif printf '%s' "$log_recent" | grep -E "40[13]" 2>/dev/null \
         | grep -qiE "(error|fail|unauthorized|forbidden|denied|鉴权|拒绝)"; then
      doctor_fail "$(bi "E1 日志特征" "E1 log signatures")" "$(bi "最近 50 行有 401/403 鉴权失败（App ID/Secret 不匹配或权限不足）" "401/403 auth failures in the last 50 lines (App ID/Secret mismatch or missing permissions)")" \
        "$(bi "核对 profile.env 的飞书凭据与飞书后台该应用的权限" "check the Feishu credentials in profile.env and that app's permissions in the Feishu console")"
    elif printf '%s' "$log_recent" | grep -qE "(already in use|双连|冲突|conflict)"; then
      doctor_warn "$(bi "E1 日志特征" "E1 log signatures")" "$(bi "最近 50 行有占用/冲突类字样（可能同一 App 被两个单元连）" "in-use / conflict wording in the last 50 lines (one Feishu app may be connected by two units)")" \
        "$(bi "确认同一飞书 App 只有一个单元在连" "make sure only one unit connects the same Feishu app")"
    else
      doctor_ok "$(bi "E1 日志特征" "E1 log signatures")" "$(bi "最近 50 行无异常特征" "no error signatures in the last 50 lines")"
    fi
    ws_ts="$(journalctl --user -u "$actual_name" -n 20000 --no-pager -o short-iso 2>/dev/null \
      | grep -F "connected to " | grep -vF "disconnected" | tail -n 1 | awk '{print $1}')"
    if [ -n "$ws_ts" ]; then
      doctor_ok "$(bi "E2 飞书长连接" "E2 Feishu long connection")" "$(bi "最近一次成功连接: $ws_ts" "last successful connection: $ws_ts")"
    else
      doctor_warn "$(bi "E2 飞书长连接" "E2 Feishu long connection")" "$(bi "journal 里没有成功连接记录（取不到：可能从未连上，或日志已轮转）" "the journal holds no successful-connection record (unavailable: it may never have connected, or the logs rotated)")" \
        "journalctl --user -u $actual_name --no-pager | grep -F 'connected to'"
    fi
  fi

  # ── F 数据面 ────────────────────────────────────────────────────────
  # F0 · 数据目录（**只 WARN 不 FAIL**）—— 网关首次启动就要在这个目录里建库
  #     （审批库与流程库共用 data/flow.db），而 SQLite **不会**创建父目录 ⇒
  #     目录缺失 / 不可写时启动即 `unable to open database file`（systemd 反复重启）。
  #     为什么不当 FAIL：目录缺失不挡其他所有检查，且安装器的 config 阶段现在会建它
  #     ⇒ 老实例缺这一项目录属于「可修复的历史形态」，WARN + 一行修法足够。
  ddir="${SHEPHERD_HOME%/}/data"
  ddir_perm="$(stat -c '%a' "$ddir" 2>/dev/null || printf '?')"
  if [ ! -d "$ddir" ]; then
    doctor_warn "$(bi "F0 数据目录" "F0 data directory")" \
      "$(bi "$ddir 不存在 —— 网关首次启动要在这里建库（data/flow.db），启动会失败" "$ddir does not exist — the gateway builds its DB there (data/flow.db) on first start, so the start will fail")" \
      "mkdir -p $ddir && chmod 700 $ddir"
  elif [ ! -w "$ddir" ]; then
    doctor_warn "$(bi "F0 数据目录" "F0 data directory")" \
      "$(bi "$ddir 不可写（属主 $(stat -c '%U' "$ddir" 2>/dev/null || printf '?')，权限 $ddir_perm）—— 建库会失败" "$ddir is not writable (owner $(stat -c '%U' "$ddir" 2>/dev/null || printf '?'), permissions $ddir_perm) — building the DB will fail")" \
      "chown -R $(id -un) $ddir && chmod 700 $ddir"
  else
    doctor_ok "$(bi "F0 数据目录" "F0 data directory")" "$(bi "$ddir（可写，权限 $ddir_perm）" "$ddir (writable, permissions $ddir_perm)")"
  fi
  while IFS= read -r f; do [ -n "$f" ] && dbs+=("$f"); done \
    < <(ls -1 "$SHEPHERD_HOME"/data/*.db 2>/dev/null || true)
  if [ "${#dbs[@]}" -eq 0 ]; then
    doctor_warn "$(bi "F1 数据库" "F1 databases")" "$(bi "$SHEPHERD_HOME/data 下还没有 *.db（未启动过 / 未产生数据）" "no *.db under $SHEPHERD_HOME/data yet (never started / no data yet)")" ""
  else
    doctor_ok "$(bi "F1 数据库" "F1 databases")" "$(bi "${#dbs[@]} 个: $(printf '%s ' "${dbs[@]##*/}")" "${#dbs[@]} total: $(printf '%s ' "${dbs[@]##*/}")")"
    mig_count="$(ls -1 "$mig_dir"/*.sql 2>/dev/null | wc -l | tr -d ' ')"
    sqltool="$py"
    [ -n "$sqltool" ] || sqltool="$(command -v python3 || true)"
    if [ "$mig_count" -eq 0 ]; then
      doctor_warn "$(bi "F2 迁移一致" "F2 migrations consistent")" "$(bi "找不到迁移目录（$mig_dir）⇒ 无基准（取不到）" "migrations dir not found ($mig_dir) ⇒ no baseline (unavailable)")" ""
    elif [ -z "$sqltool" ]; then
      doctor_warn "$(bi "F2 迁移一致" "F2 migrations consistent")" "$(bi "无 python 解释器 ⇒ 读不到 schema_version（取不到）" "no python interpreter ⇒ cannot read schema_version (unavailable)")" ""
    else
      # 只有**由迁移系统管理**的库（有 schema_version 表）才比对 —— 其余库
      # （runtime.db / flow.db / audit.db）自带 schema，不归 MigrationRunner 管。
      #
      # 滞后怎么判：迁移 016–020 的文件头注释写明「本文件是新鲜安装与测试的权威
      # schema；生产 runtime.db 由各模块 ensure_schema() 自愈补齐」（见 017/019/020）。
      # 它们的载体表（sessions / cron_* / execution_body_slots）属 runtime.db。
      # 于是「applied < 文件数」有两种截然不同的含义：
      #   · 后续迁移要改的表**本库就有** ⇒ 真滞后（库里缺列/表）⇒ FAIL；
      #   · 后续迁移的载体表**不在本库** ⇒ 只是早期单库时代的基线残留（生产由
      #     各模块 ensure_schema 自愈）⇒ WARN，且**不能**建议 run_all()（会 ALTER
      #     一张本库没有的表 ⇒ 直接报错）。
      # memory.db 另有**载体基线**（migration_runner.MEMORY_SCHEMA_MAX）：它的账本
      # 合法上限就是 15，016+ 的文件讲的是别的载体对象 —— 只统计基线内的迁移
      # （否则「账本 15 对文件数 50」+ 016 提到旧单库表 sessions / cron_jobs 会
      # 把每个健康的 memory.db 误判成滞后，并建议 run_all()，见 #280）。上限值从
      # migration_runner.py 源码里读（单一真源，bash 不另抄数字）；只有
      # basename=memory.db 才套它，别的库口径不变。
      for db in "${dbs[@]}"; do
        val="$("$sqltool" -c '
import glob, os, re, sqlite3, sys

db, mig_dir = sys.argv[1], sys.argv[2]
runner_py = sys.argv[3] if len(sys.argv) > 3 else ""
PATTERNS = (
    re.compile(r"create\s+table(?:\s+if\s+not\s+exists)?\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)", re.I),
    re.compile(r"alter\s+table\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)", re.I),
    re.compile(r"create\s+(?:unique\s+)?index(?:\s+if\s+not\s+exists)?\s+\S+\s+on\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)", re.I),
)
files = {}
for path in glob.glob(os.path.join(mig_dir, "*.sql")):
    hit = re.match(r"(\d+)", os.path.basename(path))
    if hit:
        files[int(hit.group(1))] = path
try:
    # 只读的两种口径（都无数据写入）：
    #   · 库旁**没有** -wal ⇒ 无写者 ⇒ 用 immutable=1：读数精确，且不建 -shm/-wal
    #     （实测：普通 mode=ro 读一个 WAL 模式的库会**新建** -shm/-wal 副文件，
    #      见 scratch/wal_control.sh —— doctor 必须零足迹）；
    #   · 库旁**有** -wal ⇒ 写者在场 ⇒ 用 mode=ro（副文件本已存在，读数才看到 WAL）。
    if os.path.exists(db + "-wal"):
        uri = "file:" + db + "?mode=ro"
    else:
        uri = "file:" + db + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.execute("PRAGMA busy_timeout=2000")
    probe = ("table", "schema_version")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?", probe).fetchone() is None:
        print("unmanaged")
    else:
        applied = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]
        tables = {r[0].lower() for r in conn.execute("SELECT name FROM sqlite_master WHERE type = ?", ("table",))}
        top = max(applied) if applied else 0
        loops = sum(1 for v in range(1, top + 1) if v not in set(applied))
        # memory.db 的合法目标只到**载体基线**（migration_runner.MEMORY_SCHEMA_MAX）：
        # 016+ 的文件讲的是别的载体对象（sessions / cron_* → runtime.db，
        # requirement_* → flow.db）。不设上限就会把「账本 15 对文件数 50」误判成
        # 滞后，还会拿别的载体的表当「本库已有」的依据。上限从 migration_runner.py
        # 源码里读（单一真源，bash 不另抄数字）；读不到 ⇒ 保持旧口径（不猜）。
        ceiling = None
        if os.path.basename(db) == "memory.db" and runner_py:
            try:
                with open(runner_py, encoding="utf-8", errors="replace") as fh:
                    hit = re.search(r"^MEMORY_SCHEMA_MAX\s*=\s*(\d+)", fh.read(), re.M)
                ceiling = int(hit.group(1)) if hit else None
            except OSError:
                ceiling = None
        if ceiling is None:
            scoped = sorted(files)
            over = 0
        else:
            scoped = [v for v in sorted(files) if v <= ceiling]
            over = sum(1 for v in applied if v > ceiling)
        inscope = 0
        for ver in scoped:
            if ver <= top:
                continue
            try:
                text = open(files[ver], encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            want = set()
            for pat in PATTERNS:
                want.update(m.group(1).lower() for m in pat.finditer(text))
            if want & tables:
                inscope += 1
        print("applied=%d total=%d inscope=%d gaps=%d over=%d ceiling=%d" % (
            top, len(scoped), inscope, loops, over, ceiling or 0))
    conn.close()
except Exception:
    print("error")
' "$db" "$mig_dir" "$(dirname "$mig_dir")/migration_runner.py" 2>/dev/null || true)"
        case "$val" in
          unmanaged)
            doctor_ok "$(bi "F2 迁移一致" "F2 migrations consistent")" "$(bi "${db##*/}: 非迁移系统管理（自带 schema）" "${db##*/}: not managed by migrations (own schema)")" ;;
          applied=*)
            f_applied="${val#applied=}"; f_applied="${f_applied%% *}"
            f_total="${val#*total=}"; f_total="${f_total%% *}"
            f_scope="${val#*inscope=}"; f_scope="${f_scope%% *}"
            f_gaps="${val#*gaps=}"; f_gaps="${f_gaps%% *}"
            f_more="${val#*gaps=}"; f_more="${f_more#* }"
            f_over="${f_more#over=}"; f_over="${f_over%% *}"
            f_ceiling="${f_more#*ceiling=}"; f_ceiling="${f_ceiling%% *}"
            if [ "$f_gaps" != "0" ]; then
              doctor_fail "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                "$(bi "${db##*/}: 迁移台账不连续（applied $f_applied/$f_total，缺号 $f_gaps 个）—— 台账被改坏或库来路不明" "${db##*/}: migration ledger has gaps (applied $f_applied/$f_total, $f_gaps missing) — the ledger was corrupted or the DB is of unknown origin")" \
                "$fixpy -c 'import sqlite3;print(sqlite3.connect(\"file:$db?mode=ro\",uri=True).execute(\"select * from schema_version\").fetchall())'"
            elif [ "$f_ceiling" != "0" ] && [ "$f_over" != "0" ]; then
              # 账本越过载体基线（memory.db 的合法目标止于 MEMORY_SCHEMA_MAX）：
              # 多半是跑过无上限 run_all()，把别的载体的 DDL 记进了本库。不再建议 run_all()。
              doctor_fail "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                "$(bi "${db##*/}: 账本越过载体基线（schema_version $f_applied > 基线 $f_ceiling，其中 $f_over 条属别的载体）—— 库里被写进了别的载体的迁移记录（多半是跑过无上限 run_all()）" "${db##*/}: the ledger runs past its carrier baseline (schema_version $f_applied > baseline $f_ceiling, $f_over entries belong to other carriers) — foreign-carrier migrations were recorded here (most likely an unbounded run_all())")" \
                "$(bi "备份该库后按载体重建：新库由 bootstrap_memory_db() 首启，再把 memories 等本载体数据迁回；不要对 memory.db 跑无上限 run_all()" "back the DB up and rebuild it per carrier: a fresh one is bootstrapped by bootstrap_memory_db(), then move this carrier's data (memories, ...) back; never run an unbounded run_all() on memory.db")"
            elif [ "$f_applied" -gt "$f_total" ]; then
              doctor_fail "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                "$(bi "${db##*/}: schema_version 超前（$f_applied > 文件数 $f_total）—— 库来自更新的检出" "${db##*/}: schema_version runs ahead ($f_applied > $f_total files) — the DB comes from a newer checkout")" \
                "$(bi "git -C $INSTALL_DIR pull --ff-only（或把库与该版本对齐）" "git -C $INSTALL_DIR pull --ff-only (or align the DB with this version)")"
            elif [ "$f_applied" -eq "$f_total" ]; then
              if [ "$f_ceiling" != "0" ]; then
                doctor_ok "$(bi "F2 迁移一致" "F2 migrations consistent")" "$(bi "${db##*/}: schema_version $f_applied/$f_total（载体基线 $f_ceiling；016+ 属别的载体，不计入）" "${db##*/}: schema_version $f_applied/$f_total (carrier baseline $f_ceiling; 016+ belongs to other carriers and is out of scope)")"
              else
                doctor_ok "$(bi "F2 迁移一致" "F2 migrations consistent")" "${db##*/}: schema_version $f_applied/$f_total"
              fi
            elif [ "$f_scope" -gt 0 ]; then
              if [ "$f_ceiling" != "0" ]; then
                # 载体基线内真滞后：只补跑 <= 基线的迁移（与 bootstrap_memory_db() 同一个上限），
                # 绝不给无上限 run_all()（016+ 会往 memory.db 写别的载体的 DDL）。
                doctor_fail "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                  "$(bi "${db##*/}: 载体基线内迁移滞后（已应用 $f_applied/$f_total，合法目标止于 $f_ceiling），且后续迁移要改**本库已有**的表 ⇒ 库里缺列/表" "${db##*/}: migrations lag inside the carrier baseline (applied $f_applied/$f_total, the legal target ends at $f_ceiling) and later ones alter tables that already exist here ⇒ columns/tables are missing")" \
                  "$(bi "重启网关一次由模块自愈补齐（ImprintBackend._init_db）；确要显式补跑载体基线内的迁移: $fixpy -c 'from shepherd.migration_runner import MEMORY_SCHEMA_MAX, MigrationRunner; MigrationRunner(\"$db\").run_all(max_version=MEMORY_SCHEMA_MAX)'（不要无上限 run_all()：016+ 会把别的载体的 DDL 写进 memory.db）" "restart the gateway once and let modules self-heal (ImprintBackend._init_db); to explicitly apply migrations inside the carrier baseline: $fixpy -c 'from shepherd.migration_runner import MEMORY_SCHEMA_MAX, MigrationRunner; MigrationRunner(\"$db\").run_all(max_version=MEMORY_SCHEMA_MAX)' (never an unbounded run_all(): 016+ writes other carriers' DDL into memory.db)")"
              else
                doctor_fail "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                  "$(bi "${db##*/}: 迁移滞后（已应用 $f_applied/$f_total），且后续迁移要改**本库已有**的表 ⇒ 库里缺列/表" "${db##*/}: migrations lag (applied $f_applied/$f_total) and later ones alter tables that already exist here ⇒ columns/tables are missing")" \
                  "$fixpy -c 'from shepherd.migration_runner import MigrationRunner; MigrationRunner(\"$db\").run_all()'"
              fi
            else
              if [ "$f_ceiling" != "0" ]; then
                doctor_warn "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                  "$(bi "${db##*/}: 载体基线内还有 $((f_total - f_applied)) 个迁移未应用（已应用 $f_applied/$f_total，合法目标止于 $f_ceiling）—— 缺的表由 bootstrap_memory_db() 首启 / 模块自愈建，运行期不补账本" "${db##*/}: $((f_total - f_applied)) migration(s) inside the carrier baseline are not applied yet (applied $f_applied/$f_total, the legal target ends at $f_ceiling) — bootstrap_memory_db() on first start / module self-heal creates them; the runtime never backfills the ledger")" \
                  "$(bi "重启网关一次由模块自愈；首启入口是 bootstrap_memory_db()（对无账本的库）—— 不要对 memory.db 跑无上限 run_all()" "restart the gateway once so modules self-heal; first-start entry is bootstrap_memory_db() (for unledgered DBs) — never run an unbounded run_all() on memory.db")"
              else
                doctor_warn "$(bi "F2 迁移一致" "F2 migrations consistent")" \
                  "$(bi "${db##*/}: 迁移基线停在 $f_applied/$f_total（其后 $((f_total - f_applied)) 个迁移的载体表不在本库 —— 生产由各模块 ensure_schema 自愈，见 migrations/020 头注释）" "${db##*/}: the migration baseline stops at $f_applied/$f_total (the carrier tables of the next $((f_total - f_applied)) migrations are not in this DB — production self-heals through each module's ensure_schema, see the migrations/020 header)")" \
                  "$(bi "若确要补齐本库（一般不必，先确认对象归属）: $fixpy -c 'from shepherd.migration_runner import MigrationRunner; MigrationRunner(\"$db\").run_all()'" "to bring this DB up to date anyway (usually unnecessary; confirm ownership first): $fixpy -c 'from shepherd.migration_runner import MigrationRunner; MigrationRunner(\"$db\").run_all()'")"
              fi
            fi ;;
          *)
            doctor_warn "$(bi "F2 迁移一致" "F2 migrations consistent")" "$(bi "${db##*/}: 读不出 schema_version（取不到）" "${db##*/}: schema_version unreadable (unavailable)")" "" ;;
        esac
      done
    fi

    # ── F3 运行时 schema（flow.db 专项）────────────────────────────────
    # 为什么单列一项：``flow.db`` **不归** MigrationRunner 管 —— 它的表由
    # ``flow/db.py::ensure_schema()`` 在运行期幂等自愈（见 migrations/020 头注释与
    # 本函数 F2 段的说明）。所以 F2 对它只能报「非迁移系统管理」，**看不出缺表**；
    # 而缺表的真实表现是 api/ 起不来（认证要 agent_keys、读模型要 project_members）、
    # flow/commands.py 一调就 ``no such table``，且都在**启动之后**才炸。
    # 这里按「本版本必需表/列清单」提前点名 —— 清单的唯一真源是
    # ``src/shepherd/flow/db.py`` 的 RUNTIME_REQUIRED_TABLES / _RUNTIME_COLUMN_DDL，
    # bash 侧不另抄一份（抄一份就会随版本漂移）。
    for db in "${dbs[@]}"; do
      case "${db##*/}" in
        flow.db)
          if [ -z "$py" ]; then
            doctor_warn "$(bi "F3 运行时 schema" "F3 runtime schema")" \
              "$(bi "${db##*/}: 无框架解释器 ⇒ 盘不出本版本必需表（取不到）" "${db##*/}: no framework interpreter ⇒ cannot inventory this version's required tables (unavailable)")" ""
          else
            f3="$("$py" -c '
import sys
try:
    from shepherd.flow.db import missing_runtime_schema
except Exception:
    print("unresolved")
    raise SystemExit(0)
report = missing_runtime_schema(sys.argv[1])
if report.get("error"):
    print("unresolved")
    raise SystemExit(0)
missing = ["table:" + name for name in report.get("missing_tables") or []]
missing += ["column:" + name for name in report.get("missing_columns") or []]
print("ok" if not missing else "missing=" + ",".join(missing))
' "$db" 2>/dev/null || true)"
            case "$f3" in
              ok)
                doctor_ok "$(bi "F3 运行时 schema" "F3 runtime schema")" \
                  "$(bi "${db##*/}: 本版本必需表/列齐全（ensure_schema 已落地）" "${db##*/}: every table/column this version needs is present (ensure_schema applied)")" ;;
              missing=*)
                f3_list="${f3#missing=}"
                f3_n="$(printf '%s' "$f3_list" | tr ',' '\n' | grep -c . || true)"
                doctor_fail "$(bi "F3 运行时 schema" "F3 runtime schema")" \
                  "$(bi "${db##*/}: 缺本版本必需对象 $f3_n 项（$f3_list）—— api/ 起不来、flow/commands.py 一调就 no such table" "${db##*/}: $f3_n required object(s) missing ($f3_list) — api/ will not start and flow/commands.py hits no such table")" \
                  "SHEPHERD_FLOW_DB_PATH=$db $fixpy -c 'from shepherd.flow.db import ensure_schema; ensure_schema()'" ;;
              *)
                doctor_warn "$(bi "F3 运行时 schema" "F3 runtime schema")" \
                  "$(bi "${db##*/}: 盘不出本版本必需表（取不到）" "${db##*/}: cannot inventory this version's required tables (unavailable)")" "" ;;
            esac
          fi ;;
      esac
    done

    # ── F3b 跨载体 schema（audit.db / runtime.db / flow.db 的旧列与关键列）──
    # 为什么单列一项：F3 只盘 ``flow.db``（它的自愈入口是 ``flow/db.py``）；而
    # ``audit.db.project_scope_events`` / ``runtime.db.cron_story_bindings`` /
    # ``runtime.db.story_session_bindings`` 的列漏改，F3 一路绿灯 —— 直到写侧
    # （审计 / 定时 / 会话绑定）一跑就 ``no such column``。
    # 判据的唯一真源是 ``shepherd.flow.schema_inventory``（含 flow.db 的必需表/列，
    # 那份从 ``flow/db.py`` 派生），bash 侧不另抄清单。
    if [ -z "$py" ]; then
      doctor_warn "$(bi "F3b 跨载体 schema" "F3b cross-carrier schema")" \
        "$(bi "无框架解释器 ⇒ 盘不出跨载体旧列/关键列（取不到）" "no framework interpreter ⇒ cannot inventory cross-carrier legacy/key columns (unavailable)")" ""
    else
      f3b="$("$py" -c '
import sys
from shepherd.flow.schema_inventory import (
    audit_carrier_schema,
    carrier_schema_state,
    carrier_schema_summary,
)

report = audit_carrier_schema(sys.argv[1])
print(carrier_schema_state(report))
print(carrier_schema_summary(report))
' "$ddir" 2>/dev/null || true)"
      f3b_state="$(printf '%s\n' "$f3b" | sed -n '1p')"
      f3b_detail="$(printf '%s\n' "$f3b" | sed -n '2p')"
      # carrier_schema_summary 的文案只有中文 ⇒ en 模式按状态字自己成句（ok / warn / fail）。
      local f3b_msg="$f3b_detail"
      if lang_is_en; then
        case "$f3b_state" in
          ok)   f3b_msg="no legacy columns left; cross-carrier key columns are complete" ;;
          warn) f3b_msg="legacy columns or missing key columns found" ;;
          fail) f3b_msg="stale carrier schema" ;;
          *)    f3b_msg="no verdict (state=${f3b_state:-no output})" ;;
        esac
      fi
      case "$f3b_state" in
        ok)
          doctor_ok "$(bi "F3b 跨载体 schema" "F3b cross-carrier schema")" "$f3b_msg" ;;
        warn)
          doctor_warn "$(bi "F3b 跨载体 schema" "F3b cross-carrier schema")" "$f3b_msg" "" ;;
        fail)
          doctor_fail "$(bi "F3b 跨载体 schema" "F3b cross-carrier schema")" \
            "$(bi "$f3b_detail —— 写侧一调就 no such column（审计/定时/会话绑定）" "$f3b_msg — writes fail with no such column (audit / cron / session binding)")" \
            "$(bi "逐库补列：SHEPHERD_FLOW_DB_PATH=<该库> $fixpy -c 'from shepherd.flow.db import ensure_schema; ensure_schema()'；audit/runtime 的补列由各模块 ensure_schema 自愈（重启网关一次）" "backfill per DB: SHEPHERD_FLOW_DB_PATH=<that-db> $fixpy -c 'from shepherd.flow.db import ensure_schema; ensure_schema()'; audit/runtime columns self-heal through each module's ensure_schema (restart the gateway once)")" ;;
        *)
          doctor_warn "$(bi "F3b 跨载体 schema" "F3b cross-carrier schema")" \
            "$(bi "盘不出跨载体旧列/关键列（取不到）" "cannot inventory cross-carrier legacy/key columns (unavailable)")" "" ;;
      esac
    fi

    # ── F4 门禁 fail-closed（flow.db 专项）──────────────────────────────
    # 为什么单列一项：门禁是**数据行开关**（``gate_policy``）。一旦某项目
    # ``enforce=1``，任何一项 blocker 求值失败都会以 ``check_error`` 拦下 ——
    # **判不了 = 不放行**（见 docs/design/release-gate.md）。排障时最常见的困惑
    # 正是「为什么归档被拦」，答案常常是「这个项目开了闸」或「结构漂移导致某项
    # 判不了」。这里只报事实 + 一行回滚，不替人做决定（开闸是人的选择）。
    # 判据只写一份：``shepherd.flow.gate.policy_snapshot``，bash 不另抄 SQL。
    for db in "${dbs[@]}"; do
      case "${db##*/}" in
        flow.db)
          if [ -z "$py" ]; then
            doctor_warn "$(bi "F4 门禁策略" "F4 gate policy")" \
              "$(bi "${db##*/}: 无框架解释器 ⇒ 盘不出开闸项目（取不到）" "${db##*/}: no framework interpreter ⇒ cannot inventory the gate switches (unavailable)")" ""
          else
            f4="$("$py" -c '
import sys
from shepherd.flow.gate import policy_snapshot
snap = policy_snapshot(path=sys.argv[1])
print(str(snap.get("state") or "unresolved"))
print(",".join(snap.get("enforced_projects") or []))
' "$db" 2>/dev/null || true)"
            f4_state="$(printf '%s\n' "$f4" | sed -n '1p')"
            f4_list="$(printf '%s\n' "$f4" | sed -n '2p')"
            case "$f4_state" in
              not_installed)
                doctor_ok "$(bi "F4 门禁策略" "F4 gate policy")" \
                  "$(bi "${db##*/}: 未装门禁层（gate_policy 不存在）⇒ 门禁未启用：完成/归档不会被拦" "${db##*/}: the gate layer is not installed (no gate_policy) ⇒ gating is off: completion/archival is not blocked")" ;;
              closed)
                doctor_ok "$(bi "F4 门禁策略" "F4 gate policy")" \
                  "$(bi "${db##*/}: 未开闸（gate_policy 无 enforce=1）⇒ 门禁未启用：完成/归档不会被拦" "${db##*/}: the gate is closed (no enforce=1 in gate_policy) ⇒ gating is off: completion/archival is not blocked")" ;;
              enforced)
                doctor_warn "$(bi "F4 门禁策略" "F4 gate policy")" \
                  "$(bi "${db##*/}: 已开闸 [$f4_list] —— 任一项检查求值失败即以 check_error 拦下（判不了 = 不放行）" "${db##*/}: the gate is open [$f4_list] — any check that fails to evaluate blocks with check_error (undecidable = not allowed)")" \
                  "$(bi "关闸（一行 SQL，不需重启）：sqlite3 $db \"UPDATE gate_policy SET enforce=0\"" "close the gate (one SQL line, no restart): sqlite3 $db "UPDATE gate_policy SET enforce=0"")" ;;
              absent)
                : ;;   # 没有 flow.db 就没有门禁层；F1 已报「还没有库」
              *)
                doctor_warn "$(bi "F4 门禁策略" "F4 gate policy")" \
                  "$(bi "${db##*/}: 盘不出开闸状态（取不到）" "${db##*/}: the gate state is unreadable (unavailable)")" "" ;;
            esac
          fi ;;
      esac
    done

    # ── F5 工作流配置（flow.db 专项，0.6.0 #407）────────────────────────
    # 为什么单列一项：状态 / 角色 / 策略是**数据行**配置（迁移 062 seed）。写侧
    # 校验拦不住的坏配置（手工改库 / 半截事务 / 悬空引用）会让读侧 fail closed
    # （``workflow_config_invalid``），但报错只在调用时出现。这里只读点名坏配置项，
    # 不替人改库；判据唯一真源是 ``shepherd.flow.workflow_config.config_inventory``。
    for db in "${dbs[@]}"; do
      case "${db##*/}" in
        flow.db)
          if [ -z "$py" ]; then
            doctor_warn "$(bi "F5 工作流配置" "F5 workflow config")" \
              "$(bi "${db##*/}: 无框架解释器 ⇒ 盘不出工作流配置（取不到）" "${db##*/}: no framework interpreter ⇒ cannot inventory the workflow config (unavailable)")" ""
          else
            f5="$("$py" -c '
import sys
from shepherd.flow.workflow_config import config_inventory
report = config_inventory(sys.argv[1])
print(str(report.get("state") or "unavailable"))
print("; ".join(report.get("problems") or []))
' "$db" 2>/dev/null || true)"
            f5_state="$(printf '%s\n' "$f5" | sed -n '1p')"
            f5_detail="$(printf '%s\n' "$f5" | sed -n '2p')"
            case "$f5_state" in
              absent)
                doctor_ok "$(bi "F5 工作流配置" "F5 workflow config")" \
                  "$(bi "${db##*/}: workflow 表尚未建立（未迁移）⇒ 内置默认策略" "${db##*/}: workflow tables are not installed yet ⇒ built-in default policy")" ;;
              ok)
                doctor_ok "$(bi "F5 工作流配置" "F5 workflow config")" \
                  "$(bi "${db##*/}: 状态/角色/策略/预设/绑定全部合法（读侧不会 fail closed）" "${db##*/}: statuses/roles/policies/presets/bindings are all valid (reads will not fail closed)")" ;;
              warn)
                doctor_warn "$(bi "F5 工作流配置" "F5 workflow config")" \
                  "$(bi "${db##*/}: workflow_config_invalid — $f5_detail（读侧会拒绝相关迁移，不回落宽松默认）" "${db##*/}: workflow_config_invalid — $f5_detail (affected transitions are refused; no fallback to a looser default)")" \
                  "$(bi "修好配置行（重新保存该策略并删掉 from_status=done 的终态出边；或 DELETE 坏绑定）后 doctor 复查" "fix the bad rows (re-save the policy without any from_status=done terminal edge, or delete the bad binding) and re-run doctor")" ;;
              *)
                doctor_warn "$(bi "F5 工作流配置" "F5 workflow config")" \
                  "$(bi "${db##*/}: 盘不出工作流配置（取不到）" "${db##*/}: the workflow config is unreadable (unavailable)")" "" ;;
            esac
          fi ;;
      esac
    done

    # ── F6 事件自动化（flow.db 专项，0.7.0 #432 M4）────────────────────
    # 为什么单列一项：规则是**数据行**配置（手工改库 / 0.6 目录被删后留下的悬空引用 /
    # 规则 JSON 损坏 / 未知动作 / 无效 trigger / 自动停用 / 限流 / runner 游标落后 /
    # 租约过期残留 / deployment.automation 写错）—— 写侧校验拦不住「写进去之后才坏
    # 的东西」，runner 读侧 fail-closed 会跳过该规则，但报错只在运行期日志里。这里只读
    # 点名，不替人改库、不替人改配置；判据唯一真源是
    # ``shepherd.flow.automation_doctor.automation_inventory``。
    for db in "${dbs[@]}"; do
      case "${db##*/}" in
        flow.db)
          if [ -z "$py" ]; then
            doctor_warn "$(bi "F6 事件自动化" "F6 event automation")" \
              "$(bi "${db##*/}: 无框架解释器 ⇒ 盘不出事件自动化（取不到）" "${db##*/}: no framework interpreter ⇒ cannot inventory event automation (unavailable)")" "" 
          else
            f6="$("$py" -c '
import sys

from shepherd.flow.automation_doctor import automation_inventory

cfg = None
try:
    from shepherd.config_loader import load_profile_config

    cfg = load_profile_config(sys.argv[2] or "default", sys.argv[3] or None)
except Exception:
    cfg = None
report = automation_inventory(sys.argv[1], config=cfg)
print(str(report.get("state") or "unavailable"))
print("; ".join(str(p) for p in (report.get("problems") or [])))
' "$db" "$PROFILE" "$SHEPHERD_HOME" 2>/dev/null || true)"
            f6_state="$(printf '%s\n' "$f6" | sed -n '1p')"
            f6_detail="$(printf '%s\n' "$f6" | sed -n '2p')"
            case "$f6_state" in
              absent)
                doctor_ok "$(bi "F6 事件自动化" "F6 event automation")" \
                  "$(bi "${db##*/}: 自动化表尚未建立（未迁移）⇒ 无自动化规则" "${db##*/}: automation tables are not installed yet (not migrated) ⇒ no automation rules")" ;;
              ok)
                doctor_ok "$(bi "F6 事件自动化" "F6 event automation")" \
                  "$(bi "${db##*/}: 规则 / 引用 / runner 游标与租约 / 配置全部正常（runner 不会跳过规则）" "${db##*/}: rules / references / runner cursor and lease / config are all valid (the runner will not skip rules)")" ;;
              warn)
                doctor_warn "$(bi "F6 事件自动化" "F6 event automation")" \
                  "$(bi "${db##*/}: automation_invalid — $f6_detail（有问题的规则会被 runner 跳过；配置 / 游标 / 租约问题按上面逐条点名，均不回落宽松行为）" "${db##*/}: automation_invalid — $f6_detail (broken rules are skipped by the runner; config / cursor / lease problems are listed above; nothing falls back to looser behaviour)")" \
                  "$(bi "按上面逐条修好规则（shepherd automation show/update/delete）或 deployment.automation 配置 / runner 状态后复查；doctor 只读，不改库" "fix the items listed above — rules (shepherd automation show/update/delete), deployment.automation config, or runner state — and re-run doctor; doctor is read-only and never writes")" ;;
              *)
                doctor_warn "$(bi "F6 事件自动化" "F6 event automation")" \
                  "$(bi "${db##*/}: 盘不出事件自动化（取不到）" "${db##*/}: the event automation is unreadable (unavailable)")" "" ;;
            esac
          fi ;;
      esac
    done
  fi

  # ── G 出站可达性（只握手、不调用）────────────────────────────────────
  # 目标 = **生效端点 / 生效域名**（与运行期**同一个解析函数**）：
  #   · 模型端点：env > model.base_url > provider 内置端点
  #   · 飞书域名：FEISHU_BASE_URL > 官方域名（docs/design/configuration.md §7.1）
  # ⇒ 端口按 scheme 取（http 默认 80 / https 默认 443，显式端口优先）、http 不做
  # TLS 握手。只打印 host:port（路径可能暴露内网拓扑，不上屏）。取值非法 ⇒ FAIL 并
  # 点明原因 + 改法（**不**静默退回默认值：退回了就是「鉴权失败」那种难查的现象）。
  # 设计：docs/design/provider-endpoint.md D9 / configuration.md §7.1。
  if [ -z "$py" ]; then
    doctor_warn "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "无框架解释器 ⇒ 取不到目标端点（如模型端点 / 飞书域名，取不到）" "no framework interpreter ⇒ no target endpoints (model endpoint / Feishu domain, unavailable)")" ""
  else
    g_t_lines=0
    while IFS=$'\t' read -r gkind glabel gscheme gh gport gtls gstyle; do
      [ -n "$gkind" ] || continue
      case "$gkind" in
        'w')
          # 端点**形态** → WARN（不是可达性结论）：判据与 config_validator、core/llm.py
          # 同一份（providers/endpoint_checks.py）。字段序：w <码> <文案>，码进消息前缀、
          # 文案进消息体（承重信息一条不丢）。文案来自框架（只有中文）⇒ en 模式只给码。
          doctor_warn "$(bi "G 端点形态" "G endpoint shape")" "$(bi "[$glabel] $gscheme" "[$glabel]")" \
            "$(bi "见 docs/design/provider-endpoint.md §十" "see docs/design/provider-endpoint.md §10")"
          continue ;;
        '!model')
          doctor_fail "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "模型端点配置有误：$glabel" "model endpoint configuration rejected")" \
            "$(bi "修正 SHEPHERD_BASE_URL / model.base_url（填**前缀**，如 http://127.0.0.1:8000/v1）" "fix SHEPHERD_BASE_URL / model.base_url (put a **prefix** there, e.g. http://127.0.0.1:8000/v1)")"
          continue ;;
        '!feishu')
          doctor_fail "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "飞书域名配置有误：$glabel" "Feishu domain configuration rejected")" \
            "$(bi "修正 FEISHU_BASE_URL（填 http(s)://<host>[/<path>] 前缀，留空 = 官方开放平台域名）" "fix FEISHU_BASE_URL (an http(s)://<host>[/<path>] prefix; empty = the official open-platform domain)")"
          continue ;;
      esac
      # 只有 `t` 行才算「取到了一条端点」（`w` 是形态告警，不是端点结论）
      if [ "$gkind" = "t" ]; then
        g_t_lines=$((g_t_lines + 1))
      fi
      gtarget="$gh:$gport"
      gsuffix=""
      [ -n "$gstyle" ] && gsuffix="$(bi "（方言 $gstyle）" " (dialect $gstyle)")"
      if command -v getent >/dev/null 2>&1 && ! doctor_dns "$gh"; then
        doctor_fail "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "$glabel $gtarget$gsuffix: DNS 解析失败" "$glabel $gtarget$gsuffix: DNS resolution failed")" \
          "$(bi "检查网络 / DNS（/etc/resolv.conf）" "check the network / DNS (/etc/resolv.conf)")"
      elif ! doctor_tcp "$gh" "$gport"; then
        doctor_fail "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "$glabel $gtarget$gsuffix: TCP $gport 不可达" "$glabel $gtarget$gsuffix: TCP $gport unreachable")" \
          "$(bi "检查出网与防火墙（安全组）" "check outbound access and the firewall (security group)")"
      elif [ "$gtls" != "1" ]; then
        doctor_ok "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "$glabel $gtarget$gsuffix: DNS + TCP 可达（明文 http，未做 TLS）" "$glabel $gtarget$gsuffix: DNS + TCP reachable (plain http, no TLS)")"
      elif ! command -v openssl >/dev/null 2>&1; then
        doctor_ok "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "$glabel $gtarget$gsuffix: DNS + TCP 可达（无 openssl ⇒ 未做 TLS 握手）" "$glabel $gtarget$gsuffix: DNS + TCP reachable (no openssl ⇒ no TLS handshake)")"
      elif doctor_tls "$gh" "$gport"; then
        doctor_ok "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "$glabel $gtarget$gsuffix: DNS + TCP + TLS 可达" "$glabel $gtarget$gsuffix: DNS + TCP + TLS reachable")"
      else
        doctor_fail "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "$glabel $gtarget$gsuffix: TLS 握手失败" "$glabel $gtarget$gsuffix: TLS handshake failed")" \
          "$(bi "检查是否有中间设备拦截 $gport（代理 / 证书）" "check for a middlebox on $gport (proxy / certificate)")"
      fi
    done < <("$py" -c '
import os, sys
from urllib.parse import urlsplit

from shepherd.config_loader import load_profile_config
from shepherd.feishu import (
    FEISHU_BASE,
    FEISHU_BASE_ENV_VAR,
    FeishuConfigError,
    resolve_feishu_base,
)
from shepherd.providers.endpoint_checks import endpoint_warnings
from shepherd.providers.provider_dialect import (
    API_STYLE_ENV_VAR,
    BASE_URL_ENV_VAR,
    normalize_base_url,
    resolve_api_style,
    resolve_base_url,
)


def read_env(path):
    """KEY=VALUE（# 注释 / 空行跳过）—— 只取端点两个键，不打印任何值。"""
    values = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                quotes = (chr(34), chr(39))
                if len(val) >= 2 and val[0] == val[-1] and val[0] in quotes:
                    val = val[1:-1]
                if key:
                    values[key] = val
    except OSError:
        pass
    return values


profile, home = sys.argv[1], sys.argv[2]
lang = sys.argv[3] if len(sys.argv) > 3 else "zh"
# 生效环境：进程环境 > profile.env > shared.env（systemd 的 EnvironmentFile= 即这两份）
env = read_env(os.path.join(home, "shared.env"))
env.update(read_env(os.path.join(home, "profiles", profile, "profile.env")))
for key in (BASE_URL_ENV_VAR, API_STYLE_ENV_VAR, FEISHU_BASE_ENV_VAR):
    if os.environ.get(key):
        env[key] = os.environ[key]

cfg = load_profile_config(profile, home)
model = cfg.get("model") or {}
providers = cfg.get("providers") or {}
provider_name = model.get("provider") or ""
provider_base = ((providers.get(provider_name) or {}) or {}).get("base_url") or ""
raw = resolve_base_url(model, providers, env)
if raw:
    base, err = normalize_base_url(raw)
    if err:
        print("!model\t" + err)
    else:
        official = bool(provider_base) and base == normalize_base_url(provider_base)[0]
        if lang == "en":
            label = "official endpoint" if official else "custom endpoint"
        else:
            label = "官方端点" if official else "自定义端点"
        parts = urlsplit(base)
        scheme = (parts.scheme or "https").lower()
        port = parts.port or (80 if scheme == "http" else 443)
        tls = "0" if scheme == "http" else "1"
        try:
            style = resolve_api_style(model, providers, base, env)
        except Exception:
            style = "invalid value" if lang == "en" else "非法取值"
        # 端点**形态**（明文 http 过公网 / openai_chat 缺版本段 / Azure 形态）：
        # 判据与 config_validator、core/llm.py 是**同一份**（providers/endpoint_checks.py）。
        # 先形态、后可达性 —— 连通 != 路径对（验收见 docs/design/provider-endpoint.md §十 P2）。
        for code, message in endpoint_warnings(base, style):
            print("w\t%s\t%s" % (code, " ".join(str(message).split())))
        print("t\t%s\t%s\t%s\t%s\t%s\t%s" % (label, scheme, parts.hostname or "", port, tls, style))
try:
    fs_base = resolve_feishu_base(env)
except FeishuConfigError as exc:
    print("!feishu\t" + str(exc).replace("\t", " "))
else:
    fs = urlsplit(fs_base)
    fs_scheme = (fs.scheme or "https").lower()
    print("t\t%s\t%s\t%s\t%s\t%s\t" % (
        ("official domain" if fs_base == FEISHU_BASE else "custom domain")
        if lang == "en"
        else ("官方域名" if fs_base == FEISHU_BASE else "自定义域名"),
        fs_scheme, fs.hostname or "",
        fs.port or (443 if fs_scheme == "https" else 80),
        "1" if fs_scheme == "https" else "0",
    ))
' "$PROFILE" "$SHEPHERD_HOME" "$INSTALL_LANG" 2>/dev/null || true)
    if [ "$g_t_lines" -eq 0 ]; then
      doctor_warn "$(bi "G 出站可达性" "G outbound reachability")" "$(bi "取不到目标端点（配置读不到）⇒ 跳过（取不到）" "no target endpoints (config unreadable) ⇒ skipped (unavailable)")" ""
    fi
  fi

  # ── H 框架校验（与 `shepherd profile validate` **同一个校验器**）──────
  # 为什么走库函数而不是 CLI：doctor 的只读契约优先 —— 直接委托同一个
  # `config_validator.validate_config`（CLI 内部就是调它）+ `format_errors`
  # （同一渲染），诊断与措辞逐字一致，也不用为一条校验再起一个进程逐份枚举。
  # 注：`profile validate` 自 0.8.0 起不再构造 Registry、也不落 registry.db
  # （登记表退役，真源是 profiles/<id>/profile.yaml；见 docs/design/profile-registry.md）。
  if [ -n "$py" ] && [ -f "$pyaml" ]; then
    vout="$("$py" -c '
import sys

from shepherd.config_loader import load_profile_config
from shepherd.config_validator import format_errors, validate_config

profile_id, base = sys.argv[1], sys.argv[2]
try:
    cfg = load_profile_config(profile_id, base)
except Exception as exc:
    print("✗ %s: %s" % (profile_id, exc))
    raise SystemExit(3)
errors = validate_config(cfg)
if errors:
    print(format_errors(errors))
    raise SystemExit(1 if any(e.severity == "error" for e in errors) else 0)
print("✓ %s 配置校验通过" % profile_id)
' "$PROFILE" "$SHEPHERD_HOME" 2>&1)"
    vrc=$?
    if [ "$vrc" -eq 0 ] && ! printf '%s' "$vout" | grep -qE "^\[WARNING\]"; then
      doctor_ok "$(bi "H 框架校验" "H framework validation")" "$(bi "配置校验通过（config_validator）" "configuration validated (config_validator)")"
    elif [ "$vrc" -eq 0 ]; then
      doctor_warn "$(bi "H 框架校验" "H framework validation")" "$(bi "通过但有警告: $(printf '%s' "$vout" | grep -vE '^$' | head -n 3 | tr '\n' ' ')" "passed with warning(s): $(printf '%s' "$vout" | grep -E '^\[WARNING\]' | head -n 3 | tr '\n' ' ')")" \
        "$(bi "按提示调整 $pyaml（也可自行跑 shepherd profile validate $PROFILE --base-dir $SHEPHERD_HOME）" "adjust $pyaml as prompted (or run shepherd profile validate $PROFILE --base-dir $SHEPHERD_HOME yourself)")"
    else
      doctor_fail "$(bi "H 框架校验" "H framework validation")" "$(bi "配置校验失败: $(printf '%s' "$vout" | grep -vE '^$' | head -n 3 | tr '\n' ' ')" "configuration validation failed: $(printf '%s' "$vout" | grep -E '^\[(ERROR|WARNING)\]' | head -n 3 | tr '\n' ' ')")" \
        "shepherd profile validate $PROFILE --base-dir $SHEPHERD_HOME"
    fi
  else
    doctor_warn "$(bi "H 框架校验" "H framework validation")" "$(bi "无框架解释器 / 无 profile.yaml ⇒ 跳过硬校验（取不到）" "no framework interpreter / no profile.yaml ⇒ hard validation skipped (unavailable)")" ""
  fi

  # ── 收尾 ────────────────────────────────────────────────────────────
  printf "$(bi '\n— 合计: %d FAIL · %d WARN（只读检查，未改动任何东西）\n' "\n— total: %d FAIL · %d WARN (read-only checks, nothing was changed)\n")" \
    "$DOCTOR_FAILS" "$DOCTOR_WARNS"
  if [ "$DOCTOR_FAILS" -gt 0 ]; then
    printf "$(bi '🩺 结论: 有 FAIL ⇒ 退出码 1（每行上方附修复命令；doctor 不自动修）\n' "🩺 verdict: FAIL present ⇒ exit code 1 (each line carries its fix command above; doctor never auto-fixes)\n")"
    return 1
  fi
  printf "$(bi '🩺 结论: 全绿（或仅 WARN）⇒ 退出码 0\n' "🩺 verdict: all green (or WARN only) ⇒ exit code 0\n")"
  return 0
}

# ══ 可选组件 · 牧笛（A2A 消息总线）· Optional component: Flute ══════════════
# 框架**不内置**牧笛（服务端在另一个仓库）⇒ 本安装器对它的全部动作 = **委派**：
# `curl -fsSL "$SHEPHERD_FLUTE_INSTALL_URL" | bash`。这里不实现它的安装逻辑、也不解析
# 它的参数（第二个真相 = 将来两仓漂移）。设计见 docs/design/configuration.md §7.3。
#
# 决定与委派分两处，但**同一个开关变量** FLUTE_MODE（"" = 未决定 / yes / no）：
#   · 决定：--with-flute / --skip-flute（= 向导作答，等价）；否则收尾时问一句。
#   · 委派：flute_delegate —— 失败隔离（恒 exit 0），不影响框架安装的退出码。
flute_install_url() {
  printf '%s\n' "${SHEPHERD_FLUTE_INSTALL_URL:-$FLUTE_INSTALL_URL_DEFAULT}"
}

# 一句可重试的命令：打印 / 执行 / doctor 的修复提示**同源**（URL 不另抄一份）。
flute_retry_command() {
  printf 'curl -fsSL "%s" | FLUTE_INSTALL_LANG=%s bash' "$(flute_install_url)" "$INSTALL_LANG"
}

# 收尾那一步（**不属九阶段** —— 可选组件不改变安装成败）见后段「可选组件 · 多选菜单」：
# 旧的单问 `flute_offer` 已由 `optional_offer`（牧笛 / Web 壳一次多选）取代，
# 委派实现 `flute_delegate` 与可重试命令 `flute_retry_command` 一字未动。

# 委派：执行**牧笛仓自己的引导件**。恒返回 0 —— 失败隔离的落点就在这一句：
# 牧笛装不成只影响它自己的输出与提示，**不改**调用方的退出码。
flute_delegate() {
  local url="" rc=0 out=""
  url="$(flute_install_url)"
  if [ "$DRY_RUN" -eq 1 ]; then
    # 措辞与 dry_skip 同形（本函数在子命令分派点就要可用，而 dry_skip 定义在其后）
    sayf '   ℹ️  [dry-run] 将委派牧笛引导件: %s\n' \
      '   ℹ️  [dry-run] Will delegate to the Flute bootstrap: %s\n' "$(flute_retry_command)"
    return 0
  fi
  printf '   → 委派牧笛引导件（%s）\n' "$url"
  # 不落日志文件：引导件的输出可能含凭据，而脱敏是安装日志那一段的事（这里只报尾行）。
  out="$(curl -fsSL "$url" 2>&1 | bash 2>&1)"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    printf '   ⚠️  牧笛未装成（引导件退出码 %s）—— **不影响框架安装**（本脚本退出码照旧）\n' "$rc"
    printf '       可重试: %s\n' "$(flute_retry_command)"
    printf '       若卡在「依赖装不上」（可用 cache 里没有需要的版本）: '
    printf 'curl -fsSL "%s" | FLUTE_DEPS_ONLINE=1 bash\n' "$url"
    if [ -n "$out" ]; then
      printf '       引导件最后几行:\n%s\n' "$(printf '%s\n' "$out" | tail -n 5 | sed 's/^/         /')"
    fi
    return 0
  fi
  printf '   ✅ 牧笛引导件执行完成（它的后续步骤见其自身输出；需要完整输出 ⇒ 重跑: %s）\n' \
    "$(flute_retry_command)"
  return 0
}


# 通知桥：牧笛装好之后**顺手开通**（可选；缺凭据/owner 就只打印下一步）。
# 桥是独立组件：开通失败不影响安装，也不影响内核 —— 恒返回 0。
notify_auto_provision() {
  local display="${SHEPHERD_NOTIFY_DISPLAY:-内核通知}"
  local py="$INSTALL_DIR/.venv/bin/python"
  if [ ! -x "$py" ]; then
    return 0
  fi
  if [ -z "${SHEPHERD_FLUTE_ADMIN_TOKEN:-}" ] || [ -z "${SHEPHERD_NOTIFY_OWNER:-}" ]; then
    printf '   ℹ️  通知桥未自动开通（需要 SHEPHERD_FLUTE_ADMIN_TOKEN 与 SHEPHERD_NOTIFY_OWNER）\n'
    printf '       开通命令: %s -m shepherd.notify provision --owner <内核 uid> --display "%s"\n' \
      "$py" "$display"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '   ℹ️  [dry-run] 将开通通知桥（显示名: %s）\n' "$display"
    return 0
  fi
  local flute_url_args=()
  if [ -n "${SHEPHERD_FLUTE_ENDPOINT:-}" ]; then
    flute_url_args=(--flute-url "$SHEPHERD_FLUTE_ENDPOINT")
  fi
  if "$py" -m shepherd.notify provision \
      "${flute_url_args[@]}" \
      --admin-token "$SHEPHERD_FLUTE_ADMIN_TOKEN" \
      --owner "$SHEPHERD_NOTIFY_OWNER" \
      --display "$display" >/dev/null 2>&1; then
    printf '   ✅ 通知桥已开通（显示名: %s）；启用服务: systemctl --user enable --now shepherd-notify\n' "$display"
  else
    printf '   ⚠️  通知桥开通失败（不影响安装）；可重试: %s -m shepherd.notify provision ...\n' "$py"
  fi
  return 0
}


# ══ CLI 入口 · CLI entry（`~/.local/bin/shepherd`）═════════════════════════
# 设计见脚本头「CLI 入口」段。三条纪律（幂等 / 不接管用户文件 / PATH 只提示不改 rc）
# 在这里落地；子命令 `link` 与收尾那条路径**共用**下面的实现（单一真源）。
#
# 为什么落点按 `$HOME`（而不是按 passwd 的登录 home）：安装器的一切落点都**可重定向**
# （HOME / SHEPHERD_HOME / --dir / --unit-dir），否则隔离环境无法验证 —— 与单元目录
# 同款口径。真实登录 home 只在与 `$HOME` 不同这一点上**可能是**「敲不到命令」的原因，
# 但那属于用户 shell 的 PATH 配置，本脚本不擅自处置（见下 PATH 提示）。

# 落点里的框架 CLI 入口（console script，由 python-deps 阶段装出）
cli_entry_path() { printf '%s\n' "$INSTALL_DIR/.venv/bin/shepherd"; }
# 建链目录：用户级标准 bin（`$HOME` 可重定向 ⇒ 测试与隔离环境可用）
cli_link_dir() { printf '%s\n' "${HOME%/}/.local/bin"; }
cli_link_path() { printf '%s/shepherd\n' "$(cli_link_dir)"; }

# 一句**可复制**的修正命令（建链 + PATH）—— 「不在 $PATH」提示与 doctor 的 B5 修复
# **同源**（两处措辞不各写一份）。
cli_link_fix_command() {
  printf 'ln -sfn %s %s && export PATH="%s:$PATH"' \
    "$(cli_entry_path)" "$(cli_link_path)" "$(cli_link_dir)"
}

# `$PATH` 里是否含某目录（按 `:` 分隔的**整段**比，不做子串匹配 —— 否则
# `<某目录>-old` 这种同前缀的邻居会被误判成「已含该目录」）。
path_has_dir() {  # <dir>
  case ":${PATH:-}:" in
    *":$1:"*) return 0 ;;
  esac
  return 1
}

# 「这个软链是不是本安装器建的」：判据是**目标形态** `*/.venv/bin/shepherd`
# （本安装器的入口长这样）。判形态而不是判「等于当前落点」，是为了落点搬迁后
# 重跑能**幂等重指**（否则旧链会被当成外来文件、永远告警）。
is_framework_cli_link() {  # <path>
  [ -L "$1" ] || return 1
  local _t=""
  _t="$(readlink -- "$1" 2>/dev/null)" || return 1
  case "$_t" in
    */.venv/bin/shepherd) return 0 ;;
  esac
  return 1
}

# 建链（幂等；失败一律**不改调用方退出码** —— 它是便利设施，网关不依赖它）。
link_cli_entry() {
  local _dir="" _entry="" _link=""
  if [ "$LINK" -ne 1 ]; then
    say '   ℹ️  --no-link：跳过 CLI 入口建链（其余照旧）' \
      '   ℹ️  --no-link: skipping the CLI entry link (everything else stays the same)'
    return 0
  fi
  _dir="$(cli_link_dir)"; _entry="$(cli_entry_path)"; _link="$(cli_link_path)"
  if [ "$DRY_RUN" -eq 1 ]; then
    # 措辞与 dry_skip 同形**内联**：本函数在子命令分派点（`link`）就要可用，
    # 而 dry_skip 定义在其后 —— 与 flute_delegate 同一处坑、同一处理。
    sayf '   ℹ️  [dry-run] 将 建 CLI 入口软链（%s → %s）\n' \
      '   ℹ️  [dry-run] Will create the CLI entry symlink (%s -> %s)\n' "$_link" "$_entry"
    return 0
  fi
  # 落点里没有入口 ⇒ **不落悬空软链**（根因在第 3/4 阶段，这里不重复判死）
  if [ ! -x "$_entry" ]; then
    sayf '   ⚠️  落点里没有 CLI 入口（%s）⇒ 跳过建链（与解释器/依赖同因）\n' \
      '   ⚠️  No CLI entry in the install dir (%s) => skipping the link (same cause as interpreter/deps)\n' "$_entry"
    return 0
  fi
  if ! mkdir -p "$_dir" 2>/dev/null; then
    sayf '   ⚠️  建不了 %s ⇒ 跳过建链\n' \
      '   ⚠️  Cannot create %s => skipping the link\n' "$_dir"
    return 0
  fi
  # 幂等 + 外来文件保护：只有「不存在」或「已是本安装器的软链」才写；其余**只告警**
  if [ -e "$_link" ] || [ -L "$_link" ]; then
    if ! is_framework_cli_link "$_link"; then
      sayf '   ⚠️  %s 已存在且**不是本安装器的软链** ⇒ 不覆盖（它归你/别的工具管）\n' \
        '   ⚠️  %s exists and is NOT this installer'"'"'s symlink => not overwriting (it belongs to you or another tool)\n' "$_link"
      say '       要交给本安装器管理，请先自行移除该文件或换个入口名。' \
        '       To let this installer manage it, remove that file or choose another entry name.' >&2
      return 0
    fi
  fi
  if ! ln -sfn -- "$_entry" "$_link" 2>/dev/null; then
    sayf '   ⚠️  建链失败：%s → %s\n' \
      '   ⚠️  Failed to create the link: %s -> %s\n' "$_link" "$_entry"
    return 0
  fi
  sayf '   ✅ CLI 入口: %s → %s\n' '   ✅ CLI entry: %s -> %s\n' "$_link" "$_entry"
  if path_has_dir "$_dir"; then
    sayf '   ℹ️  %s 已在 $PATH ⇒ 直接敲 `shepherd`\n' \
      '   ℹ️  %s is already on $PATH => run `shepherd` directly\n' "$_dir"
  else
    # 不许静默：说清**加什么、加到哪**；**不擅自改用户的 shell rc**
    sayf '   ⚠️  %s 不在 $PATH ⇒ 现在还敲不到 `shepherd`：\n' \
      '   ⚠️  %s is not on $PATH => `shepherd` is not runnable yet:\n' "$_dir"
    sayf '       本 shell 立刻生效: export PATH="%s:$PATH"\n' \
      '       For this shell now: export PATH="%s:$PATH"\n' "$_dir"
    say '       永久生效（本脚本**不改**你的 shell rc）: 把上一行追加到 ~/.bashrc 或 ~/.profile' \
      '       Persist it (this script does NOT edit your shell rc): append the line above to ~/.bashrc or ~/.profile'
  fi
  return 0
}

# ══ 自取工具链 · Self-bootstrapped toolchain ═════════════════════════════════
# 版本 pin（`UV_PIN_VERSION` / `PY_PIN_VERSION`）与 SHA256 说明见**默认值段**（doctor 早于本段
# 就要报版本号 ⇒ 它们是默认值，不是本段的私有常量）。本段只放取用逻辑。

# 本机 → pin 表的 target 键（`<os>-<arch>`，Linux 另分 glibc / musl）。
# 不支持的平台 ⇒ 返回 1（调用方**明说**，不许静默降级成别的产物）。
uv_bootstrap_target() {
  local _os="" _arch="" _libc=""
  case "$(uname -s)" in
    Linux)  _os="linux" ;;
    Darwin) _os="darwin" ;;
    *) return 1 ;;
  esac
  case "$(uname -m)" in
    x86_64|amd64)   _arch="x86_64" ;;
    aarch64|arm64)  _arch="aarch64" ;;
    *) return 1 ;;
  esac
  if [ "$_os" = "darwin" ]; then
    printf 'darwin-%s\n' "$_arch"
    return 0
  fi
  # Linux 分 glibc / musl 两种产物。判据照 Hermes：先看 `ldd --version` 自报，
  # 再落到 musl 的动态加载器文件是否存在（两者都指向 musl 才选 musl）。
  _libc="$(ldd --version 2>&1 || true)"
  case "$_libc" in
    *musl*) printf 'linux-%s-musl\n' "$_arch"; return 0 ;;
  esac
  if compgen -G '/lib/ld-musl-*.so.1' >/dev/null 2>&1; then
    printf 'linux-%s-musl\n' "$_arch"
    return 0
  fi
  printf 'linux-%s\n' "$_arch"
}

# 填 UV_PIN_URL / UV_PIN_SHA256（按 target 键）。未知 target ⇒ 返回 1。
# SHA256 现取自官方 release（astral-sh/uv <version> 的发布产物，2026-10-08 现算）。
uv_pin_for_target() {
  UV_PIN_URL=""
  UV_PIN_SHA256=""
  local _file=""
  case "$1" in
    linux-x86_64)
      _file="uv-x86_64-unknown-linux-gnu.tar.gz"
      UV_PIN_SHA256="$UV_SHA_LINUX_X86_64" ;;
    linux-aarch64)
      _file="uv-aarch64-unknown-linux-gnu.tar.gz"
      UV_PIN_SHA256="$UV_SHA_LINUX_AARCH64" ;;
    linux-x86_64-musl)
      _file="uv-x86_64-unknown-linux-musl.tar.gz"
      UV_PIN_SHA256="$UV_SHA_LINUX_X86_64_MUSL" ;;
    linux-aarch64-musl)
      _file="uv-aarch64-unknown-linux-musl.tar.gz"
      UV_PIN_SHA256="$UV_SHA_LINUX_AARCH64_MUSL" ;;
    darwin-x86_64)
      _file="uv-x86_64-apple-darwin.tar.gz"
      UV_PIN_SHA256="$UV_SHA_DARWIN_X86_64" ;;
    darwin-aarch64)
      _file="uv-aarch64-apple-darwin.tar.gz"
      UV_PIN_SHA256="$UV_SHA_DARWIN_AARCH64" ;;
    *) return 1 ;;
  esac
  UV_PIN_URL="https://github.com/astral-sh/uv/releases/download/$UV_PIN_VERSION/$_file"
  return 0
}

# 自取**是否可行**（不真下载，只判静态条件）：本平台在 pin 表内 + 有下载工具。
# doctor 的 A5/A6 与第 1 步的前提检查**共用**这一条，口径不许漂移。
uv_self_fetch_available() {
  uv_bootstrap_target >/dev/null 2>&1 || return 1
  command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || return 1
  return 0
}

# 自取失败的四类文案（下载 / 校验 / 解包 / 不可执行）—— 四者**可辨**，
# 不把底层工具的输出直接抛给用户。
uv_fail() { printf '⛔ 自取 uv 失败：%s\n' "$1" >&2; }

# 一次下载（curl 优先，wget 兜底）。<url> 可为 http(s) / file:// / **本地路径**。
# 本地路径（不带 scheme）先归一到 file://<绝对路径>：curl 收到裸路径会当 URL 解析并报
# `(3) URL rejected: No host part in the URL`（离线 / 内网自备产物正是这种给法）。
uv_fetch() {  # <url> <out>
  local _u="$1"
  case "$_u" in
    *://*) : ;;
    *) _u="file://$(readlink -f -- "$_u" 2>/dev/null || printf '%s' "$_u")" ;;
  esac
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf "$_u" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$2" "$_u"
  else
    return 127
  fi
}

uv_sha256() {  # <file> → 摘要（无工具 ⇒ 空）
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" 2>/dev/null | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1
  fi
}

# 自取 pinned uv（免 sudo）。落点：$SHEPHERD_HOME/tools/uv-<版本>-<target>/uv。
#   ① 机器上已有 uv（PATH）⇒ 直接复用（本框架尊重既有的 uv，不重复下载）；
#   ② 否则取官网 pinned 产物 → **SHA256 校验** → 解包 → 装进私有 store → 试跑验证。
# 成功后被调用方通过 $UV_CMD 使用；失败返回 1 并已打印**分因**文案。
UV_CMD=""
ensure_uv() {
  [ -n "$UV_CMD" ] && return 0
  if command -v uv >/dev/null 2>&1; then
    UV_CMD="$(command -v uv)"
    printf '   ℹ️  复用本机 uv: %s（%s）\n' "$UV_CMD" "$("$UV_CMD" --version 2>/dev/null | head -n 1)"
    return 0
  fi

  local _target="" _store="" _entry="" _tmp="" _primary="" _mirror="" _expect=""
  local _from="" _digest="" _unpacked=""
  if ! _target="$(uv_bootstrap_target)"; then
    uv_fail "本平台（$(uname -s) $(uname -m)）没有对应的 pinned 产物 —— 请自行安装 uv 后重跑：curl -LsSf https://astral.sh/uv/install.sh | sh"
    return 1
  fi
  if ! uv_pin_for_target "$_target"; then
    uv_fail "pin 表里没有 $_target 的产物 —— 请自行安装 uv 后重跑：curl -LsSf https://astral.sh/uv/install.sh | sh"
    return 1
  fi

  _store="$SHEPHERD_HOME/tools"
  _entry="$_store/uv-$UV_PIN_VERSION-$_target"
  UV_CMD="$_entry/uv"
  # 既有产物坏了（存在但跑不起来）⇒ 清掉重取（幂等只补差，不留坏产物）
  if [ -x "$UV_CMD" ] && ! "$UV_CMD" --version >/dev/null 2>&1; then
    rm -rf "$_entry"
  fi
  if [ ! -x "$UV_CMD" ]; then
    _expect="$UV_PIN_SHA256"
    [ -n "${SHEPHERD_UV_SHA256:-}" ] && _expect="$SHEPHERD_UV_SHA256"
    _primary="${SHEPHERD_UV_URL:-$UV_PIN_URL}"
    _mirror=""
    # 镜像只在**没显式给来源**时兜底（显式给了 URL 就尊重它，不再猜第二个地址）
    if [ -z "${SHEPHERD_UV_URL:-}" ] && [ -n "${SHEPHERD_UV_MIRROR:-}" ]; then
      _mirror="${SHEPHERD_UV_MIRROR%/}/$_expect/uv-$UV_PIN_VERSION-$_target.tar.gz"
    fi
    _tmp="$(mktemp -d 2>/dev/null || printf '%s/shepherd-uv-bootstrap.%s' "${TMPDIR:-/tmp}" "$$")"
    mkdir -p "$_tmp"

    if uv_fetch "$_primary" "$_tmp/uv.tar.gz"; then
      _from="$_primary"
    elif [ -n "$_mirror" ] && uv_fetch "$_mirror" "$_tmp/uv.tar.gz"; then
      _from="$_mirror"
    else
      rm -rf "$_tmp"
      uv_fail "下载失败：$_primary 取不下来（网络不可达 / 地址错误）${_mirror:+，镜像 $_mirror 同样失败}"
      return 1
    fi

    _digest="$(uv_sha256 "$_tmp/uv.tar.gz")"
    if [ -z "$_digest" ]; then
      rm -rf "$_tmp"
      uv_fail "校验失败：本机既无 sha256sum 也无 shasum，无法校验产物完整性"
      return 1
    fi
    if [ "$_digest" != "$_expect" ]; then
      rm -rf "$_tmp"
      uv_fail "校验失败：$_from 的 SHA256 与期望不符（期望 $_expect，实得 $_digest）—— 产物被篡改或来源不对，已拒绝"
      return 1
    fi

    if ! tar -xzf "$_tmp/uv.tar.gz" -C "$_tmp"; then
      rm -rf "$_tmp"
      uv_fail "解包失败：下载物不是有效的 tar.gz（传输被截断 / 产物损坏）"
      return 1
    fi
    _unpacked="$(find "$_tmp" -mindepth 1 -maxdepth 2 -name uv -type f | head -n 1)"
    if [ -z "$_unpacked" ]; then
      rm -rf "$_tmp"
      uv_fail "解包失败：压缩包里没有 uv 可执行文件"
      return 1
    fi
    mkdir -p "$_entry"
    mv "$_unpacked" "$UV_CMD"
    chmod +x "$UV_CMD"
    rm -rf "$_tmp"
    if ! "$UV_CMD" --version >/dev/null 2>&1; then
      # 文案带上**真实路径**（先把该说的说完，再清理变量）—— 曾经这里引用了不存在的
      # `$_UV_CMD`，在 `set -u` 下直接以 unbound variable 中止，用户看不到分因文案。
      uv_fail "不可执行：$UV_CMD 已落到私有 store 但跑不起来（架构不匹配 / 产物损坏）—— 已清理，重跑可重取"
      rm -rf "$_entry"
      UV_CMD=""
      return 1
    fi
  fi
  printf '   ✅ 自取 uv %s（%s）→ %s\n' "$UV_PIN_VERSION" "$_target" "$UV_CMD"
  return 0
}

# 自取 / 挑选 Python（免 sudo，顺序照 Hermes）：请求**精确补丁号** $PY_PIN_VERSION
# （= 3.14.7，与 bundle 同一个版本常量）。为什么不再只钉 major.minor：补丁号由上游索引
# 决定的时代已经结束 —— 3.14 现在解析到 3.14.5，只写 3.14 时兜底装到的补丁号随「装的
# 那天」漂移，「统一到 3.14.7」在兜底场景就失效了（而这正是最需要它的时候）。
# 结果写入**全局 PY_PATH**（解释器绝对路径），**不走 stdout** —— 本函数内部有 UI 输出
# （run 的进度行 / 下载进度），stdout 一旦被 `$(...)` 捕获，UI 就会混进值里：
# 实测 `uv venv --python "$(...)"` 收到一段多行文本 ⇒ `No interpreter found at path`。
# 值通道与 UI 通道分离，这类污染在结构上不可能再发生。
# 顺序：uv 已托管的同版本 → 系统里同版本 → `uv python install`（uv 自己下载托管解释器）
#   → 校验可执行 + **版本自证**（`python -V` 必须自报 $PY_PIN_VERSION）。
# 取不到 / 自证不符 ⇒ 返回 1（**硬失败**）：不回落、不降级到别的补丁号 —— 降级只会
# 让同一台机器出现两个 3.14.x，把「版本统一」变成一句空话。
# 注意：uv 不可得（ensure_uv 失败）不走这里 ⇒ 调用方仍可用 python3 -m venv 兜底。
PY_PATH=""

#: 兜底路径失败的唯一文案出口：**两条出路** + 「不回落」的明确说明。
#: 两条出路必须都写：① 装 bundle（零网络、版本随产物固定）；② 确认上游确有该精确
#: 版本的资产再重跑。只说「失败」而不给出路，用户只能猜。
bootstrap_python_fail() {
  printf '⛔ 兜底自取 Python %s 失败：%s\n' "$PY_PIN_VERSION" "$1" >&2
  printf '   两条出路：\n' >&2
  printf '     ① 装 bundle（内置运行时，零网络、版本随产物固定）：bash scripts/install.sh --bundle <bundle 路径>\n' >&2
  printf '     ② 确认上游有 Python %s 资产后重跑：uv python install %s 应能取到（python-build-standalone %s）\n' \
    "$PY_PIN_VERSION" "$PY_PIN_VERSION" "$PY_PIN_RELEASE" >&2
  printf '   不回落：不会退回 3.14 再装一个别的补丁号（那会让同机出现两个 3.14.x，「统一版本」失效）\n' >&2
}

bootstrap_python() {
  local _py="" _pv=""
  PY_PATH=""
  _py="$("$UV_CMD" python find --managed-python "$PY_PIN_VERSION" 2>/dev/null || true)"
  if [ -z "$_py" ]; then
    _py="$("$UV_CMD" python find --system --no-project "$PY_PIN_VERSION" 2>/dev/null || true)"
  fi
  if [ -z "$_py" ]; then
    # uv 自己下载托管解释器（--no-bin：不往 PATH 里放 shim；--no-registry：不查注册表）
    if ! run "自取 Python $PY_PIN_VERSION" "$UV_CMD" python install --no-bin --no-registry "$PY_PIN_VERSION"; then
      bootstrap_python_fail "uv 下载托管解释器未成功（网络不可达 / 上游没有 $PY_PIN_VERSION 资产 / 托管目录不可写）"
      return 1
    fi
    _py="$("$UV_CMD" python find --managed-python "$PY_PIN_VERSION" 2>/dev/null || true)"
  fi
  # 值必须是**单行**、且真可执行（多行 = 值通道被污染，宁可早失败也不把垃圾喂给 uv）
  case "$_py" in
    *"
"*) _py="" ;;
  esac
  if [ -z "$_py" ] || [ ! -x "$_py" ]; then
    bootstrap_python_fail "解析不到可执行的解释器"
    return 1
  fi
  # 版本自证（与 bundle 路径同一判据）：**真跑**解释器，自报必须是精确的 pin 版本。
  # 只信 `python -V`，不信「uv 说它是 3.14.7」—— 白拿到的可能是系统里另一个 3.14.x。
  _pv="$("$_py" -V 2>&1 | head -n 1)"
  case "$_pv" in
    "Python $PY_PIN_VERSION"|"Python $PY_PIN_VERSION "*) : ;;
    *)
      bootstrap_python_fail "解释器自证为「${_pv:-取不到版本}」，不是 Python $PY_PIN_VERSION"
      return 1 ;;
  esac
  PY_PATH="$_py"
  return 0
}

# ══ 内置运行时 bundle · Bundled runtime ═════════════════════════════════════
# 设计：docs/design/bundled-runtime.md（形态对齐 Hermes 的包仓库模型：store + facts + uv cache）
#
# 为什么要有它
#   原先「下载」站在安装路径的关键位置上：解释器要联网取、依赖要联网解析 ⇒ 网络抖一下
#   （大文件被截断 / 长时间无响应）安装整体失败，还被包装成「压缩包损坏」（指错方向）。
#   现在工具链随发布产物分发：一次拿到完整包，之后**零网络**。
#
# 解析顺序（内置包优先，下载退到最后）
#   ① `--bundle PATH`   ② `$SHEPHERD_BUNDLE`   ③ 安装器同目录 `dist/`
#   ④ 发布地址（**必须**有 pinned 摘要，否则拒绝下载）  ⑤ 最后才回落到联网自取
#
# 失败分因（四类，各自独立文案 + 独立退出码，**不共用一句**笼统报错）
#   20 bundle 摘要不符（截断 / 篡改 —— 在解压之前就拒绝）
#   21 归档损坏（bundle 解不开 / 里面的 dist 压缩包坏了）
#   22 版本不符（产物版本与本安装器 pin 不匹配 / 自证跑不过）
#   23 离线解析失败（uv cache 与锁定清单漂移）

#: 解析结果（bundle_resolve 填）—— 一处存放，别的函数只读
BUNDLE_SRC=""        # 来源（本地路径或 URL）
BUNDLE_FROM=""       # 人话标签（--bundle / SHEPHERD_BUNDLE / dist/ / 发布地址）
BUNDLE_FILE=""       # 本地文件（URL 下载后也落到本地）
BUNDLE_DIGEST=""     # 实得 sha256
BUNDLE_EXPECT=""     # 期望 sha256（空 = 没有 pin，只记录不闸门）
BUNDLE_ROOT=""       # 解开后的 bundle 根目录（manifest.json 所在）
BUNDLE_BUILT_AT=""   # manifest 里的 built_at
BUNDLE_REQ_LOCK=""   # 锁定清单（bundle 内，落地后指向 tools 下那份）
#: 安装结果（bundle_install_toolchain 填）
BUNDLE_USED=0
BUNDLE_PY=""         # 内置解释器绝对路径
BUNDLE_UV=""         # 内置 uv 绝对路径
BUNDLE_CACHE=""      # 内置 uv-cache（绝对路径）

# 四类失败的**唯一出口**：文案各写各的，退出码各是各的。
bundle_fail() {  # <退出码> <一句话：哪一类失败 + 实情> <下一句：怎么办>
  printf '⛔ %s\n' "$2" >&2
  [ -n "${3:-}" ] && printf '   %s\n' "$3" >&2
  return "$1"
}

# 从一份**我们自己生成**的 JSON 里取字符串字段（不引 jq、不要求本机有 python3）。
# 只在 `<顶层键>` 那个对象内部找 `<字段名>` —— 否则 `version` / `entry` / `target` 在
# uv 与 python 两个包里各有一份，会串味。够用即止：只读 build.sh 写出来的缩进形态。
json_obj_str() {  # <文件> <顶层键> <字段名>
  awk -v top="\"$2\":" -v field="\"$3\":" '
    function nchr(s, c,   n, i) { n = 0; for (i = 1; i <= length(s); i++) if (substr(s, i, 1) == c) n++; return n }
    { lines[NR] = $0 }
    END {
      started = 0; depth = 0
      for (i = 1; i <= NR; i++) {
        l = lines[i]
        if (!started) {
          if (index(l, top) > 0 && nchr(l, "{") > 0) {
            started = 1; depth = nchr(l, "{") - nchr(l, "}")
            if (depth <= 0) exit
          }
          continue
        }
        if (index(l, field) > 0) {
          v = l
          sub(/^[^:]*:[ ]*"/, "", v)
          sub(/".*$/, "", v)
          print v; exit
        }
        depth += nchr(l, "{") - nchr(l, "}")
        if (depth <= 0) exit
      }
    }
  ' "$1"
}

# shepherd 版本（bundle 文件名与 install.json 用）。来源：$SHEPHERD_VERSION > 检出 pyproject；
# 都没有 ⇒ 空（**不造**默认版本号 —— 造了就是第三份真相）。
shepherd_version() {
  if [ -n "${SHEPHERD_VERSION:-}" ]; then printf '%s' "$SHEPHERD_VERSION"; return 0; fi
  local _py="$SCRIPT_REPO/pyproject.toml"
  [ -f "$_py" ] || return 0
  awk -F'"' '/^version[ ]*=/ { print $2; exit }' "$_py" 2>/dev/null
}

bundle_base_name() { printf 'shepherd-bundle-%s-%s' "$(shepherd_version)" "$BUNDLE_TARGET"; }

#: 产物是不是 gzip 变体（显式 --bundle 时按扩展名判，不靠本机能力猜）
bundle_is_gz() { case "${1:-}" in *.tar.gz|*.tgz) return 0 ;; *) return 1 ;; esac; }

#: 远端/默认产物名：本机有 zstd 能力就用 zst（更小），否则用 gz（免工具）
bundle_name() {
  if bundle_prefers_zst; then
    printf '%s.tar.zst' "$(bundle_base_name)"
  else
    printf '%s.tar.gz' "$(bundle_base_name)"
  fi
}

# 本机是不是 bundle 的 target（只做 linux-x64；别的平台**明说**不支持，不静默降级）
bundle_platform_ok() {
  [ "$(uname -s)" = "Linux" ] || return 1
  case "$(uname -m)" in x86_64|amd64) return 0 ;; *) return 1 ;; esac
}

# 期望摘要：--bundle-sha256 / $SHEPHERD_BUNDLE_SHA256 > 边车 `<bundle>.sha256` >
# 同目录 `SHA256SUMS` > 发布地址的 pin。都没有 ⇒ 空（调用方只记录实得摘要并**明说**）。
bundle_expected_sha() {
  local _f="$1" _side="" _sums="" _hit=""
  if [ -n "$BUNDLE_SHA256" ]; then printf '%s' "$BUNDLE_SHA256"; return 0; fi
  if [ -n "${SHEPHERD_BUNDLE_SHA256:-}" ]; then printf '%s' "$SHEPHERD_BUNDLE_SHA256"; return 0; fi
  _side="$_f.sha256"
  if [ -f "$_side" ]; then
    awk '{ print $1; exit }' "$_side" 2>/dev/null
    return 0
  fi
  _sums="$(dirname -- "$_f")/SHA256SUMS"
  if [ -f "$_sums" ]; then
    _hit="$(awk -v b="$(basename -- "$_f")" '$2 == b || $2 == "*" b { print $1; exit }' "$_sums" 2>/dev/null)"
    [ -n "$_hit" ] && { printf '%s' "$_hit"; return 0; }
  fi
  bundle_pin_sha "$_f"
}

# 发布 pin 的**取值口**（按产物格式分开）：
#   显式 BUNDLE_PIN_SHA256 / BUNDLE_GZ_PIN_SHA256
#   > `scripts/bundle/bundle.sha256`（zst）/ `bundle-gz.sha256`（gz，build.sh --pin 落盘）
#   > 空。空 ⇒ 第 ④ 级「发布地址」拒绝下载（不校验的产物不装）。
bundle_pin_sha() {  # [产物名] —— 省略时按本机首选格式
  local _name="${1:-$(bundle_name)}" _p="" _v=""
  if bundle_is_gz "$_name"; then
    if [ -n "${BUNDLE_GZ_PIN_SHA256:-}" ]; then printf '%s' "$BUNDLE_GZ_PIN_SHA256"; return 0; fi
    set -- "$SCRIPT_DIR/bundle/bundle-gz.sha256" "$SCRIPT_REPO/scripts/bundle/bundle-gz.sha256"
  else
    if [ -n "${BUNDLE_PIN_SHA256:-}" ]; then printf '%s' "$BUNDLE_PIN_SHA256"; return 0; fi
    set -- "$SCRIPT_DIR/bundle/bundle.sha256" "$SCRIPT_REPO/scripts/bundle/bundle.sha256"
  fi
  for _p in "$@"; do
    [ -f "$_p" ] || continue
    _v="$(awk 'NF { print $1; exit }' "$_p" 2>/dev/null)"
    [ -n "$_v" ] && { printf '%s' "$_v"; return 0; }
  done
  printf '%s' ""
}

# 解析 bundle 来源（不下载、不校验）。返回 0 = 有候选；1 = 三级都没有（⇒ 调用方走回落）
bundle_resolve() {
  local _cand=""
  BUNDLE_SRC=""; BUNDLE_FROM=""; BUNDLE_FILE=""
  # ① --bundle（显式指定：内网 / 离线 / 测试）
  if [ -n "$BUNDLE_PATH" ]; then
    BUNDLE_SRC="$BUNDLE_PATH"; BUNDLE_FROM="--bundle 显式指定"; BUNDLE_FILE="$BUNDLE_PATH"
    return 0
  fi
  # ② $SHEPHERD_BUNDLE
  if [ -n "${SHEPHERD_BUNDLE:-}" ]; then
    BUNDLE_SRC="$SHEPHERD_BUNDLE"; BUNDLE_FROM="SHEPHERD_BUNDLE 环境变量"; BUNDLE_FILE="$SHEPHERD_BUNDLE"
    return 0
  fi
  # ③ 安装器同目录的 dist/（发布包形态：install.sh 与 dist/ 并排），再退到检出根的 dist/
  # 两种格式都在时按本机能力选：有 zstd 用 zst，没有就用 gz（不让用户先装工具）
  local _d="" _z="" _g=""
  for _d in "$SCRIPT_DIR/dist" "$SCRIPT_REPO/dist"; do
    [ -d "$_d" ] || continue
    _z="$(ls -1t "$_d"/shepherd-bundle-*-"$BUNDLE_TARGET".tar.zst 2>/dev/null | head -n 1)"
    _g="$(ls -1t "$_d"/shepherd-bundle-*-"$BUNDLE_TARGET".tar.gz 2>/dev/null | head -n 1)"
    if bundle_prefers_zst; then _cand="${_z:-$_g}"; else _cand="${_g:-$_z}"; fi
    # 本地残留的产物可能只有 zst，而目标机没有 zstd：这时**不能**选它，
    # 否则永远不会去发布地址取 gz，最后以「解压失败」收尾。
    if [ -n "$_cand" ] && ! bundle_can_extract "$_cand"; then
      sayf '   ⚠️  本地产物解不了（%s；本机缺 zstd）⇒ 忽略它，继续找可解 / 可下载的产物\n' \
           '   ⚠️  Local bundle cannot be extracted (%s; zstd missing) ⇒ ignore it and keep looking for a usable or downloadable artifact\n' "$_cand"
      _cand=""
    fi
    if [ -n "$_cand" ]; then
      BUNDLE_SRC="$_cand"; BUNDLE_FROM="同目录 dist/"; BUNDLE_FILE="$_cand"
      return 0
    fi
  done
  # ④ 发布地址 —— **必须**有 pinned 摘要：没有摘要的远端产物一律不装（拒绝未校验）
  local _ver="" _name="" _names=()
  _ver="$(shepherd_version)"
  if [ -n "$_ver" ]; then
    if bundle_prefers_zst; then
      _names=("shepherd-bundle-$_ver-$BUNDLE_TARGET.tar.zst" "shepherd-bundle-$_ver-$BUNDLE_TARGET.tar.gz")
    else
      _names=("shepherd-bundle-$_ver-$BUNDLE_TARGET.tar.gz" "shepherd-bundle-$_ver-$BUNDLE_TARGET.tar.zst")
    fi
    for _name in "${_names[@]}"; do
      [ -n "$(bundle_pin_sha "$_name")" ] || continue
      _url="${BUNDLE_URL_BASE%/}/$_name"
      BUNDLE_SRC="$_url"; BUNDLE_FROM="$(bi '发布地址（pinned 摘要）' 'release URL (pinned digest)')"
      return 0
    done
    printf '   ⚠️  发布地址上没有带 pinned 摘要的 bundle（BUNDLE_PIN_SHA256 / BUNDLE_GZ_PIN_SHA256 均为空）⇒ 拒绝下载：不校验的产物不装\n'
    printf '      （本地有产物就用 --bundle <路径>，或按 scripts/bundle/build.sh 自建并给出 .sha256 边车）\n'
    return 1
  fi
  return 1
}

# 把来源落到本地文件（本地路径直接用；URL 才下载）
bundle_fetch() {
  case "$BUNDLE_SRC" in
    *://*) : ;;
    *) BUNDLE_FILE="$BUNDLE_SRC"; return 0 ;;
  esac
  local _tmp="" _tmpname=""
  _tmpname="${BUNDLE_SRC%%\?*}"      # 去掉 query string
  _tmpname="${_tmpname##*/}"         # 只留文件名（URL 或本地路径都适用）
  [ -n "$_tmpname" ] || _tmpname="$(bundle_name)"
  _tmp="$(mktemp -d 2>/dev/null || printf '%s/shepherd-bundle.%s' "${TMPDIR:-/tmp}" "$$")"
  mkdir -p "$_tmp"
  if ! uv_fetch "$BUNDLE_SRC" "$_tmp/$_tmpname"; then
    rm -rf "$_tmp"
    printf '⛔ bundle 取不下来：%s（网络不可达 / 地址错误）\n' "$BUNDLE_SRC" >&2
    return 1
  fi
  BUNDLE_FILE="$_tmp/$_tmpname"
  BUNDLE_TMPDIR="$_tmp"
  return 0
}

# 摘要闸门（设计 §5 第 1 步 / 验收第 4 条）：**在解压之前**，不符就停。
bundle_verify_digest() {
  local _got="" _exp=""
  if [ ! -f "$BUNDLE_FILE" ]; then
    bundle_fail "$EXIT_BUNDLE_ARCHIVE" \
      "内置运行时归档不存在：$BUNDLE_FILE（来源：$BUNDLE_FROM）" \
      "核对 --bundle 路径 / 重新构建（scripts/bundle/build.sh）"
    return $?
  fi
  _got="$(uv_sha256 "$BUNDLE_FILE")"
  if [ -z "$_got" ]; then
    bundle_fail "$EXIT_BUNDLE_DIGEST" \
      "bundle 摘要算不出来：本机既无 sha256sum 也无 shasum（无法校验产物完整性）" \
      "装 coreutils（sha256sum）后重跑"
    return $?
  fi
  BUNDLE_DIGEST="$_got"
  _exp="$(bundle_expected_sha "$BUNDLE_FILE")"
  BUNDLE_EXPECT="$_exp"
  if [ -z "$_exp" ]; then
    printf '   ⚠️  bundle 没有随附摘要（无 --bundle-sha256 / *.sha256 / pin）⇒ 只记录实得摘要，摘要闸门未生效\n'
    return 0
  fi
  if [ "$_got" != "$_exp" ]; then
    bundle_fail "$EXIT_BUNDLE_DIGEST" \
      "内置运行时 bundle 摘要不符：期望 $_exp，实得 $_got —— 产物被截断或篡改，已在**解压之前**拒绝（exit $EXIT_BUNDLE_DIGEST）" \
      "重新取一遍产物（传输截断是常见原因）；来源：$BUNDLE_FROM $BUNDLE_SRC"
    return $?
  fi
  sayf '   ✅ bundle 摘要校验通过（sha256 %s…）\n' \
       '   ✅ bundle digest verified (sha256 %s…)\n' "${_got:0:12}"
  return 0
}

# 解包 bundle 到临时目录，并读 manifest/facts（不动 $SHEPHERD_HOME）
# 解压能力：优先 zstd 管道（不依赖 tar 版本），其次 tar 自带 --zstd。
# 两者都没有是**环境问题**，不是产物问题 —— 绝不能报「包坏了」。
bundle_has_zstd() { command -v zstd >/dev/null 2>&1; }
bundle_tar_supports_zstd() { tar --help 2>/dev/null | grep -q -- '--zstd'; }
#: 本机是否有 zstd 解压能力（决定默认选哪种产物）。
#: 只认**真的 zstd 命令**：`tar --help` 里出现 `--zstd` 不代表这台机器能跑
#: （GNU tar 的 --zstd 仍要 exec 外部 zstd；只凭 help 选 zst 会以「解压工具不可用」收尾）。
bundle_prefers_zst() { bundle_has_zstd; }
#: gzip 兜底能力：gzip 命令，或 tar 自带 gzip 支持（GNU / BusyBox 都有）
bundle_has_gzip() { command -v gzip >/dev/null 2>&1 || tar --help 2>/dev/null | grep -q -- 'gzip'; }
#: 按**文件格式**判断能否解（显式 --bundle 时不能拿本机首选格式猜）
bundle_can_extract() {
  if bundle_is_gz "$1"; then bundle_has_gzip; else bundle_prefers_zst; fi
}

bundle_unpack() {
  local _tmp="" _root="" _err="" _why="" _tail=""
  _tmp="$(mktemp -d 2>/dev/null || printf '%s/shepherd-bundle-x.%s' "${TMPDIR:-/tmp}" "$$")"
  mkdir -p "$_tmp"
  _err="$(mktemp 2>/dev/null || printf '%s/shepherd-bundle-err.%s' "${TMPDIR:-/tmp}" "$$")"

  case "$BUNDLE_FILE" in
    *.tar.gz|*.tgz)
      # gzip 兜底产物：gzip 是 POSIX 基线工具，目标机不需要额外装 zstd
      if command -v gzip >/dev/null 2>&1; then
        gzip -dc "$BUNDLE_FILE" 2>"$_err" | tar -xf - -C "$_tmp" 2>>"$_err" || _why="gzip 管道解压失败"
      elif tar --help 2>/dev/null | grep -q -- 'gzip'; then
        tar -xzf "$BUNDLE_FILE" -C "$_tmp" 2>"$_err" || _why="tar -xzf 解压失败"
      else
        rm -rf "$_tmp"; rm -f "$_err"
        bundle_fail "$EXIT_BUNDLE_TOOL" \
          "缺少解压工具：本机没有 gzip，tar 也不支持 -z（极少见）" \
          "装 gzip（apt-get install -y gzip）后重跑；产物未损坏"
        return "$EXIT_BUNDLE_TOOL"
      fi
      ;;
    *)
      # ① 有 zstd：走管道，不依赖 tar 是否支持 --zstd（GNU tar < 1.31 / BusyBox 也能解）
      if bundle_has_zstd; then
        zstd -dc "$BUNDLE_FILE" 2>"$_err" | tar -xf - -C "$_tmp" 2>>"$_err" || _why="zstd 管道解压失败"
      # ② 没有 zstd 但 tar 支持 --zstd（部分 bsdtar 自带 libzstd）
      elif bundle_tar_supports_zstd; then
        tar --zstd -xf "$BUNDLE_FILE" -C "$_tmp" 2>"$_err" || _why="tar --zstd 解压失败"
      # ③ 两者都没有：先装工具，别冤枉产物
      else
        rm -rf "$_tmp"; rm -f "$_err"
        bundle_fail "$EXIT_BUNDLE_TOOL" \
          "缺少解压工具：本机没有 zstd，tar 也不支持 --zstd（通常 GNU tar < 1.31 / BusyBox）" \
          "装 zstd（apt-get install -y zstd；dnf/yum install -y zstd）或升级 tar 后重跑；也可改用同版本的 .tar.gz 产物（不需要 zstd）；产物未损坏"
        return "$EXIT_BUNDLE_TOOL"
      fi
      ;;
  esac

  if [ -n "$_why" ]; then
    _tail="$(tail -n 3 "$_err" 2>/dev/null | tr '\n' ' ')"
    rm -rf "$_tmp"; rm -f "$_err"
    case "$_tail" in
      # zstd/tar 自己都说了「找不到可执行文件」⇒ 仍是环境问题（例如 tar --zstd 需要外部 zstd）
      *"Cannot exec"*|*"not found"*|*"No such file"*)
        bundle_fail "$EXIT_BUNDLE_TOOL" \
          "解压工具不可用：$_why（${_tail% }）" \
          "装/修好 zstd 或用 GNU tar >= 1.31 重跑；产物已通过摘要校验，不是包坏了"
        return "$EXIT_BUNDLE_TOOL"
        ;;
      *)
        bundle_fail "$EXIT_BUNDLE_ARCHIVE" \
          "内置运行时归档损坏：bundle 解不开（$_why${_tail:+：$_tail}）" \
          "重新构建产物（scripts/bundle/build.sh）或换一份 bundle"
        return "$EXIT_BUNDLE_ARCHIVE"
        ;;
    esac
  fi
  rm -f "$_err"
  _root="$_tmp"
  if [ ! -f "$_root/manifest.json" ]; then
    if [ -f "$_root/bundle/manifest.json" ]; then _root="$_tmp/bundle"; fi
  fi
  if [ ! -f "$_root/manifest.json" ] || [ ! -f "$_root/facts.json" ]; then
    rm -rf "$_tmp"
    bundle_fail "$EXIT_BUNDLE_ARCHIVE" \
      "内置运行时归档损坏：解出来没有 manifest.json / facts.json（这不是一份内置运行时 bundle）" \
      "用 scripts/bundle/build.sh 产出的产物；当前来源：$BUNDLE_SRC"
    return $?
  fi
  BUNDLE_ROOT="$_root"
  BUNDLE_UNPACK_TMP="$_tmp"
  BUNDLE_BUILT_AT="$(json_obj_str "$BUNDLE_ROOT/manifest.json" manifest built_at)"
  [ -n "$BUNDLE_BUILT_AT" ] || BUNDLE_BUILT_AT="$(awk -F'"' '/"built_at"/ { print $4; exit }' "$BUNDLE_ROOT/manifest.json" 2>/dev/null)"
  return 0
}

# 把两个包解成 store，落到 `$SHEPHERD_HOME/tools/`（幂等：已存在且自证通过 ⇒ 不重建）
bundle_install_toolchain() {
  local _mf="$BUNDLE_ROOT/manifest.json" _ff="$BUNDLE_ROOT/facts.json"
  local _py_art="" _uv_art="" _py_sha="" _uv_sha="" _py_entry="" _uv_entry=""
  local _py_ver="" _uv_ver="" _facts_sha="" _dist="" _tools="" _cache_src=""

  _py_art="$(json_obj_str "$_mf" python artifact)"
  _uv_art="$(json_obj_str "$_mf" uv artifact)"
  _py_entry="$(json_obj_str "$_mf" python entry)"
  _uv_entry="$(json_obj_str "$_mf" uv entry)"
  _py_ver="$(json_obj_str "$_mf" python version)"
  _uv_ver="$(json_obj_str "$_mf" uv version)"

  # 版本自证第一道：manifest 与 pin 必须一致（不一致 = 产物与本安装器不是一对）
  if [ "$_py_ver" != "$PY_PIN_VERSION" ] || [ "$_uv_ver" != "$UV_PIN_VERSION" ]; then
    bundle_fail "$EXIT_BUNDLE_VERSION" \
      "内置运行时版本不符：bundle 里是 Python ${_py_ver:-?} / uv ${_uv_ver:-?}，本安装器 pin 是 Python $PY_PIN_VERSION / uv $UV_PIN_VERSION（exit $EXIT_BUNDLE_VERSION）" \
      "用与该安装器同版本的产物（scripts/bundle/build.sh 从 install.sh 读 pin，不会漂）"
    return $?
  fi
  # 目录名只允许**平坦**的 store 名（防 `../` 这类路径穿越写坏别处）
  case "$_py_entry$_uv_entry" in
    */*|*..*|"")
      bundle_fail "$EXIT_BUNDLE_ARCHIVE" \
        "内置运行时的 facts 里 entry 不合法（必须是平坦目录名，实得 python='$_py_entry' uv='$_uv_entry'）" \
        "重新构建产物（build.sh 生成 facts.json）"
      return $? ;;
  esac
  # 双层摘要：bundle 里 dist/*.tar.gz 的实得摘要 == facts.json 里声明的摘要
  _dist="$BUNDLE_ROOT/dist"
  _facts_sha="$(json_obj_str "$_ff" python "$_py_art")"
  if [ -z "$_facts_sha" ] || [ "$(uv_sha256 "$_dist/$_py_art")" != "$_facts_sha" ]; then
    bundle_fail "$EXIT_BUNDLE_DIGEST" \
      "内置运行时 bundle 摘要不符：$PY_ENTRY 的产物摘要与 facts.json 声明不一致（期望 ${_facts_sha:-?}，实得 $(uv_sha256 "$_dist/$_py_art")）" \
      "重新构建产物；bundle 内容被改动过就不再可信"
    return $?
  fi
  _facts_sha="$(json_obj_str "$_ff" uv "$_uv_art")"
  if [ -z "$_facts_sha" ] || [ "$(uv_sha256 "$_dist/$_uv_art")" != "$_facts_sha" ]; then
    bundle_fail "$EXIT_BUNDLE_DIGEST" \
      "内置运行时 bundle 摘要不符：uv 产物摘要与 facts.json 声明不一致（期望 ${_facts_sha:-?}，实得 $(uv_sha256 "$_dist/$_uv_art")）" \
      "重新构建产物；bundle 内容被改动过就不再可信"
    return $?
  fi

  _tools="$SHEPHERD_HOME/tools"
  mkdir -p "$_tools"
  BUNDLE_PY="$_tools/$_py_entry/bin/python3"
  BUNDLE_UV="$_tools/$_uv_entry/uv"
  BUNDLE_CACHE="$_tools/uv-cache"

  # 幂等：解释器已就位（且跑得起来）⇒ 不重建
  if [ -x "$BUNDLE_PY" ] && "$BUNDLE_PY" -V >/dev/null 2>&1; then
    sayf '   ℹ️  复现内置解释器：%s（%s）\n' \
         '   ℹ️  Reusing bundled interpreter: %s (%s)\n' \
         "$BUNDLE_PY" "$("$BUNDLE_PY" -V 2>&1 | head -n 1)"
  else
    mkdir -p "$_tools/$_py_entry"
    if ! tar -xzf "$_dist/$_py_art" -C "$_tools/$_py_entry" --strip-components=1 2>>"${LOG:-/dev/null}"; then
      bundle_fail "$EXIT_BUNDLE_ARCHIVE" \
        "内置运行时归档损坏：Python 产物解不开（$_py_art）" \
        "重新构建产物（build.sh）"
      return $?
    fi
  fi
  if [ -x "$BUNDLE_UV" ] && "$BUNDLE_UV" --version >/dev/null 2>&1; then
    sayf '   ℹ️  复现内置 uv：%s（%s）\n' \
         '   ℹ️  Reusing bundled uv: %s (%s)\n' \
         "$BUNDLE_UV" "$("$BUNDLE_UV" --version 2>&1 | head -n 1)"
  else
    mkdir -p "$_tools/$_uv_entry"
    if ! tar -xzf "$_dist/$_uv_art" -C "$_tools/$_uv_entry" --strip-components=1 2>>"${LOG:-/dev/null}"; then
      bundle_fail "$EXIT_BUNDLE_ARCHIVE" \
        "内置运行时归档损坏：uv 产物解不开（$_uv_art）" \
        "重新构建产物（build.sh）"
      return $?
    fi
    chmod +x "$BUNDLE_UV" 2>/dev/null || true
  fi
  # 离线依赖：bundle 的 uv-cache 原样落地（已有则保留 —— 幂等；缺条目由 --offline 显式失败）
  _cache_src="$BUNDLE_ROOT/uv-cache"
  if [ -d "$_cache_src" ]; then
    if [ -d "$BUNDLE_CACHE" ]; then
      sayf '   ℹ️  复用既有 uv cache：%s\n' '   ℹ️  Reusing existing uv cache: %s\n' "$BUNDLE_CACHE"
    else
      cp -a "$_cache_src" "$BUNDLE_CACHE"
      sayf '   ✅ uv cache 落地：%s\n' '   ✅ uv cache extracted: %s\n' "$BUNDLE_CACHE"
    fi
  else
    sayf '   ⚠️  bundle 里没有 uv-cache ⇒ 离线解析会失败（这一类会明确报「离线解析失败」）\n' \
         '   ⚠️  bundle has no uv-cache ⇒ offline resolution will fail (reported explicitly as "offline resolve failed")\n'
  fi
  # 锁定清单（离线安装的输入）：随 bundle 走，落到 tools 下
  if [ -f "$BUNDLE_ROOT/requirements.lock.txt" ]; then
    cp -f "$BUNDLE_ROOT/requirements.lock.txt" "$_tools/requirements.lock.txt"
    BUNDLE_REQ_LOCK="$_tools/requirements.lock.txt"
  fi

  # 第二道版本自证：**真跑**两个二进制（manifest 里写着什么不算数）
  local _pv="" _uvv=""
  _pv="$("$BUNDLE_PY" -V 2>&1 | head -n 1)"
  _uvv="$("$BUNDLE_UV" --version 2>&1 | head -n 1)"
  case "$_pv" in
    "Python $PY_PIN_VERSION"|"Python $PY_PIN_VERSION "*) : ;;
    *)
      bundle_fail "$EXIT_BUNDLE_VERSION" \
        "内置运行时版本不符：内置解释器自证为「$_pv」，pin 要求 Python $PY_PIN_VERSION（exit $EXIT_BUNDLE_VERSION）" \
        "产物与本安装器不是一对（换产物或改 pin）"
      return $? ;;
  esac
  case "$_uvv" in
    "uv $UV_PIN_VERSION"|"uv $UV_PIN_VERSION "*) : ;;
    *)
      bundle_fail "$EXIT_BUNDLE_VERSION" \
        "内置运行时版本不符：内置 uv 自证为「$_uvv」，pin 要求 uv $UV_PIN_VERSION（exit $EXIT_BUNDLE_VERSION）" \
        "产物与本安装器不是一对（换产物或改 pin）"
      return $? ;;
  esac
  sayf '   ✅ 双自证通过：%s · %s\n' '   ✅ Dual self-check passed: %s · %s\n' "$_pv" "$_uvv"
  BUNDLE_USED=1
  return 0
}

# 一站式：解析 → 取件 → 摘要闸门 → 解包 → 解成 store。
# 返回 1 = **没有**可用 bundle（调用方走联网回落）；20/21/22 = 分因失败（不回落，直接报）。
bundle_prepare() {
  if ! bundle_platform_ok; then
    printf '   ℹ️  内置运行时只发布 %s；本机是 %s %s ⇒ 用不了（不静默换成别的架构产物）\n' \
      "$BUNDLE_TARGET" "$(uname -s)" "$(uname -m)"
    return 1
  fi
  bundle_resolve || return 1
  # 先问工具再问网络：没有解压能力的机器不该先下 68MB 再报「包坏了」
  local _probe="${BUNDLE_FILE:-$(bundle_name)}"
  if ! bundle_can_extract "$_probe"; then
    bundle_fail "$EXIT_BUNDLE_TOOL" \
      "缺少解压工具：本机解不开 $(basename -- "$_probe")（gzip 需要 gzip 命令；zstd 需要 zstd 或 tar --zstd）" \
      "优先改用同版本的 .tar.gz 产物（不需要 zstd）；或装 zstd（apt-get install -y zstd；dnf/yum install -y zstd）/ 升级 tar 后重跑；产物本身无需重做"
    return "$EXIT_BUNDLE_TOOL"
  fi
  sayf '   ℹ️  内置运行时来源：%s（%s）\n' '   ℹ️  Bundled runtime source: %s (%s)\n' "$BUNDLE_SRC" "$BUNDLE_FROM"
  bundle_fetch || return 1
  bundle_verify_digest || return $?
  bundle_unpack || return $?
  bundle_install_toolchain || return $?
  return 0
}

# 清理解包临时目录（成功或失败都不留垃圾）
bundle_cleanup() {
  [ -n "${BUNDLE_UNPACK_TMP:-}" ] && rm -rf "$BUNDLE_UNPACK_TMP"
  [ -n "${BUNDLE_TMPDIR:-}" ] && rm -rf "$BUNDLE_TMPDIR"
  return 0
}

# install.json —— 安装标记（牧笛据此发现并复用解释器：见设计 §8/§9）。
# 字段是跨仓契约：解释器绝对路径 / Python 版本 / uv 版本 / bundle 摘要，缺一不可。
write_install_json() {
  local _f="$SHEPHERD_HOME/install.json" _tmp="" _pv="" _uvv=""
  _tmp="$_f.tmp.$$"
  _pv="$("$BUNDLE_PY" -V 2>&1 | head -n 1)"; _pv="${_pv#Python }"
  _uvv="$("$BUNDLE_UV" --version 2>&1 | head -n 1)"; _uvv="${_uvv#uv }"; _uvv="${_uvv%% *}"
  mkdir -p "$SHEPHERD_HOME"
  {
    printf '{\n'
    printf '  "schema": 1,\n'
    printf '  "installed_at": "%s",\n' "$(date -Is)"
    printf '  "shepherd_version": "%s",\n' "$(shepherd_version)"
    printf '  "runtime": "bundled",\n'
    printf '  "target": "%s",\n' "$BUNDLE_TARGET"
    printf '  "python": {\n'
    printf '    "version": "%s",\n' "$_pv"
    printf '    "path": "%s",\n' "$BUNDLE_PY"
    printf '    "entry": "%s"\n' "$(basename -- "$(dirname -- "$(dirname -- "$BUNDLE_PY")")")"
    printf '  },\n'
    printf '  "uv": {\n'
    printf '    "version": "%s",\n' "$_uvv"
    printf '    "path": "%s"\n' "$BUNDLE_UV"
    printf '  },\n'
    printf '  "venv": {\n'
    printf '    "path": "%s",\n' "$VENV"
    printf '    "python": "%s"\n' "$VENV_PY"
    printf '  },\n'
    printf '  "uv_cache": "%s",\n' "$BUNDLE_CACHE"
    printf '  "requirements": "%s",\n' "$BUNDLE_REQ_LOCK"
    printf '  "bundle": {\n'
    printf '    "sha256": "%s",\n' "$BUNDLE_DIGEST"
    printf '    "expected": "%s",\n' "$BUNDLE_EXPECT"
    printf '    "source": "%s",\n' "$BUNDLE_FROM"
    printf '    "built_at": "%s"\n' "$BUNDLE_BUILT_AT"
    printf '  }\n'
    printf '}\n'
  } >"$_tmp" && mv -f "$_tmp" "$_f"
  printf '   ✅ 写安装标记：%s（解释器 %s · Python %s · uv %s · bundle %s…）\n' \
    "$_f" "$BUNDLE_PY" "$_pv" "$_uvv" "${BUNDLE_DIGEST:0:12}"
}

# ══ 子命令 extensions · 实例扩展（壳 / 垂类）═══════════════════════════════
# 为什么是安装器的子命令而不是第二个脚本：扩展是**内核的资产**，装在哪、认不认，
# 由同一套实例布局决定（`$SHEPHERD_HOME/extensions/<name>` + `extensions.json`）。
# 两条路分开写 ⇒ 迟早出现「安装器装到 A、脚本装到 B」—— 那就又是手工拷贝漂移。
#
# 分工（与 flute 同款哲学）：**bash 只转参数**。契约校验（shell.json / vertical.yaml
# 的 api_version）、复制（不带 .git）、摘要（sha256）、幂等判定、`extensions.json` 的
# 读写全部在 `src/shepherd/deploy/extensions.py` —— 那里是唯一真源，bash 不抄第二份。

extensions_usage() {
  cat <<'USAGE'
用法:
  bash scripts/install.sh extensions install <name> --from <dir|git-url> [选项]
  bash scripts/install.sh extensions list
  bash scripts/install.sh extensions remove <name>

  install 选项:
    --from <dir|git-url>  来源（壳要 shell.json；垂类要 vertical.yaml）
    --ref <commit>        来源提交（本地目录必须正好在该提交）
    --kind shell|vertical 只用于「两种声明并存」的消歧（默认按声明文件判断）
    --force               目标已存在且版本不同时覆盖（默认拒绝）
    --with-git            连 .git 一起复制（默认不带）
    --shepherd-home DIR   实例数据目录（默认 $SHEPHERD_HOME / $HOME/.shepherd）
    --dry-run             只说明会做什么，不落盘

  落点: $SHEPHERD_HOME/extensions/<name> · 账本: $SHEPHERD_HOME/extensions.json
  退出码: 0 成功（含「同来源同提交 ⇒ 跳过」）· 2 用法/来源/契约错误 · 3 版本冲突
USAGE
}

extensions_parse_args() {
  # 解析 `extensions <action> [name] [选项]`（整段参数由早段原样收进 `EXT_ARGS`）。
  # 为什么放在文件后段：早段每多一行都会推迟首屏提问（`curl … | bash` 边下边跑，
  # 字节预算由 tests/test_install_wizard.py 钉住）。这里已是执行期，不再有那个代价。
  EXT_ACTION=""; EXT_NAME=""; EXT_FROM=""; EXT_REF=""; EXT_KIND=""
  EXT_FORCE=0; EXT_WITH_GIT=0; EXT_HELP=0; EXT_SHEPHERD_HOME=""

  case "${1:-}" in
    install|list|remove) EXT_ACTION="$1"; shift ;;
    ""|-h|--help)        EXT_HELP=1; return 0 ;;
    *)
      printf '⛔ extensions 的子命令只有 install / list / remove（给的是 %s）\n' "$1" >&2
      printf '   用法错误（exit 2）。\n' >&2
      exit 2
      ;;
  esac
  if [ "$EXT_ACTION" = "install" ] || [ "$EXT_ACTION" = "remove" ]; then
    EXT_NAME="${1:-}"
    [ $# -gt 0 ] && shift
  fi
  while [ $# -gt 0 ]; do
    case "$1" in
      --from)          EXT_FROM="${2:-}"; shift 2 ;;
      --ref)           EXT_REF="${2:-}"; shift 2 ;;
      --kind)          EXT_KIND="${2:-}"; shift 2 ;;
      --shepherd-home) EXT_SHEPHERD_HOME="${2:-}"; shift 2 ;;
      --force)         EXT_FORCE=1; shift ;;
      --with-git)      EXT_WITH_GIT=1; shift ;;
      --dry-run)       DRY_RUN=1; shift ;;
      -h|--help)       EXT_HELP=1; shift ;;
      *)
        printf '⛔ extensions 不认识这个参数: %s\n' "$1" >&2
        printf '   用法: install.sh extensions install <name> --from <dir|git-url> [--ref C] [--force] [--with-git]\n' >&2
        printf '         install.sh extensions list | remove <name>\n' >&2
        printf '   用法错误（exit 2）。\n' >&2
        exit 2
        ;;
    esac
  done
  [ "$EXT_HELP" -eq 1 ] && return 0
  # 缺必填项 ⇒ 用法错误（在**调用 python 之前**收口：不留给下游猜）
  case "$EXT_ACTION" in
    install)
      [ -n "$EXT_NAME" ] || {
        printf '⛔ extensions install 缺扩展名（例: extensions install web --from <目录>）。用法错误（exit 2）。\n' >&2
        exit 2
      }
      [ -n "$EXT_FROM" ] || {
        printf '⛔ extensions install 缺 --from（来源目录或 git 地址）。用法错误（exit 2）。\n' >&2
        exit 2
      }
      ;;
    remove)
      [ -n "$EXT_NAME" ] || {
        printf '⛔ extensions remove 缺扩展名。用法错误（exit 2）。\n' >&2
        exit 2
      }
      ;;
  esac
}

# 找能 `import shepherd` 的解释器（扩展的契约版本从**内核代码**读，不能猜）：
#   ① --dir 落点的 venv  ② 本脚本所在检出（安装器通常就在这里跑） ③ PATH 里的 python3
extensions_python() {
  local cand=""
  for cand in "${INSTALL_DIR%/}/.venv/bin/python" "$SCRIPT_REPO/.venv/bin/python"; do
    [ -n "$cand" ] || continue
    [ -x "$cand" ] || continue
    "$cand" -c 'import shepherd' >/dev/null 2>&1 && { printf '%s' "$cand"; return 0; }
  done
  cand="$(command -v python3 2>/dev/null || true)"
  if [ -n "$cand" ] && "$cand" -c 'import shepherd' >/dev/null 2>&1; then
    printf '%s' "$cand"
    return 0
  fi
  return 1
}

extensions_main() {
  extensions_parse_args "${EXT_ARGS[@]}"
  if [ "$EXT_HELP" -eq 1 ]; then
    extensions_usage
    return 0
  fi
  INSTALL_DIR="${INSTALL_DIR:-$SCRIPT_REPO}"
  if [ -n "$EXT_SHEPHERD_HOME" ]; then
    SHEPHERD_HOME="$EXT_SHEPHERD_HOME"
  fi
  local py="" args=()
  py="$(extensions_python)" || {
    printf '⛔ 找不到能 import shepherd 的解释器 —— 扩展的契约版本必须从内核代码读（不猜）。\n' >&2
    printf '   试过: %s/.venv/bin/python、%s/.venv/bin/python、PATH 里的 python3\n' \
      "${INSTALL_DIR%/}" "${SCRIPT_REPO%/}" >&2
    printf '   先跑一次安装器（建 venv），或用 --dir 指向已装好的实例。用法/环境错误（exit 2）。\n' >&2
    return 2
  }

  args=("$EXT_ACTION")
  case "$EXT_ACTION" in
    install)
      args+=("$EXT_NAME" --from "$EXT_FROM")
      [ -n "$EXT_REF" ] && args+=(--ref "$EXT_REF")
      [ -n "$EXT_KIND" ] && args+=(--kind "$EXT_KIND")
      [ "$EXT_FORCE" -eq 1 ] && args+=(--force)
      [ "$EXT_WITH_GIT" -eq 1 ] && args+=(--with-git)
      ;;
    remove) args+=("$EXT_NAME") ;;
    list) ;;
  esac
  [ "$DRY_RUN" -eq 1 ] && args+=(--dry-run)
  args+=(--shepherd-home "$SHEPHERD_HOME")

  printf '🐑 Shepherd 扩展 · %s · 实例 %s\n' "$EXT_ACTION" "$SHEPHERD_HOME" >&2
  "$py" -m shepherd.deploy.extensions "${args[@]}"
}

# ══ 可选组件 · 多选菜单（牧笛 / Web 壳）════════════════════════════════════
# 位置：收尾（第 9 阶段之后），与旧的牧笛一问**同位置**。为什么不前移到 service
# 之前：网关 unit 里的 `WEB_UI_DIR` **没有消费者**（gateway/run_feishu.py 不起 HTTP
# 服务、也不 import WebAdapter）；真正读它的是**独立的** `shepherd-web.service`
# （plugins/platforms/web/server.py）。前移没有收益，只会白改一个不生效的文件。
# 设计依据：docs/design/configuration.md §7.3。
#
# 五条纪律（与旧牧笛一问同源，「不成两套逻辑」）：
#   · 输入通道只有一条 —— fd 3（`curl … | bash` 时 stdin 就是脚本本身）；
#     不做方向键 / raw tty 的复选框：那会同时破坏可测试性与非交互降级。
#   · 非交互（无 fd 3 且无 /dev/tty）⇒ 不提问、不阻塞、不失败，只给两条可复制命令。
#   · 失败隔离：任何组件装不成都**不改**安装器退出码（组件不是安装成败项）。
#   · 成功判定 = **rc == 0 且回读通过**：牧笛委派恒 0（取它自己那条失败行），
#     扩展看 `extensions install` 的 rc **加**回读（目录 + 契约文件非空）——
#     只看目录就会「⛔ 冲突」与「✅ 回读通过」并存（假绿）。
#   · 不自动改用户的 `shepherd-web.service`：缺变量只给一行修法。
#
# 重装时的**第二个决定**（更新策略）：已装的 web / game 要不要跟随 main 升级 ——
#   `--ext-version latest|keep` / `SHEPHERD_EXT_VERSION` 直答；否则有输入通道就问一次；
#   keep = 一个字节不碰；latest = 显式授权覆盖（`--force`），上游无新提交只报「已是最新」。

#: 显式选择（`--optional` / `SHEPHERD_OPTIONAL`）与「给过」这件事分开记：
#: 后者决定要不要问人（给了开关就不该再问）。变量在文件早段就被赋值，
#: 这里只补环境变量来源与默认值（`set -u` 下必须先有定义）。
OPTIONAL_SELECTION="${OPTIONAL_SELECTION:-${SHEPHERD_OPTIONAL:-}}"
[ -n "$OPTIONAL_SELECTION" ] && OPTIONAL_GIVEN=1
: "${OPTIONAL_GIVEN:=0}"
: "${OPTIONAL_ONLY:=0}"
#: 已装扩展的更新策略（重装时才用得上）：`latest` = 更新到最新（跟随 main）/ `keep` = 保持不更新。
#: 空 = **未决定** —— 由输入通道决定（有可读输入 ⇒ 问一次；非交互 ⇒ latest 兜底）。
#: 显式来源：`--ext-version latest|keep` > `SHEPHERD_EXT_VERSION`（同一问的直答，给了就不问人）。
EXT_VERSION_MODE="${EXT_VERSION_MODE:-${SHEPHERD_EXT_VERSION:-}}"
#: 牧笛这一次委派的结果（`flute_delegate` 恒 0 ⇒ 只能看它自己的失败行；不猜）
OPT_FLUTE_RESULT="yes"

# 显示名（菜单 / 计划 / 汇总同一份口径）
optional_name() {  # <id>
  case "$1" in
    flute) if lang_is_en; then printf 'Flute'; else printf '牧笛'; fi ;;
    web)   if lang_is_en; then printf 'Web shell'; else printf 'Web 壳'; fi ;;
    game)  if lang_is_en; then printf 'Game vertical'; else printf 'Game 垂类'; fi ;;
    *)     printf '%s' "$1" ;;
  esac
}

# 一句话描述（菜单专用）
optional_describe() {  # <id>
  case "$1" in
    flute) if lang_is_en; then printf 'A2A message bus · the channel between agents'; else printf 'A2A 消息总线 · 智能体之间的消息通道'; fi ;;
    web)   if lang_is_en; then printf 'Web UI: sessions / conversations / panel slots'; else printf 'Web 界面：会话 / 对话 / 面板槽'; fi ;;
    game)  if lang_is_en; then printf 'Playable web games in the right panel (requires the Web shell)'; else printf '右栏可玩网页游戏（依赖 Web 壳）'; fi ;;
  esac
}

# 已装判据 = **目录存在**（扩展是内核的资产，内核只看得到目录；账本只是记录）。
# 牧笛的状态在它自己的账本里 ⇒ 不猜（返回 1，菜单里显示成「见其自身安装账本」）。
optional_installed() {  # <id>
  case "$1" in
    web|game) [ -d "$SHEPHERD_HOME/extensions/$1" ] ;;
    *) return 1 ;;
  esac
}

# 回读信息：`<yes|no>\t<版本>\t<commit>\t<来源>`（一次调用读契约 + 账本；读不到就留空，不编造）
# 第 4 列「来源」是**覆盖与否的分界线**：source 变了 ⇒ 覆盖要人工确认（见 optional_source_same）。
optional_probe() {  # <id>
  local py=""
  case "$1" in web|game) ;; *) return 0 ;; esac
  py="$(extensions_python 2>/dev/null)" || return 0
  "$py" - "$SHEPHERD_HOME" "$1" <<'PY' 2>/dev/null
import json, os, sys

home, name = sys.argv[1], sys.argv[2]
folder = "shell.json" if name == "web" else "vertical.yaml"
target = os.path.join(home, "extensions", name)
contract = os.path.join(target, folder)
version = ""
if os.path.isfile(contract):
    try:
        with open(contract, encoding="utf-8") as fh:
            raw = fh.read()
        if folder.endswith(".json"):
            version = str((json.loads(raw) or {}).get("version") or "")
        else:
            for line in raw.splitlines():
                key, _, value = line.partition(":")
                if key.strip() == "version" and value.strip():
                    version = value.strip().strip("\"'")
                    break
    except Exception:
        version = ""
commit = ""
source = ""
try:
    with open(os.path.join(home, "extensions.json"), encoding="utf-8") as fh:
        for item in (json.load(fh) or {}).get("extensions") or []:
            if item.get("name") == name:
                commit = str(item.get("commit") or "")
                source = str(item.get("source") or "")
                break
except Exception:
    commit = ""
    source = ""
print("%s\t%s\t%s\t%s" % ("yes" if os.path.isdir(target) else "no", version, commit, source))
PY
}

# 账本某一列（1 = 已装 / 2 = 版本 / 3 = commit / 4 = 来源）—— 少一处手写 awk
optional_ledger_field() {  # <id> <列号>
  optional_probe "$1" | awk -F'\t' -v n="${2:-1}" 'NR == 1 { print $n }'
}

# 当前状态的一格（菜单用）
optional_state_label() {  # <id>
  local info="" ver=""
  case "$1" in
    flute) if lang_is_en; then printf 'see its own install ledger'; else printf '见其自身安装账本'; fi; return 0 ;;
  esac
  if ! optional_installed "$1"; then if lang_is_en; then printf 'not installed'; else printf '未装'; fi; return 0; fi
  info="$(optional_probe "$1")"
  ver="$(printf '%s' "$info" | awk -F'\t' 'NR == 1 { print $2 }')"
  if lang_is_en; then printf 'installed%s' "${ver:+ $ver}"; else printf '已装%s' "${ver:+ $ver}"; fi
}

# 菜单（一次多选，而不是三次追问）
optional_menu() {
  if lang_is_en; then
    printf '▶ Optional components · Flute · Web shell (multi-select; Enter = none)\n'
    printf '   1) Flute         %s\n' "$(optional_describe flute)"
    printf '   2) Web shell     %s\n' "$(optional_describe web)"
    printf '   Current state: Web shell %s · Flute %s\n' \
      "$(optional_state_label web)" "$(optional_state_label flute)"
  else
    printf '▶ 可选组件 · 牧笛 · Web 壳（可多选，回车 = 都不装）\n'
    printf '   1) 牧笛 Flute    %s\n' "$(optional_describe flute)"
    printf '   2) Web 壳        %s\n' "$(optional_describe web)"
    printf '   当前状态：Web 壳 %s · 牧笛 见其自身安装账本\n' \
      "$(optional_state_label web)"
  fi
}

# 纯字符串 → id 列表（按声明顺序）；非法 ⇒ 2（**不猜、不静默取前缀**）。
# 规则：空 = 都不装；a/all/全部 = 装全部可选组件（flute + web）；
#       0/n/no/否/none = 都不装；y/yes/是 = 只装牧笛（兼容旧答案）；
#       1,2 / "1 2" / 1、2 = 集合；名字（flute/web）也认。
#       Game 是独立垂类，不再作为安装器的可选组件（--optional game ⇒ 非法）。
optional_parse_selection() {
  local raw="" tok="" ids="" out="" x=""
  raw="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')"
  raw="$(printf '%s' "$raw" | sed 's/[,，、]/ /g' | tr -s '[:space:]' ' ')"
  raw="${raw# }"; raw="${raw% }"
  case "$raw" in
    "")             return 0 ;;
    a|all|全部)     printf 'flute web'; return 0 ;;
    0|n|no|否|none) return 0 ;;
    y|yes|是)       printf 'flute'; return 0 ;;
  esac
  for tok in $raw; do
    case "$tok" in
      1|flute) ids="$ids flute" ;;
      2|web)   ids="$ids web" ;;
      *) return 2 ;;
    esac
  done
  for x in flute web; do
    case " $ids " in *" $x "*) out="$out$x " ;; esac
  done
  printf '%s' "${out% }"
}

# 依赖补全：当前可选组件里没有相互依赖（Web 壳不依赖牧笛，牧笛也不依赖壳）。
# 保留这个收口点，只做去重 + 固定声明顺序（flute → web）；将来有依赖再在这里加。
optional_resolve_deps() {
  local ids=" ${1:-} " out="" x=""
  for x in flute web; do
    case "$ids" in *" $x "*) out="$out$x " ;; esac
  done
  printf '%s' "${out% }"
}

# 计划文案：`牧笛 → Web 壳`（dry-run 与真装同一份口径）
optional_plan_text() {  # <id list>
  local id="" out=""
  for id in ${1:-}; do
    if [ -n "$out" ]; then out="$out → "; fi
    out="$out$(optional_name "$id")"
  done
  printf '%s' "$out"
}

# 来源 / 版本（默认公开只读 HTTPS；内网可覆盖）
optional_source() {  # <id>
  case "$1" in
    web)  printf '%s' "${SHEPHERD_EXT_SRC_WEB:-https://github.com/shepherd-io/shepherd-web.git}" ;;
    game) printf '%s' "${SHEPHERD_EXT_SRC_GAME:-https://github.com/shepherd-io/shepherd-game.git}" ;;
  esac
}

optional_ref() {  # <id>（空 = 跟随默认分支）
  case "$1" in
    web)  printf '%s' "${SHEPHERD_EXT_REF_WEB:-}" ;;
    game) printf '%s' "${SHEPHERD_EXT_REF_GAME:-}" ;;
  esac
}

# 一句可复制的重试命令（失败行 / 已跳过行 / 非交互指引**同源**）
optional_retry_command() {  # <id> [rc]
  local id="$1" rc="${2:-0}" src="" ref="" cmd=""
  case "$id" in
    flute) flute_retry_command ;;
    web|game)
      src="$(optional_source "$id")"
      ref="$(optional_ref "$id")"
      cmd="bash $SCRIPT_REPO/scripts/install.sh extensions install $id --from $src"
      if [ -n "$ref" ]; then cmd="$cmd --ref $ref"; fi
      # rc=3 = 版本冲突：重试必须显式 --force（默认拒绝覆盖是刻意的）
      if [ "$rc" = "3" ]; then cmd="$cmd --force"; fi
      printf '%s' "$cmd"
      ;;
  esac
}

# 版本一格的文案：`0.1.0 (a1b2c3d)`；缺哪一半就只写另一半（不编造缺失的那半）
optional_version_line() {  # <version> <commit>
  local ver="${1:-}" commit="${2:-}"
  if [ -n "$ver" ] && [ -n "$commit" ]; then
    printf '%s (%s)' "$ver" "${commit:0:7}"
  elif [ -n "$ver" ]; then
    printf '%s' "$ver"
  elif [ -n "$commit" ]; then
    printf '（版本未记录）(%s)' "${commit:0:7}"
  else
    printf '（未记录）'
  fi
}

# 版本一格的紧凑文案：`0.1.0 · a1b2c3d`（「已是最新」这类句子用；缺哪一半就只写另一半）
optional_version_short() {  # <version> <commit>
  local ver="${1:-}" commit="${2:-}"
  if [ -n "$ver" ] && [ -n "$commit" ]; then
    printf '%s · %s' "$ver" "${commit:0:7}"
  elif [ -n "$ver" ]; then
    printf '%s' "$ver"
  elif [ -n "$commit" ]; then
    printf '（版本未记录） · %s' "${commit:0:7}"
  else
    printf '（未记录）'
  fi
}

# 「稍后要更新」的一句可复制命令（非法输入收口 / 各阶段提示 同源）。
# 用 `--update latest`（总开关）而不是 `--ext-version`：它一次管住框架 + 扩展。
update_later_hint() {
  printf 'bash %s/scripts/install.sh --update latest' "$SCRIPT_REPO"
}

# 来源是否与账本记录一致 ⇒ **覆盖与否的分界线**：
# 同源 + 有新提交 = 「跟随 main 更新」（可自动 --force）；
# 换源（内部镜像 / 换目录 / 换 fork）= **真需要人判断**的场景 ⇒ 只报原因 + 命令，不替人按。
# 返回：0 = 一致 · 1 = 不一致 · 2 = 判不了（没有能读账本的解释器 —— 交给安装去报真因）
optional_source_same() {  # <id>
  local id="$1" src="" py=""
  src="$(optional_source "$id")"
  [ -n "$src" ] || return 2
  py="$(extensions_python 2>/dev/null)" || return 2
  [ -n "$py" ] || return 2
  "$py" - "$SHEPHERD_HOME" "$id" "$src" <<'PY' >/dev/null 2>&1
import json, os, sys

home, name, given = sys.argv[1], sys.argv[2], sys.argv[3]
recorded = ""
try:
    with open(os.path.join(home, "extensions.json"), encoding="utf-8") as fh:
        for item in (json.load(fh) or {}).get("extensions") or []:
            if item.get("name") == name:
                recorded = str(item.get("source") or "")
                break
except Exception:
    sys.exit(2)
if not recorded:
    sys.exit(1)          # 目录在但没记账（手工拷贝？）⇒ 一样要人看一眼
if recorded == given:
    sys.exit(0)


def _looks_remote(value: str) -> bool:
    if "://" in value:
        return True
    # scp 风格：git@host:path —— 只有 @ 后面带冒号才算（本地路径不会长这样）
    return "@" in value and ":" in value.split("@", 1)[1]


if not _looks_remote(recorded) and not _looks_remote(given):
    sys.exit(0 if os.path.realpath(recorded) == os.path.realpath(given) else 1)
sys.exit(1)
PY
}

# 上游当前提交（**只读探测，不克隆**）：目录来源取 HEAD / `<ref>`，URL 来源用 `git ls-remote`。
# 读不到 ⇒ 空 = 未知（调用方走保守路径：先不 force，冲突再说）。
optional_upstream_commit() {  # <id>
  local id="$1" src="" ref="" out=""
  command -v git >/dev/null 2>&1 || return 0
  src="$(optional_source "$id")"
  ref="$(optional_ref "$id")"
  [ -n "$src" ] || return 0
  if [ -d "$src" ]; then
    git -C "$src" rev-parse --git-dir >/dev/null 2>&1 || return 0
    if [ -n "$ref" ]; then
      out="$(git -C "$src" rev-parse --verify --quiet "${ref}^{commit}" 2>/dev/null)"
    else
      out="$(git -C "$src" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null)"
    fi
  else
    out="$(git ls-remote "$src" "${ref:-HEAD}" 2>/dev/null | awk 'NR == 1 { print $1 }')"
  fi
  printf '%s' "${out:0:40}"
}

# ── 更新策略：**只读**（决策已在开头做过一次：update_ask_once）────────────────
# 扩展阶段**不再单独提问** —— 这就是「一个决定贯穿全程」的落点：框架与扩展读同一个
# `UPDATE_MODE`。取值顺序（更具体的先到先得）：
#   ① `--ext-version` / `SHEPHERD_EXT_VERSION`（旧开关，保留为别名，行为不变）
#   ② `--update` / `SHEPHERD_UPDATE_MODE` / 开头那次问答的结果
#   ③ 都没有（理论上到不了：两个入口都会先决定）⇒ latest 兜底
# 结果写进全局（不靠 stdout 传值）：
#   OPT_UPDATE_MODE = latest|keep · OPT_UPDATE_INSTALLED = 有已装的 id 列表（可能为空）
optional_update_mode() {  # <id list>
  local ids="${1:-}" id=""
  OPT_UPDATE_MODE=""; OPT_UPDATE_INSTALLED=""
  for id in $ids; do
    case "$id" in web|game) ;; *) continue ;; esac
    optional_installed "$id" || continue
    OPT_UPDATE_INSTALLED="${OPT_UPDATE_INSTALLED}${id} "
  done
  case "${EXT_VERSION_MODE:-}" in
    latest|keep) OPT_UPDATE_MODE="$EXT_VERSION_MODE"; return 0 ;;
  esac
  case "${UPDATE_MODE:-}" in
    latest|keep) OPT_UPDATE_MODE="$UPDATE_MODE"; return 0 ;;
  esac
  OPT_UPDATE_MODE=latest
}

# 装一个组件。**失败隔离**：调用方只看 rc，不看这里怎么失败。
# `force=1` = 调用方已拿到「更新到最新」的显式授权 ⇒ 才允许覆盖已装目标
# （默认拒绝覆盖的语义**不动**，见 extensions.py 的 ExtensionConflictError）。
optional_run_one() {  # <id> [force 0|1]
  local id="$1" force="${2:-0}" src="" ref="" fout=""
  case "$id" in
    flute)
      # 直接调既有委派（URL 单一真源 / 恒 0 / 可重试命令**一字不动**）。
      # 输出原样转给用户；同时按它**自己那条失败行**记下这一趟的成败 ——
      # 委派恒 0，rc 判不了，但汇总里的 ✅ 不能替它撒谎。
      fout="$(flute_delegate 2>&1)"
      [ -n "$fout" ] && printf '%s\n' "$fout"
      case "$fout" in
        *"牧笛未装成"*) OPT_FLUTE_RESULT=no ;;
        *)             OPT_FLUTE_RESULT=yes ;;
      esac
      if [ "$OPT_FLUTE_RESULT" = yes ]; then
        notify_auto_provision
      fi
      return 0
      ;;
    web|game)
      src="$(optional_source "$id")"
      ref="$(optional_ref "$id")"
      if [ "$DRY_RUN" -eq 1 ]; then
        # dry-run 只印计划：**不调** extensions_main —— 它会给 URL 来源建临时目录，
        # 那已经算落盘（「不落盘」的承诺里不该混进一个 mkdtemp）。
        printf '        ℹ️  [dry-run] 将安装 %s（来源 %s%s）\n' \
          "$(optional_name "$id")" "$src" "${ref:+ · ref $ref}"
        return 0
      fi
      # extensions_main 自己解析 `EXT_ARGS`，并把 DRY_RUN **透传**下去（不再手拼 --dry-run）
      EXT_ARGS=(install "$id" --from "$src")
      if [ -n "$ref" ]; then EXT_ARGS+=(--ref "$ref"); fi
      if [ "$force" = 1 ]; then EXT_ARGS+=(--force); fi
      extensions_main
      return $?
      ;;
  esac
  return 2
}

# 装 / 更新一个扩展（web|game）—— 「已装 ⇒ 更新 / 保持」两条分支都在这里。
# 回显：OPT_EXT_STATE（installed|updated|latest|kept|failed|dry）/ OPT_EXT_VER / OPT_EXT_NOTE /
#       OPT_EXT_CHANGED（1 = 目录真的变了 ⇒ 网页服务要重启）。调用方据此写汇总。
#
# 三条纪律：
#   · keep  ⇒ **不 clone、不调 extensions install**，一个字节都不碰，只报「保持 X（未更新）」；
#   · latest ⇒ 「更新到最新」**就是**显式授权覆盖：上游有新提交 ⇒ 带 `--force`；
#              上游提交与已装相同 ⇒ 「已是最新」，不产生无谓覆盖；
#   · 换源（source 与账本不一致）⇒ 不自动覆盖，只报原因 + 带 `--force` 的命令（要人看一眼）。
optional_apply_ext() {  # <id> <latest|keep>
  local id="$1" mode="$2" installed_before=0 force=0 rc=0 info="" src="" ref=""
  local old_ver="" old_commit="" new_ver="" new_commit="" upstream="" recorded_src="" src_rc=0
  OPT_EXT_STATE=""; OPT_EXT_VER=""; OPT_EXT_NOTE=""; OPT_EXT_CHANGED=0
  optional_installed "$id" && installed_before=1
  old_ver="$(optional_ledger_field "$id" 2)"
  old_commit="$(optional_ledger_field "$id" 3)"

  # ── ① 保持不更新：直接收口（不 clone、不调 extensions install）──
  if [ "$installed_before" -eq 1 ] && [ "$mode" = keep ]; then
    printf '        ⏭ %s 保持 %s（未更新）\n' \
      "$(optional_name "$id")" "${old_ver:-（版本未记录）}"
    OPT_EXT_STATE=kept; OPT_EXT_VER="$old_ver"; OPT_EXT_NOTE="（保持未更新）"
    return 0
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    src="$(optional_source "$id")"; ref="$(optional_ref "$id")"
    # dry-run 只印计划：**不调** extensions_main —— 它会给 URL 来源建临时目录，
    # 那已经算落盘（「不落盘」的承诺里不该混进一个 mkdtemp）。
    if [ "$installed_before" -eq 1 ]; then
      sayf '        ℹ️  [dry-run] 将更新 %s（来源 %s%s）\n' \
        '        ℹ️  [dry-run] Will update %s (source %s%s)\n' \
        "$(optional_name "$id")" "$src" "${ref:+ · ref $ref}"
    else
      sayf '        ℹ️  [dry-run] 将安装 %s（来源 %s%s）\n' \
        '        ℹ️  [dry-run] Will install %s (source %s%s)\n' \
        "$(optional_name "$id")" "$src" "${ref:+ · ref $ref}"
    fi
    OPT_EXT_STATE=dry
    return 0
  fi

  if [ "$installed_before" -eq 1 ]; then
    recorded_src="$(optional_ledger_field "$id" 4)"
    src_rc=0
    optional_source_same "$id" || src_rc=$?
    if [ "$src_rc" -eq 1 ]; then
      printf '        ⛔ 未更新：来源与已装记录不同（覆盖需人工确认）\n'
      printf '        原因：账本 source=%s · 本次 source=%s\n' \
        "${recorded_src:-（未记录）}" "$(optional_source "$id")"
      printf '        确认覆盖: %s\n' "$(optional_retry_command "$id" 3)"
      OPT_EXT_STATE=failed; OPT_EXT_NOTE="未更新（来源不同）"; OPT_EXT_VER="$old_ver"
      return 0
    fi
    upstream="$(optional_upstream_commit "$id")"
    if [ -n "$upstream" ] && [ "$upstream" = "$old_commit" ]; then
      printf '        ✅ 已是最新（%s），未改动\n' \
        "$(optional_version_short "$old_ver" "$old_commit")"
      OPT_EXT_STATE=latest; OPT_EXT_VER="$old_ver"; OPT_EXT_NOTE="（已是最新）"
      return 0
    fi
    # 上游确实有新提交 ⇒ 这就是「更新到最新」的显式授权
    if [ -n "$upstream" ]; then force=1; fi
  fi

  optional_run_one "$id" "$force"; rc=$?
  if [ "$rc" -eq 3 ] && [ "$installed_before" -eq 1 ] && [ "$force" -eq 0 ]; then
    # 同源同提交、内容却不同（目录被改过 / 未提交的改动）⇒ 仍属「更新到最新」的授权范围
    printf '        ℹ️  内容与已装不同（同提交）⇒ 按「更新到最新」授权覆盖重试（--force）\n'
    optional_run_one "$id" 1; rc=$?
  fi

  # ── 假绿修复：rc ≠ 0 **一律**走失败分支（不看目录在不在）──
  if ! optional_verify "$id" "$rc"; then
    if [ "$installed_before" -eq 1 ]; then
      OPT_EXT_NOTE="未更新（exit ${rc}）"
    else
      OPT_EXT_NOTE="未装（exit ${rc}）"
    fi
    printf '        ⚠️  %s %s\n' "$(optional_name "$id")" "$OPT_EXT_NOTE"
    if [ "$rc" -eq 0 ]; then
      printf '        原因：rc=0 但回读不到（目录缺 / 契约文件为空）—— 不算装成\n'
    elif [ "$rc" -eq 3 ]; then
      printf '        原因：目标已存在且版本/内容不同（默认拒绝覆盖）\n'
    else
      printf '        原因：extensions install 退出码 %s（原始错误见上）\n' "$rc"
    fi
    printf '        重试: %s\n' "$(optional_retry_command "$id" "$rc")"
    OPT_EXT_STATE=failed; OPT_EXT_VER="$old_ver"
    return 0
  fi

  new_ver="$(optional_ledger_field "$id" 2)"
  new_commit="$(optional_ledger_field "$id" 3)"
  OPT_EXT_VER="${new_ver:-$old_ver}"
  if [ -n "$new_commit" ]; then
    printf '        ✅ 回读通过：commit=%s\n' "${new_commit:0:12}"
  else
    printf '        ✅ 回读通过（账本无 commit：非 git 来源）\n'
  fi
  if [ "$installed_before" -eq 1 ]; then
    if [ -n "$new_commit" ] && [ "$new_commit" = "$old_commit" ]; then
      printf '        ✅ 已是最新（%s），未改动\n' \
        "$(optional_version_short "$new_ver" "$new_commit")"
      OPT_EXT_STATE=latest; OPT_EXT_NOTE="（已是最新）"
      return 0
    fi
    if [ -z "$new_commit" ] && [ -z "$old_commit" ]; then
      printf '        🔄 已重装（%s；非 git 来源 ⇒ 无 commit 可比）\n' \
        "$(optional_version_line "$new_ver" "$old_ver")"
    else
      printf '        🔄 %s → %s\n' \
        "$(optional_version_line "$old_ver" "$old_commit")" \
        "$(optional_version_line "$new_ver" "$new_commit")"
    fi
    OPT_EXT_STATE=updated; OPT_EXT_CHANGED=1
    return 0
  fi
  OPT_EXT_STATE=installed; OPT_EXT_CHANGED=1
  return 0
}

# 回读校验（**rc = 0 不算成功** —— 假绿正是从这里来的）：
#   `rc == 0` **且** 目录在 **且** 契约文件存在且非空。
# 牧笛不在这里判（委派给自己的引导件，状态在它自己的账本里 —— 不猜）。
optional_verify() {  # <id> [rc] → 0 = 通过
  local id="$1" rc="${2:-0}" contract=""
  case "$id" in
    flute) return 0 ;;
    web)   contract=shell.json ;;
    game)  contract=vertical.yaml ;;
    *)     return 1 ;;
  esac
  [ "$rc" -eq 0 ] || return 1
  [ -d "$SHEPHERD_HOME/extensions/$id" ] || return 1
  [ -s "$SHEPHERD_HOME/extensions/$id/$contract" ] || return 1
  return 0
}

# 装完文件的「最后一公里」：消费者是**网页服务**，不是网关。
# 只 try-restart **已存在**的单元（未运行则不启动）；不生成、不改用户的 unit。
optional_restart_web() {
  local unit="${UNIT_DIR:-$HOME/.config/systemd/user}/shepherd-web.service" rc=0
  if [ ! -f "$unit" ]; then
    printf '   ℹ️  Web 壳已就位，但本机没有 shepherd-web.service —— 浏览器端不会出现。部署见 deploy/README.md §3\n'
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '   ℹ️  [dry-run] 将重启网页服务: systemctl --user try-restart shepherd-web.service\n'
    return 0
  fi
  systemctl --user try-restart shepherd-web.service >/dev/null 2>&1
  rc=$?
  if [ "$rc" -ne 0 ]; then
    printf '   ⚠️  网页服务重启失败（exit %s）—— 手动跑一行: systemctl --user try-restart shepherd-web.service\n' "$rc"
  else
    printf '   ✅ 网页服务已重启（shepherd-web.service）—— 新装的壳已加载\n'
  fi
  return 0
}

# 稍后再装的一句命令（非交互 / 非法输入两次都指到它）
optional_switch_hint() {
  printf 'bash %s/scripts/install.sh optional --optional all' "$SCRIPT_REPO"
}

# 用法错误：同一个决定不能有两个来源（`--optional` 与 flute 两开关），以及
# `--update` / `--optional` 的值必须认得。调用点在 main() 的第一步与非交互的身份收口之前
# ⇒ **任何落盘之前**（用法错误一个目录 / 文件都不产生）。
optional_check_flags() {
  case "${UPDATE_MODE:-}" in
    ""|latest|keep) ;;
    *)
      printf '⛔ --update / SHEPHERD_UPDATE_MODE 的值不认识：%s（可用 latest, keep）\n' \
        "$UPDATE_MODE" >&2
      printf '   用法错误（exit 2）。\n' >&2
      exit 2
      ;;
  esac
  case "${EXT_VERSION_MODE:-}" in
    ""|latest|keep) ;;
    *)
      printf '⛔ --ext-version / SHEPHERD_EXT_VERSION 的值不认识：%s（可用 latest, keep）\n' \
        "$EXT_VERSION_MODE" >&2
      printf '   用法错误（exit 2）。\n' >&2
      exit 2
      ;;
  esac
  if [ "$OPTIONAL_GIVEN" -eq 1 ] && [ "$FLUTE_FLAGS" -gt 0 ]; then
    printf '⛔ --optional 与 --with-flute / --skip-flute 不能同时使用（它们是对同一个问题「装哪些可选组件」的两种来源）\n' >&2
    printf '   用法错误（exit 2）。\n' >&2
    exit 2
  fi
  if [ "$OPTIONAL_GIVEN" -eq 1 ]; then
    if ! optional_parse_selection "$OPTIONAL_SELECTION" >/dev/null; then
      printf '⛔ --optional 的值不认识：%s（可用 flute,web / 1,2 / all / none；Game 垂类请单独安装）\n' \
        "$OPTIONAL_SELECTION" >&2
      printf '   用法错误（exit 2）。\n' >&2
      exit 2
    fi
  fi
}

# 入口：显式选择 → 直接执行；有输入通道 → 一次菜单；都没有 → 只给命令。
optional_offer() {
  local ids="" raw="" attempt=0 id="" total=0 i=0 summary="" sep=""
  local web_changed=0 web_kept=0 opt_mode="latest"
  optional_check_flags

  if [ "$OPTIONAL_GIVEN" -eq 1 ] || [ -n "$FLUTE_MODE" ]; then
    # ── ① 显式选择（开关 / 环境变量）⇒ **不提问**，直接执行 ──
    say '\n▶ 可选组件 · 牧笛 · Web 壳' '\n▶ Optional components · Flute · Web shell'
    if [ "$OPTIONAL_GIVEN" -eq 1 ]; then
      sayf '   ℹ️  已由开关决定（--optional %s）\n' \
        '   ℹ️  Decided by the flag (--optional %s)\n' "${OPTIONAL_SELECTION:-none}"
      # 值已在 optional_check_flags 里收口（用法错误零落盘）⇒ 这里只取值
      ids="$(optional_parse_selection "$OPTIONAL_SELECTION")" || ids=""
    else
      sayf '   ℹ️  已由开关决定（%s）\n' \
        '   ℹ️  Decided by the flag (%s)\n' \
        "$([ "$FLUTE_MODE" = yes ] && printf -- '--with-flute' || printf -- '--skip-flute')"
      if [ "$FLUTE_MODE" = yes ]; then ids="flute"; fi
    fi
  elif fd3_open || has_terminal; then
    # ── ② 交互：一次菜单（复用同一条 fd 3 通道；绝不读 stdin）──
    fd3_open || exec 3</dev/tty
    printf '\n'
    optional_menu
    while :; do
      raw="$(ask '   选择 [1-2，逗号分隔，如 1,2；a = 全部；? = 重看]' '')"
      case "$raw" in
        '?'|'？') optional_menu; continue ;;
      esac
      if ids="$(optional_parse_selection "$raw")"; then break; fi
      attempt=$((attempt + 1))
      if [ "$attempt" -ge 3 ]; then
        printf '   ⚠️  输入仍不合法（%s）⇒ 按「都不装」继续；稍后可: %s\n' \
          "$raw" "$(optional_switch_hint)"
        ids=""
        break
      fi
      printf '   ⚠️  输入不合法：%s（1-2 的集合 / 逗号分隔 / a = 全部 / 回车 = 都不装）\n' "$raw"
    done
  else
    # ── ③ 非交互（CI / 容器）：不提问、不阻塞、不失败，只给两条可复制命令 ──
    say '\n▶ 可选组件 · 牧笛 · Web 壳（可多选，回车 = 都不装）' \
      '\n▶ Optional components · Flute · Web shell (multi-select; Enter = none)'
    say '   ℹ️  非交互（无可读输入）⇒ 不提问；需要时自行安装:' \
      '   ℹ️  Non-interactive (no readable input) => not prompting; install later with:'
    printf '        %s\n' "$(optional_retry_command flute)"
    printf '        %s\n' "$(optional_retry_command web)"
    return 0
  fi

  # ── 依赖补全 + 更新策略 + 计划 ──
  if [ -n "$ids" ]; then ids="$(optional_resolve_deps "$ids")"; fi
  if [ -z "$ids" ]; then
    for id in flute web; do
      sayf '   ⏭ %s 已跳过（需要时: %s）\n' \
        '   ⏭ %s skipped (install later with: %s)\n' "$(optional_name "$id")" "$(optional_retry_command "$id")"
    done
    say '\n▶ 可选组件结果\n   都没装（框架不含可选组件）\n   网页端：本次未装壳 ⇒ 无需重启' \
      '\n▶ Optional component result\n   Nothing installed (the framework has no optional components)\n   Web UI: no shell installed this run => no restart needed'
    return 0
  fi
  # 已装的 Web 壳要不要升级，是本轮**唯一**一个「覆盖已装文件」的决定 ⇒ 问一次
  # （显式 --ext-version / 环境变量 ⇒ 不问；非交互 ⇒ latest 兜底；非法输入 ⇒ keep）。
  OPT_UPDATE_MODE=""; OPT_UPDATE_INSTALLED=""
  optional_update_mode "$ids"
  opt_mode="${OPT_UPDATE_MODE:-latest}"
  case "$opt_mode" in latest|keep) ;; *) opt_mode=keep ;; esac
  if [ "$DRY_RUN" -eq 1 ]; then
    sayf '   ℹ️  [dry-run] 将安装 %s\n' '   ℹ️  [dry-run] Will install %s\n' "$(optional_plan_text "$ids")"
  else
    sayf '   ▶ 安装顺序：%s\n' '   ▶ Install order: %s\n' "$(optional_plan_text "$ids")"
  fi
  # 没有已装组件就没什么可「更新/保持」的 ⇒ 不印策略行（避免凭空多一句）
  if [ -n "${OPT_UPDATE_INSTALLED:-}" ]; then
    if [ "$opt_mode" = keep ]; then
      say '   ℹ️  更新策略：保持不更新（已装的组件原样保留；未装的照常安装）' \
        '   ℹ️  Update policy: keep (installed components stay as-is; missing ones still install)'
    else
      say '   ℹ️  更新策略：更新到最新（已装的跟随 main；上游无新提交则不动）' \
        '   ℹ️  Update policy: latest (installed components follow main; unchanged if upstream has no new commit)'
    fi
  fi

  # ── 顺序执行：声明顺序 = 执行顺序；单个失败不影响其它，也不影响退出码 ──
  for id in $ids; do total=$((total + 1)); done
  for id in $ids; do
    i=$((i + 1))
    sayf '   [%s/%s] %s\n' '   [%s/%s] %s\n' "$i" "$total" "$(optional_name "$id")"
    if [ "$id" = flute ]; then
      # 委派恒 0 ⇒ 成败取它自己那条失败行（不看 rc，也不替它说「装成」）
      optional_run_one flute
      if [ "$DRY_RUN" -eq 1 ]; then
        summary="${summary}${sep}$(optional_name "$id")$(bi '（dry-run）' ' (dry-run)')"; sep=" · "
      elif [ "$OPT_FLUTE_RESULT" = no ]; then
        summary="${summary}${sep}$(bi '⚠️ 牧笛 未装（引导件失败，命令见上）' '⚠️ Flute not installed (bootstrap failed; command above)')"; sep=" · "
      else
        summary="${summary}${sep}$(bi '✅ 牧笛（已委派，状态见其自身账本）' '✅ Flute (delegated; see its own ledger for status)')"; sep=" · "
      fi
      continue
    fi
    optional_apply_ext "$id" "$opt_mode"
    case "$OPT_EXT_STATE" in
      dry)
        summary="${summary}${sep}$(optional_name "$id")$(bi '（dry-run）' ' (dry-run)')" ;;
      installed|updated)
        summary="${summary}${sep}✅ $(optional_name "$id")${OPT_EXT_VER:+ $OPT_EXT_VER}"
        case "$id" in web) web_changed=1 ;; esac ;;
      latest|kept)
        summary="${summary}${sep}✅ $(optional_name "$id")${OPT_EXT_VER:+ $OPT_EXT_VER}${OPT_EXT_NOTE}"
        case "$id" in web) web_kept=1 ;; esac ;;
      *)
        summary="${summary}${sep}⚠️ $(optional_name "$id") ${OPT_EXT_NOTE}" ;;
    esac
    sep=" · "
  done

  if [ "$DRY_RUN" -eq 1 ]; then
    say '   ℹ️  [dry-run] 未执行、未落盘（去掉 --dry-run 即真装）' \
      '   ℹ️  [dry-run] Nothing executed or written (remove --dry-run to install for real)'
    return 0
  fi

  sayf '\n▶ 可选组件结果\n   %s\n' '\n▶ Optional component result\n   %s\n' "$summary"
  if [ "$web_changed" -eq 1 ]; then
    optional_restart_web
  elif [ "$web_kept" -eq 1 ]; then
    say '   网页端：本次未更新壳 ⇒ 无需重启' '   Web UI: shell not updated this run => no restart needed'
  else
    say '   网页端：本次未装壳 ⇒ 无需重启' '   Web UI: shell not installed this run => no restart needed'
  fi
  return 0
}

# ══ 更新策略 · 一个决策贯穿全程（框架 + 扩展同一套）══════════════════════════
#
# 设计：`docs/design/configuration.md` §7.3「安装物的更新策略」。
# 为什么放在这里（而不是跟着各阶段各问一次）：安装器碰到的每一个 git 安装物——
#   · 框架 `$INSTALL_DIR`（shepherd-flow 检出）
#   · 扩展 `$SHEPHERD_HOME/extensions/web|game`
#   · 牧笛（委派给它自己的引导件，本次只透传决定）
# ——用的是**同一个决定、同一套守卫、同一种输出**。三次追问、三份判据 = 三种行为。
#
# 决定顺序（先到先得，只有 ④ 会问人）：
#   ① `--update latest|keep`（总开关）⇒ 不问
#   ② `SHEPHERD_UPDATE_MODE`（等价：同一问的直答，也是 exec 重跑的传递通道）⇒ 不问
#   ③ 一个已装 unit 都没有（首次安装）⇒ 不问，keep（无副作用：没东西可更新）
#   ④ 无可读输入（CI / 容器 / 无 tty）⇒ 不问，默认 latest
#   ⑤ 有输入通道（fd 3 或 /dev/tty）⇒ 问**一次**；非法输入重问，3 次仍非法 ⇒ keep
#      （非法输入**绝不**触发覆盖）
# 结果写 `UPDATE_MODE` 并 `export SHEPHERD_UPDATE_MODE` 给子进程（扩展阶段、exec 重跑）。
# 扩展阶段的 `--ext-version` / `SHEPHERD_EXT_VERSION` 保留为**别名**（更具体，优先级更高）。

# 框架是不是一个 git 检出（`.git` 目录，或 worktree 的指针文件）
framework_installed() { [ -e "$INSTALL_DIR/.git" ]; }

# 框架当前提交的短 sha（7 位，与 self_update.sh 的输出同口径；拿不到 ⇒ 空）
framework_head_short() {
  local _h=""
  _h="$(git -C "$INSTALL_DIR" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null)" || _h=""
  printf '%s' "${_h:0:7}"
}

# 「已装」一行：`框架 edffe37 · Web 壳 0.2.0 · Game 0.1.0`（没有已装 unit ⇒ 空输出）。
# `scope=ext` 只列扩展（`install.sh optional` 是可选组件的单独入口，它不动框架）。
update_units_describe() {  # <all|ext>
  local scope="${1:-all}" out="" ver="" id=""
  if [ "$scope" = all ] && framework_installed; then
    out="框架 $(framework_head_short)"
  fi
  for id in web game; do
    optional_installed "$id" || continue
    ver="$(optional_ledger_field "$id" 2)"
    if [ -n "$out" ]; then out="${out} · "; fi
    out="${out}$(optional_name "$id")${ver:+ $ver}"
  done
  printf '%s' "$out"
}

# 问一次（或直答）⇒ 写 UPDATE_MODE 并导出。
update_ask_once() {  # <all|ext>
  local scope="${1:-all}" listed="" raw="" attempt=0
  # exec 重跑（框架刚被快进过）：**不再提问**，但 UPDATE_MODE 继续生效
  # （扩展阶段仍按它执行 —— 这就是「一个决定管两头」）。
  if [ "${SHEPHERD_SELF_UPDATED:-0}" = 1 ]; then
    UPDATE_MODE="${UPDATE_MODE:-${SHEPHERD_UPDATE_MODE:-latest}}"
    export SHEPHERD_UPDATE_MODE="$UPDATE_MODE"
    return 0
  fi
  UPDATE_MODE="${UPDATE_MODE:-${SHEPHERD_UPDATE_MODE:-}}"
  case "$UPDATE_MODE" in
    latest|keep) export SHEPHERD_UPDATE_MODE="$UPDATE_MODE"; return 0 ;;
  esac
  listed="$(update_units_describe "$scope")"
  if [ -z "$listed" ]; then
    # 首次安装：没有任何已装 unit ⇒ 不问（keep 在这里无副作用）
    UPDATE_MODE=keep
    export SHEPHERD_UPDATE_MODE="$UPDATE_MODE"
    return 0
  fi
  if ! fd3_open && ! has_terminal; then
    UPDATE_MODE=latest
    export SHEPHERD_UPDATE_MODE="$UPDATE_MODE"
    return 0
  fi
  fd3_open || exec 3</dev/tty
  printf '已装：%s\n' "$listed"
  printf '  1) 全部更新到最新\n'
  printf '  2) 全部保持不更新\n'
  while :; do
    raw="$(ask '选择 [1-2，回车 = 1]' '1')"
    case "$raw" in
      1|latest|更新|更新到最新) UPDATE_MODE=latest; break ;;
      2|keep|不更新|保持|保持不更新) UPDATE_MODE=keep; break ;;
    esac
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 3 ]; then
      printf '   ⚠️  输入仍不合法（%s）⇒ 按「全部保持不更新」继续（不覆盖已装文件）\n' "$raw"
      printf '        稍后要更新: %s\n' "$(update_later_hint)"
      UPDATE_MODE=keep
      break
    fi
    printf '   ⚠️  输入不合法：%s（1 = 全部更新到最新 / 2 = 全部保持不更新 / 回车 = 1）\n' "$raw"
  done
  export SHEPHERD_UPDATE_MODE="$UPDATE_MODE"
}

# 框架自更新 —— 唯一有**真实危险**的一处：`install.sh` 正在被执行时被 git 改写，
# bash 会按旧偏移量读新文件的字节（读到错位内容）。因此动作全部交给
# `scripts/self_update.sh`（纯 bash、另一进程），成功后**只做**一件事：exec 一份新的
# bash 重跑安装器。
#   · 只有正在执行的脚本**位于 `$INSTALL_DIR` 内**才 exec —— 来自别处（`curl | bash`
#     的临时文件）时只更新目录并提示「从新目录重跑」，不死循环；
#   · 重跑带 `SHEPHERD_SELF_UPDATED=1`（不再提问、不再更新 ⇒ 防环），
#     `SHEPHERD_UPDATE_MODE` 原样传下去（扩展阶段仍按它执行）；
#   · 任何非 0 结果都只是**一行提示**：安装继续用当前代码完成（更新失败 ≠ 装不上）。
framework_update_apply() {
  local rc=0 out="" self="" args=() _src="" _ref=""
  [ "${SHEPHERD_SELF_UPDATED:-0}" = 1 ] && return 0
  framework_installed || return 0
  if [ ! -f "$SCRIPT_DIR/self_update.sh" ]; then
    printf '   ⚠️  框架自更新脚本缺失（%s/self_update.sh）⇒ 跳过框架更新\n' "$SCRIPT_DIR"
    return 0
  fi
  args=(--dir "$INSTALL_DIR" --mode "${UPDATE_MODE:-latest}")
  # 显式 --repo-url / SHEPHERD_REPO_URL 是**本次**的来源，优先于既有检出的 origin：
  # 老检出的 origin 可能指向当初那个本地路径（早已不前进），只 fetch origin 会永远「已是最新」。
  _src="${REPO_URL:-${SHEPHERD_REPO_URL:-}}"
  if [ -n "$_src" ]; then
    _ref="$(git -C "$INSTALL_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    if [ -z "$_ref" ] || [ "$_ref" = "HEAD" ]; then _ref="main"; fi
    args+=(--source "$_src" --ref "$_ref")
  fi
  if [ "$DRY_RUN" -eq 1 ]; then args+=(--dry-run); fi
  out="$(bash "$SCRIPT_DIR/self_update.sh" "${args[@]}" 2>&1)"
  rc=$?
  [ -n "$out" ] && printf '%s\n' "$out"
  case "$rc" in
    0)
      self="$(realpath -- "${0:-}" 2>/dev/null || true)"
      case "$self" in
        "${INSTALL_DIR%/}"/*)
          printf '↻ 框架已更新 ⇒ 用新代码重跑安装（不再提问）\n\n'
          export SHEPHERD_SELF_UPDATED=1 SHEPHERD_UPDATE_MODE="${UPDATE_MODE:-latest}"
          # 带上已经落定的 `--dir`：零参数向导里安装目录是**问**出来的，不在原始参数里
          # ⇒ 不带它重跑会再问一次（「重跑不再提问」就破了）。
          exec bash "$INSTALL_DIR/scripts/install.sh" --dir "$INSTALL_DIR" \
            ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
          ;;
        *)
          printf '   ℹ️  本次运行的脚本不在 %s 内（curl | bash 的临时文件）⇒ 不自动重跑；\n' \
            "$INSTALL_DIR"
          printf '       从新目录重跑: bash %s/scripts/install.sh\n' "$INSTALL_DIR"
          ;;
      esac
      ;;
    10) : ;;   # 已是最新
    11)
      # keep / dry-run 不该出现「选了 latest 却没更新」的告警；其余原因（脏 / 非 git / 空检出）
      # 都必须让人看见：继续用旧代码安装，旧代码可能不认识新产物。
      if [ "${DRY_RUN:-0}" -eq 0 ] && [ "${UPDATE_MODE:-keep}" = latest ]; then
        printf '   ⛔ 已选择「全部更新到最新」，但框架未更新（原因见上）⇒ 本次继续用**当前检出**的代码。\n'
        printf '      旧代码可能不认识新产物，后续会以「解压 / 版本校验失败」告终；先按上面的命令处理再重跑。\n'
      fi
      ;;
    12)
      if [ "${DRY_RUN:-0}" -eq 0 ]; then
        printf '   ⛔ 已选择「全部更新到最新」，但本地与上游分叉 ⇒ 本次继续用**当前检出**的代码。\n'
        printf '      按上面的 pull --rebase（或自行合并）后再重跑，才能用上新代码。\n'
      fi
      ;;
    *)
      printf '   ⚠️  框架更新没跑成（exit %s）⇒ 用当前代码继续安装（不影响安装结果）\n' "$rc"
      ;;
  esac
  return 0
}

# ══ 子命令分派 · Subcommand dispatch ═══════════════════════════════════════
# 三条平行入口（doctor / flute / link）在**定义之后**才执行 —— 重排后它们被推到
# 向导段之后（那里才有位置放「问目录」）。守卫与 `wizard_wanted()` 各自显式排除它们。

# 子命令 extensions —— 实例扩展的装 / 列 / 卸（不落安装树，也不进向导）。
if [ "$EXTENSIONS_ONLY" -eq 1 ]; then
  extensions_main
  exit $?
fi

# 子命令 optional —— 可选组件的**单独入口**（`bash <检出>/scripts/install.sh optional --optional all`）。
# 与收尾那条路径**同一份实现**（同一份菜单 / 同一份依赖补全 / 同一份失败隔离）：
# 「装完再装」「失败重试」与测试都用它。恒 exit 0（组件失败不改退出码）。
if [ "$OPTIONAL_ONLY" -eq 1 ]; then
  # 更新策略仍是「一次决定」：这个入口的安装物只有扩展 ⇒ 只列扩展（不动框架）。
  # 用法错误（--update / --optional 的值不认识）仍要在**问人之前**收口。
  optional_check_flags
  update_ask_once ext
  optional_offer
  exit $?
fi

# doctor 的身份默认值（**每步都如实说明来源**，不静默猜）：--profile > SHEPHERD_PROFILE
# > 框架默认身份（与安装器同源：roles.DEFAULT_PROFILE_ID / 牧羊人）。
if [ "$DOCTOR" -eq 1 ]; then
  # `--deps` 收口视图（issue #16 问题 3）：只跑运行期依赖闭包那三条（A10 / A11 / A11b），
  # 不判身份 / 单元 / 库 —— 装完、卸包、升级之后最快的一次「这东西还能跑吗」。
  if [ "$DOCTOR_DEPS_ONLY" -eq 1 ]; then
    doctor_deps_main
    exit $?
  fi
  if [ "$PROFILE_GIVEN" -eq 0 ]; then
    if [ -n "${SHEPHERD_PROFILE:-}" ]; then
      PROFILE="$SHEPHERD_PROFILE"
      PROFILE_ORIGIN="$(bi "取 SHEPHERD_PROFILE 环境变量" "from the SHEPHERD_PROFILE environment variable")"
    else
      PROFILE="$FRAMEWORK_DEFAULT_PROFILE"
      PROFILE_ORIGIN="$(bi "未给 --profile ⇒ 框架默认身份" "no --profile ⇒ the framework default identity")"
    fi
  else
    PROFILE_ORIGIN="$(bi "--profile 显式给出" "given by --profile")"
  fi
  doctor_main
  exit $?
fi

# 子命令 flute —— 可选组件的**单独委派入口**（`bash <检出>/scripts/install.sh flute`）。
# 与安装器收尾那条路径**同一份实现**（同一 URL / 同一失败隔离 / 同一句可重试命令）：
# 「装完再装」「失败重试」与测试都用它。恒 exit 0（失败隔离是它的契约，不是安装器的特权）。
if [ "$FLUTE_ONLY" -eq 1 ]; then
  flute_delegate
  exit 0
fi

# 子命令 link —— CLI 入口的**单独建链入口**（`bash <检出>/scripts/install.sh link --dir <落点>`）。
# 与安装器收尾那条路径**同一份实现**（同一幂等 / 同一外来文件保护 / 同一 PATH 提示）：
# 「重跑建链」与测试都用它。恒 exit 0（建链失败不改退出码 —— 便利设施，非安装成败项）。
# `--no-link` 是**绝对**开关（给到这里也照样跳过），免得同一个词有两套含义。
if [ "$LINK_ONLY" -eq 1 ]; then
  INSTALL_DIR="${INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
  link_cli_entry
  exit 0
fi

# 子命令 bundle —— 内置运行时的**单独探查入口**（`bash <检出>/scripts/install.sh bundle`）。
# 做的事：解析来源 → 摘要闸门 → 解包 → 双自证，但**试装到临时目录**（不碰真实落点），
# 于是 CI / 现场都能先问一句「这份产物到底能不能装」。退出码就是四类分因码：
# 0 可用 · 1 没有可用 bundle（四级来源都空）· 20 摘要不符 · 21 归档损坏 · 22 版本不符 · 24 解压工具缺失。
if [ "$BUNDLE_PROBE" -eq 1 ]; then
  say '🔎 内置运行时 bundle 探查（试装到临时目录，不动真实落点）' \
      '🔎 Bundled runtime bundle probe (trial install in a temp dir; real install untouched)'
  sayf '   pin：Python %s · uv %s · 目标 %s\n' \
       '   pin: Python %s · uv %s · target %s\n' \
       "$PY_PIN_VERSION" "$UV_PIN_VERSION" "$BUNDLE_TARGET"
  _probe_home="$(mktemp -d 2>/dev/null || printf '%s/shepherd-bundle-probe.%s' "${TMPDIR:-/tmp}" "$$")"
  SHEPHERD_HOME="$_probe_home"
  bundle_prepare
  _probe_rc=$?
  if [ "$_probe_rc" -eq 0 ]; then
    sayf '✅ bundle 可用：解释器 %s · uv %s（幂等来源可复用）\n' \
         '✅ bundle usable: interpreter %s · uv %s (idempotent source reusable)\n' \
         "$BUNDLE_PY" "$BUNDLE_UV"
  elif [ "$_probe_rc" -eq 1 ]; then
    if lang_is_en; then
      printf '⛔ No usable bundled runtime: --bundle / SHEPHERD_BUNDLE / dist/ / release URL all empty\n' >&2
      printf '   The install will fall back to fetching from the network (build one with scripts/bundle/build.sh)\n' >&2
    else
      printf '⛔ 没有可用的内置运行时 bundle：--bundle / SHEPHERD_BUNDLE / dist/ / 发布地址 四级都没有\n' >&2
      printf '   安装会**回落到联网自取**（可用 scripts/bundle/build.sh 自建产物）\n' >&2
    fi
  else
    if lang_is_en; then
      printf '⛔ bundle probe failed (exit %s; see the cause above)\n' "$_probe_rc" >&2
    else
      printf '⛔ bundle 探查失败（exit %s，分因见上）\n' "$_probe_rc" >&2
    fi
  fi
  bundle_cleanup
  rm -rf "$_probe_home"
  exit "$_probe_rc"
fi

# ── 身份默认值 · Identity defaults（D1 / D2，同属「用法/环境错 ⇒ exit 2」口径）──
# D1：--admin ⇒ 未显式给的身份取**框架默认身份**（roles.DEFAULT_PROFILE_ID / 牧羊人）。
# D2：不带 --admin 又未给 --profile ⇒ exit 2 —— 消掉与框架默认身份不一致的 `default`
#     第三态；框架默认身份属管理员，普通实例的身份是这台部署特有的，必须显式声明。
# 显式给出的 --profile / --name 一律尊重，**绝不覆盖**（也不在此处改写它们）。
# 调用位置：非交互路径**就地**（本段末尾 —— 任何落盘之前 ⇒ 用法错误一个目录/文件都不
# 产生）；交互路径在 config 之后的晚期（问完身份那一刻）—— 两处**同一份实现**，
# 不是两份判据。
resolve_identity_defaults() {
  if [ -z "$PROFILE" ] && [ "$SKIP_PROFILE" -ne 1 ]; then
    if [ "$ADMIN" -eq 1 ]; then
      PROFILE="$FRAMEWORK_DEFAULT_PROFILE"
    else
      printf '⛔ 未指定 --profile：框架默认身份 %s（牧羊人）属管理员\n' "$FRAMEWORK_DEFAULT_PROFILE" >&2
      printf '   —— 要建这个身份请加 --admin；否则显式给出本实例的 --profile <id>\n' >&2
      printf '   （普通实例的身份是「这台部署特有」的，安装器不替你猜）。用法错误（exit 2）。\n' >&2
      return 2
    fi
  fi
  if [ -z "$NAME" ] && [ -n "$PROFILE" ]; then
    if [ "$ADMIN" -eq 1 ] && [ "$PROFILE" = "$FRAMEWORK_DEFAULT_PROFILE" ]; then
      NAME="$FRAMEWORK_DEFAULT_NAME"
    else
      NAME="$PROFILE"
    fi
  fi
  return 0
}

# ── 模型前置检查 · Model pre-flight（D7）─────────────────────────────────
# 建身份必须知道用哪个模型；没有就**说清并 exit 2**（不造假默认）。
# `--dry-run` 只印计划、不建身份 ⇒ 不要求 `--model`。
# 调用位置与「身份默认值」同一处（非交互就地 / 交互晚期）——晚期那一刻它仍在
# **建身份之前** ⇒ 响亮失败，且不产生半个 profile。
require_model() {
  if [ "$DRY_RUN" -ne 1 ] && [ "$SKIP_PROFILE" -ne 1 ] && [ -z "$MODEL" ]; then
    printf '⛔ 未指定 --model：建身份必须知道默认模型（框架无模型默认值，不替你猜）。\n' >&2
    printf '   非交互环境无法进向导 ⇒ 显式给 --model <模型名>。用法错误（exit 2）。\n' >&2
    return 2
  fi
  return 0
}

# 非交互路径（接不上输入流 / 身份已显式声明）⇒ 两问不适用：就地收口。
# 交互路径（WIZARD_PENDING=1）这两条在晚期走 —— 见 main 主流程 config 之后。
if [ "$WIZARD_PENDING" -eq 0 ]; then
  # 用法错误优先于身份收口：`--optional` 与 flute 两开关同时给 ⇒ exit 2（**零落盘**）。
  # （交互路径由 main() 的第一步收口 —— 两条路都在任何阶段之前。）
  optional_check_flags
  resolve_identity_defaults || exit $?
  require_model || exit $?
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
  printf '\n=== install.sh 起跑 %s（profile=%s dir=%s）===\n' "$(date -Is)" "${PROFILE:-—}" "$INSTALL_DIR" >>"$LOG"
fi

# ── 输出与日志 ────────────────────────────────────────────────────────

step() {
  printf '\n▶ %s\n' "$1"
  # 阶段标题也落日志：否则 FOLD 模式下 install.log 只有起跑那一行，
  # 用户无法从日志判断走到哪一步（命令输出由 run() 另行追加）。
  if [ "${DRY_RUN:-0}" -ne 1 ] && [ -n "${LOG:-}" ]; then
    printf '\n▶ %s\n' "$1" >>"$LOG"
  fi
}

# --dry-run：只印计划，不改系统（阶段 1 前提检查仍真跑 —— 它本来就只读）。
# 判据：dry-run 跑完，INSTALL_DIR / SHEPHERD_HOME 里不新增任何东西。
dry_skip() {  # dry_skip <中文计划> [English plan]
  local _zh="$1" _en="${2:-$1}"
  if lang_is_en; then printf '   ℹ️  [dry-run] Will %s\n' "$_en"; else printf '   ℹ️  [dry-run] 将 %s\n' "$_zh"; fi
}

# run <标签> <命令...>：折叠模式只回一行状态；完整模式逐字流式（并落日志）
run_label_en() {
  case "$1" in
    "git clone") printf 'git clone' ;;
    "锁定提交 "*) printf 'checkout commit %s' "${1#锁定提交 }" ;;
    "取回目标提交（网络类，最多重试 3 次）") printf 'fetch target commit (network; up to 3 retries)' ;;
    "自取 Python "*) printf 'fetch Python %s' "${1#自取 Python }" ;;
    "uv venv（内置解释器 Python "*) printf 'uv venv (bundled Python %s)' "${1#uv venv（内置解释器 Python }" ;;
    "uv venv（Python "*) printf 'uv venv (Python %s)' "${1#uv venv（Python }" ;;
    "uv sync（按 uv.lock）") printf 'uv sync (from uv.lock)' ;;
    "uv pip install --offline（锁定清单 · 零网络）") printf 'uv pip install --offline (locked requirements; no network)' ;;
    "uv pip install --offline -e（本仓库 · editable · 零网络）") printf 'uv pip install --offline -e (this repo; editable; no network)' ;;
    "shepherd profile create "*) printf 'create profile %s' "${1#shepherd profile create }" ;;
    "shepherd profile validate "*) printf 'validate profile %s' "${1#shepherd profile validate }" ;;
    "渲染并安装网关 unit（+ enable --now）") printf 'render and install gateway unit (+ enable --now)' ;;
    "渲染并安装网关 unit") printf 'render and install gateway unit' ;;
    "落完成标记（只装框架、未建身份）") printf 'write completion marker (framework only; no identity)' ;;
    "收尾（安装 unit + 落完成标记）") printf 'finalize (install unit + completion marker)' ;;
    "停服务并取消开机自启") printf 'stop service and disable autostart' ;;
    *) printf '%s' "$1" ;;
  esac
}

run() {
  local label="$1"; shift
  if lang_is_en; then label="$(run_label_en "$label")"; fi
  local rc
  if [ "$FOLD" -eq 1 ]; then
    printf '   ⏳ %s … ' "$label"
    "$@" >>"$LOG" 2>&1; rc=$?
    if [ "$rc" -eq 0 ]; then printf '✅\n'; else printf '❌ (rc=%s; see %s)\n' "$rc" "$LOG"; fi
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

# run_in_dir <目录> <标签> <命令...>：在指定目录里跑命令。
# 用位置参数传目录（不拼 "cd '<dir>' && …" 字符串）⇒ 路径含空格/特殊字符也不会散架。
run_in_dir() {
  local _dir="$1" _label="$2"; shift 2
  run "$_label" bash -c 'cd "$1" || exit 1; shift; exec "$@"' _ "$_dir" "$@"
}

# 日志脱敏：值一律抹掉（只保留键名/结构）。落盘后整体过一遍。
redact_log() {
  [ -f "$LOG" ] || return 0
  sed -i -E \
    -e 's/([A-Za-z0-9_]{0,32}(TOKEN|SECRET|PASSWORD|API_KEY|APP_ID)[A-Za-z0-9_]{0,32}[[:space:]]*=[[:space:]]*)[^[:space:]]+/\1***/Ig' \
    -e 's#(https?://)[^/@[:space:]]+:[^/@[:space:]]+@#\1***:***@#g' \
    "$LOG" 2>/dev/null || true
  # 注册口令是**密钥**：按**字面值**逐字抹掉（不依赖它是否以 `KEY=` 的形态出现）。
  # 用 awk 的 index/substr 而不是 sed：口令里可能有 `/`、`.`、`*` 等正则元字符。
  local _tok="${INVITE_TOKEN:-${SHEPHERD_AGENT_INVITE:-}}"
  if [ -n "$_tok" ]; then
    awk -v tok="$_tok" '
      {
        line = ""
        while ((i = index($0, tok)) > 0) {
          line = line substr($0, 1, i - 1) "***"
          $0 = substr($0, i + length(tok))
        }
        print line $0
      }
    ' "$LOG" >"$LOG.redacted" 2>/dev/null && mv -f "$LOG.redacted" "$LOG"
    rm -f "$LOG.redacted" 2>/dev/null || true
  fi
}

# ── 模型名单**只从框架侧问** · Framework catalog probe（bash 里**零模型名**）──────────
# 真源 = `src/shepherd/providers/model_catalog.py`（本仓唯一的模型名真源）。走它的
# **行协议**（`--lines`，见该模块 `render_lines`）：逐行制表符分隔 ⇒ 纯 shell 就能取字段，
# 不必引 jq 之类的解析器（菜单不引外部依赖）。
#
# 🔴 **「调不到」≠「没有」**（与业务线那条「不可测 ≠ 假 0」同源）：
#   · `status=unreadable`（或**压根没有 `status` 行** —— 解释器崩在 import 层）⇒ 调不到，
#     `reason` 行带回原因，调用方必须**把原因说出来**再退回手输；
#   · `status=ok` 且 `empty=1` / 没有 `model` 行 ⇒ 框架**明确说没有**候选。
#   旧写法 `… 2>/dev/null || true` 把这两种压成同一条手输提示 —— 没人知道是坏了还是本来
#   如此（名单备得再好也照样无声退回）。
#
# 解释器：① 安装落点的 venv（本函数在 `config` 之后才被调用 ⇒ 常规路径那一刻它已就位）
#         ② 调用方所在检出的 venv（重跑 / dry-run：落点还没建 venv 时的可用解释器）
#         ③ PATH 上的 python3（多半缺依赖 ⇒ 如实报「调不到」，不造假默认）
MC_STATUS=""
MC_REASON=""
MC_EMPTY=""
MC_RAW=""
MC_DEFAULT=""
MC_DEFAULT_SOURCE=""
MC_PMENU_DEFAULT=""
MC_PMENU_SOURCE=""
MC_GROUP_ID=()
MC_GROUP_LABEL=()
MC_GROUP_DEFAULT=()
MC_GROUP_SOURCE=()
MC_MODEL_GROUP=()
MC_MODEL_ID=()
MC_MODEL_LABEL=()
MC_MODEL_IS_DEFAULT=()
MC_PICK_ID=()
MC_PICK_LABEL=()

#: 行协议版本（对齐框架侧 `LINE_PROTOCOL_VERSION`）；不认识 ⇒ 当「调不到」，不瞎猜
MC_PROTOCOL="1"
#: 「手动输入」**永远是菜单里的一行选项**（不是兜底提示）—— 名单不穷尽（新模型 / 私有部署）
MC_MANUAL_NO=0
MC_MANUAL_LABEL="手动输入"

model_catalog_probe() {
  MC_STATUS=""; MC_REASON=""; MC_EMPTY=""; MC_RAW=""
  MC_DEFAULT=""; MC_DEFAULT_SOURCE=""; MC_PMENU_DEFAULT=""; MC_PMENU_SOURCE=""
  MC_GROUP_ID=(); MC_GROUP_LABEL=(); MC_GROUP_DEFAULT=(); MC_GROUP_SOURCE=()
  MC_MODEL_GROUP=(); MC_MODEL_ID=(); MC_MODEL_LABEL=(); MC_MODEL_IS_DEFAULT=()

  local py="" probe_venv="${INSTALL_DIR:-$DEFAULT_INSTALL_DIR}/.venv/bin/python"
  if [ -x "$probe_venv" ]; then py="$probe_venv"
  elif [ -x "$SCRIPT_REPO/.venv/bin/python" ]; then py="$SCRIPT_REPO/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then py="python3"; fi
  if [ -z "$py" ]; then
    MC_STATUS="unreadable"
    MC_REASON="找不到可用解释器（落点与检出都没有 .venv/bin/python，PATH 上也没有 python3）"
    return 2
  fi

  # stdout 与 stderr **一起收**：认得住前缀的行才算协议，其余（含解释器崩掉的 traceback）
  # 留着当「调不到」的**原因** —— 原因绝不吞掉。
  MC_RAW="$(PYTHONPATH="$SCRIPT_REPO/src${PYTHONPATH:+:$PYTHONPATH}" "$py" \
      -m shepherd.providers.model_catalog --lines --home "$SHEPHERD_HOME" 2>&1)"
  model_catalog_parse "$MC_RAW"
}

# 解析行协议 ⇒ 上面的全局变量。协议**没到**（解释器崩 / 打不开）⇒ status=unreadable + 原因。
# 字段一律 `键=值`（见框架侧 `render_lines`）—— **不用位置字段**：shell 的 `read` 一旦把
# 制表符放进 `IFS`，制表符就按空白分隔符处理，空字段会把后面每个字段整体错位。
model_catalog_parse() {
  local raw="$1" line="" kind="" value="" last=""
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    kind="${line%%$'\t'*}"
    value="${line#*$'\t'}"
    case "$kind" in
      protocol)
        if [ "$value" != "$MC_PROTOCOL" ]; then
          MC_STATUS="unreadable"
          MC_REASON="名单行协议版本不认识：$value（本安装器认 $MC_PROTOCOL）"
          return 2
        fi
        ;;
      status)  MC_STATUS="$value" ;;
      reason)  MC_REASON="$value" ;;
      empty)   MC_EMPTY="$value" ;;
      default)
        mc_kv_scan "$line"
        MC_DEFAULT="$KV_model"; MC_DEFAULT_SOURCE="$KV_source"
        ;;
      provider_menu_default)
        mc_kv_scan "$line"
        MC_PMENU_DEFAULT="$KV_id"; MC_PMENU_SOURCE="$KV_source"
        ;;
      group)
        mc_kv_scan "$line"
        MC_GROUP_ID+=("$KV_id"); MC_GROUP_LABEL+=("${KV_label:-$KV_id}")
        MC_GROUP_DEFAULT+=("$KV_default"); MC_GROUP_SOURCE+=("$KV_default_source")
        ;;
      model)
        mc_kv_scan "$line"
        MC_MODEL_GROUP+=("$KV_group"); MC_MODEL_ID+=("$KV_id")
        MC_MODEL_LABEL+=("${KV_label:-$KV_id}"); MC_MODEL_IS_DEFAULT+=("$KV_is_default")
        ;;
      *) [ -n "$line" ] && last="$line" ;;   # 非协议行（含 traceback）⇒ 只用来兜底报原因
    esac
  done <<<"$raw"

  if [ -z "$MC_STATUS" ]; then
    # 协议没到：原因取输出里**最后一条非协议行**（解释器 traceback 的末行最有用）
    MC_STATUS="unreadable"
    MC_REASON="框架没给出名单：${last:-没有任何输出}"
    return 2
  fi
  if [ "$MC_STATUS" != ok ] && [ -z "$MC_REASON" ]; then
    MC_REASON="框架未说明原因"
  fi
  return 0
}

# 键值对扫描：把一行协议里的 `键=值` 填进 `KV_<键>`（每次先清空）。
# 只按**制表符**切字段（值里的空格是值的一部分，不许被拆开）。
KV_id=""; KV_label=""; KV_hint=""; KV_default=""; KV_default_source=""
KV_model=""; KV_source=""; KV_group=""; KV_is_default=""; KV_recommended=""; KV_origin=""
mc_kv_scan() {
  local fv="" parts=()
  KV_id=""; KV_label=""; KV_hint=""; KV_default=""; KV_default_source=""
  KV_model=""; KV_source=""; KV_group=""; KV_is_default=""; KV_recommended=""; KV_origin=""
  IFS=$'\t' read -r -a parts <<<"$1"
  for fv in "${parts[@]}"; do
    case "$fv" in
      id=*)             KV_id="${fv#id=}" ;;
      label=*)          KV_label="${fv#label=}" ;;
      hint=*)           KV_hint="${fv#hint=}" ;;
      default=*)        KV_default="${fv#default=}" ;;
      default_source=*) KV_default_source="${fv#default_source=}" ;;
      model=*)          KV_model="${fv#model=}" ;;
      source=*)         KV_source="${fv#source=}" ;;
      group=*)          KV_group="${fv#group=}" ;;
      is_default=*)     KV_is_default="${fv#is_default=}" ;;
      recommended=*)    KV_recommended="${fv#recommended=}" ;;
      origin=*)         KV_origin="${fv#origin=}" ;;
    esac
  done
}

# 只把**有候选的分组**放进菜单（空组选进去也没模型可挑）
model_catalog_pickable() {
  local i=0 j=0 gid="" count=0
  MC_PICK_ID=(); MC_PICK_LABEL=()
  for ((i = 0; i < ${#MC_GROUP_ID[@]}; i++)); do
    gid="${MC_GROUP_ID[$i]}"
    count=0
    for ((j = 0; j < ${#MC_MODEL_ID[@]}; j++)); do
      [ "${MC_MODEL_GROUP[$j]}" = "$gid" ] && count=$((count + 1))
    done
    [ "$count" -gt 0 ] || continue
    MC_PICK_ID+=("$gid")
    MC_PICK_LABEL+=("${MC_GROUP_LABEL[$i]}")
  done
}

mc_group_label() {
  local i=0
  for ((i = 0; i < ${#MC_PICK_ID[@]}; i++)); do
    if [ "${MC_PICK_ID[$i]}" = "$1" ]; then printf '%s' "${MC_PICK_LABEL[$i]}"; return 0; fi
  done
  printf '%s' "$1"
}

# 展示用标记与取值分离：`（默认 · …）` 只**展示**，落进 `MODEL` 的必须是**纯模型名**
# （Hermes 的 `strip_recommended()` 同义 —— 标记不污染取值）
mc_unmark() {
  local s="$1"
  s="${s%%（默认*}"
  s="${s%%(Recommended)*}"
  s="${s%%(recommended)*}"
  printf '%s' "${s%"${s##*[![:space:]]}"}"
}

mc_is_number() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }

# 编号归一：只收「纯数字」或菜单上照抄的「数字)」；其余一律当**文本答案**（不修剪）
mc_number_of() {
  local s="$1"
  if mc_is_number "$s"; then printf '%s' "$s"; return 0; fi
  case "$s" in
    *')')
      s="${s%)}"
      if mc_is_number "$s"; then printf '%s' "$s"; return 0; fi
      ;;
  esac
  return 1
}

# 忽略大小写的等值（候选 id / 展示名都可能被照抄）
mc_ci_eq() { [ "${1,,}" = "${2,,}" ]; }

# 默认项的**来源**标注 —— 与「你自己手输的」区分（取值就是框架给的 `default_source`）
mc_source_mark() {
  case "${1:-}" in
    model.default) printf '你的偏好' ;;
    catalog)       printf '框架推荐' ;;
    *)             printf '%s' "${1:-}" ;;
  esac
}

# 菜单渲染：**按数量自适应** —— 1–3 行平铺一行；4 行以上逐行列表（Hermes 取向）。
# 参数 = 「编号<TAB>显示文本」若干；「手动输入」那一行也计入行数。
# 提示一律走 stderr（stdout 只留给取值）。
mc_render_menu() {
  local title="$1"; shift
  local rows=("$@") row="" no="" text="" line=""
  if [ "${#rows[@]}" -le 3 ]; then
    for row in "${rows[@]}"; do
      no="${row%%$'\t'*}"; text="${row#*$'\t'}"
      line="${line}${line:+   }${no}) ${text}"
    done
    printf '   %s：%s\n' "$title" "$line" >&2
  else
    printf '   %s：\n' "$title" >&2
    for row in "${rows[@]}"; do
      no="${row%%$'\t'*}"; text="${row#*$'\t'}"
      printf '     %s) %s\n' "$no" "$text" >&2
    done
  fi
}

# 问 2 · 模型 —— **两级选项菜单**（先提供商、再该提供商下的模型）。stdout = 落盘用的
# **纯模型名**（无标记）；菜单与提示走 stderr。返回 2 = 用法错误（编号越界）。
# 每一级都收三种输入：**编号**（选那一项）/ **直接打字**（自由答案）/ `0` **手动输入**
# （切成自由文本输入 —— 不另开一问）；回车 = 该级默认项。
# 三种结果都分流得开：候选 / 框架明确说没有 / **调不到**（带原因）。
mc_ask_model() {
  local reply="" answer="" number="" found=0 i=0 no=0 def_no="" npick=0
  local rows=() ids=() labels=() gid="" gsrc="" gmark=""

  model_catalog_probe || true

  if [ "$MC_STATUS" != ok ]; then
    printf '⚠️  框架**调不到**模型候选名单：%s\n' "${MC_REASON:-未说明原因}" >&2
    printf '    （这是「调不到」，不是「框架说没有候选」；下面退回手输，不替你猜）\n' >&2
    ask '  模型名（框架未声明候选，请手输）' ''
    return 0
  fi
  if [ "$MC_EMPTY" = 1 ]; then
    printf 'ℹ️  框架名单里**没有候选**（框架明确说没有 —— 与「调不到」不同）。\n' >&2
    ask '  模型名（框架未声明候选，请手输）' ''
    return 0
  fi

  model_catalog_pickable
  npick="${#MC_PICK_ID[@]}"

  # ── 一级：提供商（候选 = 名单里的分组，带 label）──
  gmark="$(mc_source_mark "$MC_PMENU_SOURCE")"
  for ((i = 0; i < npick; i++)); do
    no=$((i + 1))
    if [ -n "$MC_PMENU_SOURCE" ] && [ "${MC_PICK_ID[$i]}" = "$MC_PMENU_DEFAULT" ]; then
      def_no="$no"
      rows+=("$no"$'\t'"${MC_PICK_LABEL[$i]}（默认 · $gmark）")
    else
      rows+=("$no"$'\t'"${MC_PICK_LABEL[$i]}")
    fi
  done
  rows+=("$MC_MANUAL_NO"$'\t'"$MC_MANUAL_LABEL")
  mc_render_menu "提供商" "${rows[@]}"
  reply="$(ask '  选择提供商（编号 / 直接手输模型名）' "$def_no")"
  answer="$(mc_unmark "$reply")"
  number="$(mc_number_of "$answer")"

  if [ -z "$reply" ]; then
    # 一级没有默认项 ⇒ 回车 = 手输（不替你猜）
    printf '   （名单里没有默认提供商 ⇒ 请手输模型名）\n' >&2
    ask '  模型名（手动输入）' ''
    return 0
  fi
  if [ -n "$number" ]; then
    if [ "$number" = "$MC_MANUAL_NO" ]; then
      ask '  模型名（手动输入）' ''
      return 0
    fi
    if [ "$number" -ge 1 ] && [ "$number" -le "$npick" ]; then
      gid="${MC_PICK_ID[$((number - 1))]}"
    else
      printf '⛔ 提供商只能选 1-%s（或 %s = 手动输入），收到: %s\n' \
        "$npick" "$MC_MANUAL_NO" "$reply" >&2
      return 2
    fi
  else
    # 打字：先按**提供商**认（id / 展示名）⇒ 进二级；认不出 ⇒ 当作**模型名**直接采用
    # （「没有该提供商」与「手输」是同一出口 —— 不崩、不造假默认）
    found=0
    for ((i = 0; i < npick; i++)); do
      if [ "${MC_PICK_ID[$i]}" = "$answer" ] || [ "${MC_PICK_LABEL[$i]}" = "$answer" ] \
        || mc_ci_eq "${MC_PICK_ID[$i]}" "$answer" || mc_ci_eq "${MC_PICK_LABEL[$i]}" "$answer"; then
        gid="${MC_PICK_ID[$i]}"; found=1; break
      fi
    done
    if [ "$found" -eq 0 ]; then printf '%s' "$answer"; return 0; fi
  fi

  # ── 二级：该提供商下的模型 ──
  rows=(); ids=(); labels=(); no=0; def_no=""; gsrc=""
  for ((i = 0; i < ${#MC_GROUP_ID[@]}; i++)); do
    [ "${MC_GROUP_ID[$i]}" = "$gid" ] && gsrc="${MC_GROUP_SOURCE[$i]}"
  done
  gmark="$(mc_source_mark "$gsrc")"
  for ((i = 0; i < ${#MC_MODEL_ID[@]}; i++)); do
    [ "${MC_MODEL_GROUP[$i]}" = "$gid" ] || continue
    no=$((no + 1))
    ids+=("${MC_MODEL_ID[$i]}")
    labels+=("${MC_MODEL_LABEL[$i]}")
    if [ "${MC_MODEL_IS_DEFAULT[$i]}" = 1 ]; then
      def_no="$no"
      rows+=("$no"$'\t'"${MC_MODEL_ID[$i]}（默认 · $gmark）")
    else
      rows+=("$no"$'\t'"${MC_MODEL_ID[$i]}")
    fi
  done
  rows+=("$MC_MANUAL_NO"$'\t'"$MC_MANUAL_LABEL")
  mc_render_menu "$(mc_group_label "$gid") 下的模型" "${rows[@]}"
  reply="$(ask '  选择模型（编号 / 直接手输）' "$def_no")"
  answer="$(mc_unmark "$reply")"
  number="$(mc_number_of "$answer")"

  if [ -z "$reply" ]; then
    # 该组无默认项 ⇒ 空模型名交回调用方（按现状收口：不造假默认，明确报错）
    printf '%s' "$answer"
    return 0
  fi
  if [ -n "$number" ]; then
    if [ "$number" = "$MC_MANUAL_NO" ]; then
      ask '  模型名（手动输入）' ''
      return 0
    fi
    if [ "$number" -ge 1 ] && [ "$number" -le "$no" ]; then
      printf '%s' "${ids[$((number - 1))]}"
      return 0
    fi
    printf '⛔ 模型只能选 1-%s（或 %s = 手动输入），收到: %s\n' "$no" "$MC_MANUAL_NO" "$reply" >&2
    return 2
  fi
  # 打字：先认**候选**（id / 展示名）⇒ 落到纯模型名；认不出 ⇒ 原样采用（自由答案）
  for ((i = 0; i < no; i++)); do
    if mc_ci_eq "${ids[$i]}" "$answer" || mc_ci_eq "${labels[$i]}" "$answer"; then
      printf '%s' "${ids[$i]}"
      return 0
    fi
  done
  printf '%s' "$answer"
  return 0
}

# 问 1 · 身份 + 问 2 · 模型 —— **晚期**两问（`config` 之后、`profile` 之前）。
# 位置的理由见本段开头：候选模型要向**装好的解释器**（落点 venv）问才读得到。
# 与早期那一问共用机制三件、共用同一条 fd 3 缝；问的内容与旧版逐字相同。
wizard_ask_identity_and_model() {
  local pick="" id="" name="" identity_desc="" mrc=0
  sayf '\n🧭 继续向导 · 身份与模型（回车 = 用默认值；本向导**不收集任何凭据值**）\n' \
       '\n🧭 Continue wizard · identity and model (Enter = accept defaults; this wizard never collects credentials)\n'

  # 问 1 · 身份（默认 = 框架默认身份，与 Python 单一真源同源）
  if lang_is_en; then
    printf '   1) Default administrator · %s (platform-admin) [default]\n' "$FRAMEWORK_DEFAULT_NAME" >&2
    printf '   2) Regular instance (identity is specific to this deployment)\n' >&2
  else
    printf '   1) 默认管理员 · %s（platform-admin）【默认】\n' "$FRAMEWORK_DEFAULT_NAME" >&2
    printf '   2) 普通实例（身份是这台部署特有的）\n' >&2
  fi
  pick="$(ask "$(lang_is_en && printf 'Identity 1/2' || printf '身份 1/2')" '1')"
  case "$pick" in
    1)
      ADMIN=1                       # PROFILE 留给「身份默认值」块填框架默认身份
      ;;
    2)
      ADMIN=0
      id="$(ask "$(lang_is_en && printf '  Instance id (lowercase letter first; lowercase letters/digits/hyphens only)' || printf '  实例 id（小写字母起头，只含小写字母/数字/连字符）')" '')"
      case "$id" in
        [a-z]*) ;;
        *) sayf '⛔ 实例 id 非法: %s（须以小写字母起头）\n' '⛔ Invalid instance id: %s (must start with a lowercase letter)\n' "$id" >&2; return 2 ;;
      esac
      case "$id" in
        *[!a-z0-9-]*) sayf '⛔ 实例 id 非法: %s（只允许小写字母/数字/连字符）\n' '⛔ Invalid instance id: %s (only lowercase letters/digits/hyphens)\n' "$id" >&2; return 2 ;;
      esac
      PROFILE="$id"
      name="$(ask "$(lang_is_en && printf '  Display name' || printf '  显示名')" "$id")"
      NAME="$name"
      ;;
    *)
      sayf '⛔ 身份只能选 1 或 2（收到: %s）\n' '⛔ Identity must be 1 or 2 (got: %s)\n' "$pick" >&2
      return 2
      ;;
  esac

  # 问 2 · 模型 —— **两级选项菜单**：先问提供商，再问该提供商下的模型。
  #   内容来自框架侧预设名单（`model_catalog.py --lines`，bash 里零模型名）；每一级都
  #   支持「编号选 / 直接打字 / 手动输入（0 = 永远在的那一行）」；回车 = 该级默认项。
  #   🔴「调不到」≠「没有」：框架读不到 ⇒ 提示带**原因**；框架说没有 ⇒ 另一句 ——
  #   两种都退回**纯手输 + 原提示语**（不崩、不造假默认）。细节见 `mc_ask_model`。
  if [ -z "$MODEL" ]; then
    MODEL="$(mc_ask_model)" || mrc=$?
    if [ "$mrc" -ne 0 ]; then return "$mrc"; fi
    if [ -z "$MODEL" ]; then
      sayf '⛔ 模型名不能为空：框架无模型默认值，安装器**不替你猜**（用法错误 exit 2）。\n' '⛔ Model name must not be empty: the framework has no default, and this installer will not guess (usage error, exit 2).\n' >&2
      return 2
    fi
  fi

  if [ "$ADMIN" -eq 1 ]; then
    identity_desc="platform-admin（$FRAMEWORK_DEFAULT_PROFILE / $FRAMEWORK_DEFAULT_NAME）"
  else
    identity_desc="$PROFILE"
  fi
  # 结果行**只报这两问**：安装目录早在九阶段之前问过、也早报过 ——
  # 「问几个就报几个」，不出现「只问了两个却报三个」。
  sayf '🧭 向导结果（身份 / 模型）：身份=%s · 模型=%s\n' '🧭 Wizard result (identity / model): identity=%s · model=%s\n' "$identity_desc" "$MODEL"
}

# ── 1 prerequisites ───────────────────────────────────────────────────
stage_prerequisites() {
  local -a missing=() degraded=()
  command -v git >/dev/null 2>&1 || missing+=("$(bi 'git（必需）' 'git (required)')")
  # 自取工具链（uv + Python）让「本机有没有 python3」不再决定成败：它只在**自取与
  # 兜底都不可得**时才升级为必需项（见下）。有则如实报版本，低于 3.11 也只是提醒。
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null \
      || degraded+=("$(bi "系统 python3 $(python3 -V 2>&1) 低于 3.11 —— 将自取 Python $PY_PIN_VERSION（不影响安装）" "system python3 $(python3 -V 2>&1) is below 3.11; fetching Python $PY_PIN_VERSION instead (install is unaffected)")")
  else
    degraded+=("$(bi "无系统 python3 —— 将自取 Python $PY_PIN_VERSION（uv 托管，免 sudo）" "no system python3; fetching Python $PY_PIN_VERSION (uv-managed, no sudo)")")
  fi
  command -v systemctl >/dev/null 2>&1 || degraded+=("$(bi 'systemctl —— 无用户级 systemd：服务不会常驻，其余可用' 'systemctl — no user-level systemd: the service will not persist; everything else still works')")
  command -v loginctl >/dev/null 2>&1 || degraded+=("$(bi 'loginctl —— 无法检查 linger' 'loginctl — cannot check linger')")
  # uv 的三档：① 本机已有 ⇒ 复用；② 没有但**能自取** ⇒ 安装时自取 pinned 产物；
  # ③ 不能自取 ⇒ 看兜底 python3 -m venv（依赖 ensurepip）。只有 ②③ 都不成立时
  # 「建 venv」才真的无路可走 ⇒ 那一刻它升级为**必需项**（第 1 步即停），并给两条
  # 可复制命令 —— 而不是报一条「将回退 python3 -m venv + pip」（回退路径同样不存在时
  # 那会把用户引向一条不存在的路，实测现场）。
  # 判定与 doctor 的 A5/A6 **共用同一函数**（uv_self_fetch_available / venv_ensurepip_ok），
  # 修复文案也同源（venv_fix_hint）：两处口径不许漂移。
  if ! command -v uv >/dev/null 2>&1; then
    if uv_self_fetch_available; then
      degraded+=("$(bi "无 uv —— 安装时将自取 uv $UV_PIN_VERSION（免 sudo · SHA256 校验）" "no uv; the installer will fetch uv $UV_PIN_VERSION (no sudo; SHA256 verified)")")
    elif venv_ensurepip_ok; then
      degraded+=("$(bi '无 uv 且不能自取 —— 将回退 python3 -m venv + pip' 'no uv and cannot fetch it; falling back to python3 -m venv + pip')")
    else
      missing+=("$(bi "建 venv 的能力 —— 无 uv、无法自取（平台无对应产物 / 无 curl 或 wget）、且缺 ensurepip（python3-venv 未装）⇒ 第 3 步建 venv 必失败。修复: $(venv_fix_hint)" "venv support — no uv, cannot fetch it (no artifact for this platform / no curl or wget), and ensurepip is missing (python3-venv not installed) => stage 3 will fail. Fix: $(venv_fix_hint)")")
    fi
  fi

  # 一次列全（对齐仓库校验器「全量收集、一次性展示」的既有取向），不是首错即停
  if [ "${#missing[@]}" -gt 0 ]; then
    say '⛔ 缺少必需前提（一次列全）：' '⛔ Missing required prerequisites (all listed):' >&2
    local m; for m in "${missing[@]}"; do printf '   - %s\n' "$m" >&2; done
    return 1
  fi
  if [ "${#degraded[@]}" -gt 0 ]; then
    say '⚠️  降级项（不阻断安装）：' '⚠️  Degraded items (do not block installation):'
    local d; for d in "${degraded[@]}"; do printf '   - %s\n' "$d"; done
  fi
  # 内置运行时：**只看有没有候选来源**（不下载、不校验 —— 阶段 1 只读）
  if bundle_platform_ok && bundle_resolve >/dev/null 2>&1; then
    sayf '   ℹ️  内置运行时：用 %s（%s）⇒ 解释器与依赖都不联网\n' \
      '   ℹ️  Bundled runtime: %s (%s) => interpreter and dependencies need no network\n' \
      "$BUNDLE_FILE" "$BUNDLE_FROM"
  else
    say '   ⚠️  没有可用的内置运行时 bundle ⇒ 第 3/4 步会回落到联网下载（慢且怕断网）' \
      '   ⚠️  No usable bundled runtime => stages 3/4 fall back to network downloads (slow; network-dependent)'
    say '      自建产物：bash scripts/bundle/build.sh（或 --bundle <产物> 指定现成的）' \
      '      Build one: bash scripts/bundle/build.sh (or pass --bundle <artifact>)'
  fi

  # 需要 sudo 的项**显式提示**，不在脚本里静默提权
  if command -v loginctl >/dev/null 2>&1; then
    local linger
    linger="$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || true)"
    if [ "$linger" != "yes" ]; then
      say '   ⚠️  linger 未开：注销后用户级服务会随之停止。需要时自行执行（本脚本不静默提权）：' \
        '   ⚠️  linger is disabled: the user service stops at logout. Run this yourself if needed (the script never escalates silently):'
      printf '        sudo loginctl enable-linger %s\n' "$(id -un)"
    fi
  fi
  say '   ✅ 前提检查通过（git；uv 与 Python 由安装器自取或复用本机）' \
    '   ✅ Prerequisite check passed (git; uv and Python are fetched or reused by the installer)'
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
  if lang_is_en; then
    printf '⛔ No repository source: pass --repo-url or set SHEPHERD_REPO_URL (this script is not inside a git checkout)\n' >&2
  else
    printf '⛔ 未指定仓库来源：请用 --repo-url 或设 SHEPHERD_REPO_URL（本脚本不在 git 检出内）\n' >&2
  fi
  return 1
}

stage_repository() {
  local _head="" _br="" _up=""
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "取代码到 $INSTALL_DIR（已存在则复用，不重新 clone）" \
      "check out the repository into $INSTALL_DIR (reuse an existing checkout; do not re-clone)"
    return 0
  fi
  if [ -e "$INSTALL_DIR" ]; then
    if [ ! -d "$INSTALL_DIR/.git" ]; then
      sayf '⛔ %s 已存在且不是 git 检出 —— 拒绝覆盖（换个 --dir，或自行处理该目录）\n' \
        '⛔ %s exists but is not a git checkout — refusing to overwrite (use another --dir or handle that directory yourself)\n' \
        "$INSTALL_DIR" >&2
      return 1
    fi
    _head="$(git -C "$INSTALL_DIR" rev-parse --short HEAD 2>/dev/null || true)"
    _br="$(git -C "$INSTALL_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    if [ -n "$_br" ] && [ "$_br" != "HEAD" ]; then
      _up="$(git -C "$INSTALL_DIR" rev-parse --short "origin/$_br" 2>/dev/null || true)"
    fi
    sayf '   ℹ️  复用既有检出（不重新 clone、不动任何本地改动）: %s @ %s\n' \
      '   ℹ️  Reusing the existing checkout (no re-clone, no local changes touched): %s @ %s\n' \
      "$INSTALL_DIR" "${_head:-?}"
    if [ -n "$_up" ] && [ -n "$_head" ] && [ "$_head" != "$_up" ]; then
      sayf '   ⚠️  检出仍是 %s，已知 origin/%s 是 %s（本次未快进）\n' \
        '   ⚠️  Checkout is still %s; origin/%s is %s (not fast-forwarded this run)\n' \
        "$_head" "$_br" "$_up"
    fi
    if [ -n "$COMMIT" ]; then
      if ! git -C "$INSTALL_DIR" cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
        run "取回目标提交（网络类，最多重试 3 次）" retry 3 git -C "$INSTALL_DIR" fetch --quiet origin || true
      fi
      if ! git -C "$INSTALL_DIR" cat-file -e "${COMMIT}^{commit}" 2>/dev/null; then
        sayf '⛔ --commit %s 在既有检出里不存在且取不回来 —— 明确停下（不猜、不退回 HEAD）\n' \
          '⛔ --commit %s is absent from the existing checkout and cannot be fetched — stopping (no guessing, no fallback to HEAD)\n' \
          "$COMMIT" >&2
        return 1
      fi
      if [ "$(git -C "$INSTALL_DIR" rev-parse HEAD)" != "$(git -C "$INSTALL_DIR" rev-parse "${COMMIT}^{commit}")" ]; then
        say '   ⚠️  既有检出 HEAD 与 --commit 不一致；**不切换**（切换可能丢你的改动），请自行处理' \
          '   ⚠️  The existing checkout HEAD does not match --commit; NOT switching (switching may lose your changes) — handle it yourself'
      fi
    fi
    return 0
  fi

  local url
  url="$(resolve_repo_url)" || return 1
  sayf '   ℹ️  从 %s 取代码 → %s\n' '   ℹ️  Fetching code from %s -> %s\n' "$url" "$INSTALL_DIR"
  mkdir -p "$(dirname -- "$INSTALL_DIR")"
  # 三类失败分开报：这一条是「仓库拉取失败」（区别于「自取工具链失败」「依赖安装失败」）
  run "git clone" retry 3 git clone --quiet "$url" "$INSTALL_DIR" || {
    sayf '⛔ 仓库拉取失败：%s 取不下来（网络不可达 / 地址错误 / 无权限）\n' \
      '⛔ Repository fetch failed: cannot fetch %s (network unreachable / bad URL / no permission)\n' \
      "$url" >&2
    return 1
  }
  if [ -n "$COMMIT" ]; then
    # 只对**本次新建的检出**做版本锁定；既有工作区一律不切换
    run "锁定提交 $COMMIT" git -C "$INSTALL_DIR" checkout --detach "$COMMIT" || return 1
  fi
}

# ── 3 venv ────────────────────────────────────────────────────────────
# 三条路（与 doctor A6 / 第 1 步前提检查同源）：
#   ① **内置运行时 bundle**（发布产物自带 Python 3.14.7 + uv 0.12.3 + uv cache）⇒ uv venv，
#      零网络；这是**默认**路径（设计 §5）
#   ② 本机已有 uv（ensure_uv 会复用）⇒ 自取 / 挑选 Python $PY_PIN_VERSION（联网；精确补丁号，
#      取不到就硬失败 —— 与 bundle 版本必须一致）
#   ③ 兜底 python3 -m venv（依赖 ensurepip；仅当 uv 完全不可得）
# ① 的产物**不合格**时（20/21/22）**不回落**：回落会把产物问题掩盖成「装上了但版本不对」。
stage_venv() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "在 $VENV 建解释器（内置运行时 bundle 优先；四级来源都没有才回落到联网自取 Python $PY_PIN_VERSION）" \
      "create the interpreter at $VENV (prefer the bundled runtime; fall back to downloading Python $PY_PIN_VERSION only when no source is available)"
    return 0
  fi
  if [ -x "$VENV_PY" ]; then
    sayf '   ℹ️  复用既有解释器: %s\n' '   ℹ️  Reusing the existing interpreter: %s\n' "$VENV_PY"
    return 0
  fi
  # ① 内置运行时
  bundle_prepare
  local _brc=$?
  if [ "$_brc" -eq 0 ]; then
    UV_CMD="$BUNDLE_UV"
    PY_PATH="$BUNDLE_PY"
    run "uv venv（内置解释器 Python $PY_PIN_VERSION）" \
      env UV_CACHE_DIR="$BUNDLE_CACHE" "$UV_CMD" venv --python "$PY_PATH" "$VENV" || {
      bundle_cleanup
      return 1
    }
    bundle_cleanup
    write_install_json
    return 0
  fi
  if [ "$_brc" -ne 1 ]; then
    bundle_cleanup
    say '   （不回落：产物已找到但不合格，回落只会把问题藏起来）' \
      '   (No fallback: the artifact exists but is invalid; falling back would hide the problem)' >&2
    return "$_brc"
  fi
  # ②③ 回落 = 联网。这一行是**告警**，不是细节：用户要知道「这次装了还是要联网」。
  say '   ⚠️  回落到联网下载（没有可用的内置运行时 bundle）：解释器与依赖都要联网取' \
    '   ⚠️  Falling back to network downloads (no usable bundled runtime): both interpreter and dependencies need the network'
  if ensure_uv; then
    bootstrap_python || return 1
    run_in_dir "$INSTALL_DIR" "uv venv（Python $PY_PIN_VERSION）" "$UV_CMD" venv --python "$PY_PATH" "$VENV" || return 1
    return 0
  fi
  # 兜底路径依赖 ensurepip（Debian/Ubuntu 拆在 python3-venv 包里）。Python 的报错
  # 是**英文原文**（要用户自己看懂「哪一条 apt」）；原样保留它，但**追加一行**
  # 可复制的修复指引 —— 与 doctor 的 A6 同源（venv_fix_hint，措辞/包名只此一份）。
  if ! run "python3 -m venv" python3 -m venv "$VENV"; then
    sayf '   ➜ 修复: %s\n' '   ➜ Fix: %s\n' "$(venv_fix_hint)" >&2
    return 1
  fi
}

# 从 install.json 认出**已装好的**内置运行时（幂等重跑：第 3 步早退时也要认出它，
# 否则第 4 步会退回联网的 uv sync）。
bundle_adopt_install_marker() {
  local _f="$SHEPHERD_HOME/install.json" _rt=""
  [ -f "$_f" ] || return 1
  _rt="$(awk -F'"' '/"runtime"/ { print $4; exit }' "$_f" 2>/dev/null)"
  [ "$_rt" = "bundled" ] || return 1
  BUNDLE_PY="$(json_obj_str "$_f" python path)"
  BUNDLE_UV="$(json_obj_str "$_f" uv path)"
  BUNDLE_CACHE="$(awk -F'"' '/"uv_cache"/ { print $4; exit }' "$_f" 2>/dev/null)"
  BUNDLE_REQ_LOCK="$(awk -F'"' '/"requirements"/ { print $4; exit }' "$_f" 2>/dev/null)"
  BUNDLE_DIGEST="$(json_obj_str "$_f" bundle sha256)"
  # 依赖安装（第 4 步）要靠 $UV_CMD —— 幂等重跑时第 3 步早退，没人给过它
  [ -x "$BUNDLE_UV" ] && UV_CMD="$BUNDLE_UV"
  BUNDLE_USED=1
  return 0
}

# ── 4 python-deps ─────────────────────────────────────────────────────
stage_python_deps() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "按锁文件装依赖，并 editable 装本仓库" \
      "install dependencies from the lockfile and install this repository in editable mode"
    return 0
  fi
  # 幂等重跑（venv 已存在 ⇒ 第 3 步早退）时仍要认出「内置运行时」这个身份
  if [ "$BUNDLE_USED" -eq 0 ]; then bundle_adopt_install_marker >/dev/null 2>&1 || true; fi
  if [ "$BUNDLE_USED" -eq 1 ]; then
    stage_python_deps_offline || return $?
  elif [ -f "$INSTALL_DIR/uv.lock" ] && ensure_uv; then
    # 用解析到的 uv（$UV_CMD，可能是自取到私有 store 的那一个）—— 不用 `command -v uv`
    # 判（自取落点不在 PATH 上，那样会误判成「无 uv」而走错路径）。
    run_in_dir "$INSTALL_DIR" "uv sync（按 uv.lock）" \
      env UV_PROJECT_ENVIRONMENT="$VENV" "$UV_CMD" sync --quiet || {
      sayf '⛔ 依赖安装失败：uv sync 未通过（日志: %s）\n' \
        '⛔ Dependency installation failed: uv sync did not pass (log: %s)\n' "$LOG" >&2
      return 1
    }
  else
    run "pip install -e ." "$VENV_PY" -m pip install --quiet --editable "$INSTALL_DIR" || {
      sayf '⛔ 依赖安装失败：pip install -e 未通过（日志: %s）\n' \
        '⛔ Dependency installation failed: pip install -e did not pass (log: %s)\n' "$LOG" >&2
      return 1
    }
  fi
  # 硬闸：解释器存在 ≠ 装得上本仓库（configuration.md §7.2 点名的静默失败形态）
  if ! "$VENV_PY" -c 'import shepherd' >/dev/null 2>&1; then
    sayf '⛔ 解释器里没有本仓库（import shepherd 失败）: %s\n' \
      '⛔ This repository is not importable in the interpreter (import shepherd failed): %s\n' "$VENV_PY" >&2
    return 1
  fi
  say '   ✅ 依赖装齐且本仓库可导入（editable）' \
    '   ✅ Dependencies installed and this repository is importable (editable)'
}

# 内置运行时的依赖安装：**全程 --offline**（uv 在 offline 下不发任何网络请求），
# 解析不到就**失败**（这是刻意选择：宁可失败也不悄悄下载 —— 设计 §11）。
stage_python_deps_offline() {
  local _lock="${BUNDLE_REQ_LOCK:-}"
  if [ -z "$_lock" ] || [ ! -f "$_lock" ]; then
    sayf '⛔ 离线解析失败：bundle 里没有锁定清单（requirements.lock.txt）—— 无网时无法确定依赖集（exit %s）\n' \
      '⛔ Offline resolution failed: the bundle has no lockfile (requirements.lock.txt) — cannot determine dependencies without a network (exit %s)\n' \
      "$EXIT_BUNDLE_OFFLINE" >&2
    say '   ➜ 修法：用 scripts/bundle/build.sh 重建 bundle（清单与 cache 一起产出）' \
      '   ➜ Fix: rebuild the bundle with scripts/bundle/build.sh (it produces the lockfile and cache together)' >&2
    return "$EXIT_BUNDLE_OFFLINE"
  fi
  if [ ! -d "$BUNDLE_CACHE" ]; then
    sayf '⛔ 离线解析失败：uv cache 不在实例目录下（%s）—— 无网时无从解析（exit %s）\n' \
      '⛔ Offline resolution failed: the uv cache is not under the instance directory (%s) — cannot resolve without a network (exit %s)\n' \
      "$BUNDLE_CACHE" "$EXIT_BUNDLE_OFFLINE" >&2
    say '   ➜ 修法：重装并带上 bundle（cache 随 bundle 分发），或重建 bundle 补上 uv-cache/' \
      '   ➜ Fix: reinstall with a bundle (the cache ships with it), or rebuild the bundle with uv-cache/' >&2
    return "$EXIT_BUNDLE_OFFLINE"
  fi
  run "uv pip install --offline（锁定清单 · 零网络）" \
    env UV_CACHE_DIR="$BUNDLE_CACHE" UV_OFFLINE=1 "$UV_CMD" pip install --offline \
    --python "$VENV_PY" -r "$_lock" || {
    sayf '⛔ 离线解析失败：uv cache 与锁定清单漂移（cache 缺条目 / 清单里有没预热的包）—— 刻意不静默联网（exit %s）\n' \
      '⛔ Offline resolution failed: the uv cache and lockfile drifted (cache entries missing / packages not pre-warmed) — deliberately not going online (exit %s)\n' \
      "$EXIT_BUNDLE_OFFLINE" >&2
    say '   ➜ 修法：用 scripts/bundle/build.sh 重建 bundle —— 它按同一份清单重新预热 cache' \
      '   ➜ Fix: rebuild the bundle with scripts/bundle/build.sh — it re-warms the cache from the same lockfile' >&2
    return "$EXIT_BUNDLE_OFFLINE"
  }
  # 幂等：本仓库**已** editable 装好且版本与检出一致 ⇒ 不重装。
  # 为什么必须跳过：`uv pip install -e` 每次都会把这个本地仓库重新打成 editable wheel 塞进
  # `uv-cache`（`.venv` 内容确实不变，但 `tools/uv-cache` 会被无谓改写）—— 而验收要的是
  # 「重复执行安装器**不改动**既有 tools / venv」的字节级不动。editable 的语义就是源码即装，
  # 源码变了也不需要重装；只有 pyproject 的**元数据**变了（版本 / 依赖 / 入口）才需要 ——
  # 依赖由上面的锁定清单覆盖，版本由这里比对。
  local _want_ver="" _have=""
  _want_ver="$(awk -F'"' '/^version[ ]*=/ { print $2; exit }' "$INSTALL_DIR/pyproject.toml" 2>/dev/null)"
  _have="$("$VENV_PY" - "$INSTALL_DIR" "$_want_ver" <<'PY' 2>/dev/null
import json, os, sys
from importlib.metadata import distribution, version
inst_dir, want = sys.argv[1], sys.argv[2]
try:
    got = version("shepherd")
    du = json.loads(distribution("shepherd").read_text("direct_url.json") or "{}")
except Exception:
    raise SystemExit(1)
url = os.path.realpath((du.get("url") or "").removeprefix("file://"))
if (want and got != want) or not du.get("dir_info", {}).get("editable") \
        or url != os.path.realpath(inst_dir):
    raise SystemExit(1)
print(got)
PY
)"
  if [ -n "$_have" ]; then
    sayf '   ℹ️  本仓库已 editable 装好（shepherd %s ← %s）⇒ 不重装（幂等）\n' \
      '   ℹ️  This repository is already installed editable (shepherd %s <- %s) => not reinstalling (idempotent)\n' \
      "$_have" "$INSTALL_DIR"
  else
    run "uv pip install --offline -e（本仓库 · editable · 零网络）" \
      env UV_CACHE_DIR="$BUNDLE_CACHE" UV_OFFLINE=1 "$UV_CMD" pip install --offline \
      --no-build-isolation --no-deps --python "$VENV_PY" -e "$INSTALL_DIR" || {
      sayf '⛔ 离线解析失败：本仓库的 editable 安装没过（构建后端不在 cache 里 / 平台缺编译工具）（exit %s）\n' \
        '⛔ Offline resolution failed: editable install of this repository did not pass (build backend absent from the cache / missing compiler toolchain) (exit %s)\n' \
        "$EXIT_BUNDLE_OFFLINE" >&2
      say '   ➜ 修法：确认 bundle 的 cache 里有 setuptools（锁定清单里那一行），或重建 bundle' \
        '   ➜ Fix: ensure setuptools is in the bundle cache (the lockfile line), or rebuild the bundle' >&2
      return "$EXIT_BUNDLE_OFFLINE"
    }
  fi
  sayf '   ✅ 依赖已离线装齐（UV_CACHE_DIR=%s）\n' \
    '   ✅ Dependencies installed offline (UV_CACHE_DIR=%s)\n' "$BUNDLE_CACHE"
  return 0
}

# ── 5 config ──────────────────────────────────────────────────────────
# env 骨架**齐全性**补齐 · 单一入口（新装与重装走同一段，避免两套逻辑）
# 为什么需要：重装时两份 env 只做「存在就跳过」⇒ 老实例的骨架停在生成那天，后来新增
# 的键（SHEPHERD_BASE_URL / SHEPHERD_API_STYLE / FEISHU_BASE_URL …）永远补不进来。
# 这里只**追加缺失的键**（追加到文件末尾的标记块），已有行一个字不动；
# 也**永不**让安装失败（判据是「骨架是否齐全」，不是「凭据是否填好」——后者是 enable 预检的事）。
env_skeleton_align() {
  local target="$1" out="" rc=0 line=""
  out="$("$VENV_PY" -m shepherd.deploy.env_skeleton check \
      --target "$target" --profile "${PROFILE:-}" \
      --shepherd-home "$SHEPHERD_HOME" --repair 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    sayf '   ⚠️  %s.env 骨架检查没跑起来（rc=%s）⇒ 跳过（不影响安装）\n' \
      '   ⚠️  %s.env skeleton check failed to run (rc=%s) => skipping (installation is unaffected)\n' "$target" "$rc"
    return 0
  fi
  while IFS= read -r line; do
    [ -n "$line" ] && printf '%s\n' "   $line"
  done <<<"$out"
  return 0
}

stage_config() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "建数据目录（权限 700）: $SHEPHERD_HOME/data" \
      "create the data directory (mode 700): $SHEPHERD_HOME/data"
    dry_skip "生成键名骨架（已存在则不覆盖）: $SHEPHERD_HOME/shared.env" \
      "generate the key-name skeleton (do not overwrite if present): $SHEPHERD_HOME/shared.env"
    [ -n "${HANDLE_SUFFIX_WANT:-}" ] && dry_skip "写 shared.yaml · agent.handle_suffix=${HANDLE_SUFFIX_WANT}（已存在则不覆盖，--force 才覆盖）" \
      "write shared.yaml · agent.handle_suffix=${HANDLE_SUFFIX_WANT} (do not overwrite if present; only --force overwrites)"
    [ -n "${INVITE_TOKEN:-}" ] && dry_skip "写 $SHEPHERD_HOME/agent-invite（0600 · 口令不回显；已存在则沿用）" \
      "write $SHEPHERD_HOME/agent-invite (0600; token never echoed; reuse if present)"
    return 0
  fi
  # 数据目录必须先存在：审批库 / 流程库（<SHEPHERD_HOME>/data/flow.db）在**首次启动**
  # 就要建库，而 SQLite **不会**创建父目录 ⇒ 缺这个目录时网关首次启动直接
  # `unable to open database file` + systemd 反复重启（全新机器上的实测形态）。
  # 权限 700：里面有 flow.db / memory.db / runtime.db（会话来痕与审计）。
  if ! mkdir -p "$SHEPHERD_HOME/data" || ! chmod 700 "$SHEPHERD_HOME/data"; then
    sayf '⛔ 无法创建数据目录（磁盘 / 权限）: %s/data\n' \
      '⛔ Cannot create the data directory (disk / permissions): %s/data\n' "$SHEPHERD_HOME" >&2
    sayf '   ➜ 修法：mkdir -p %s/data && chmod 700 %s/data\n' \
      '   ➜ Fix: mkdir -p %s/data && chmod 700 %s/data\n' "$SHEPHERD_HOME" "$SHEPHERD_HOME" >&2
    return 1
  fi
  # 身份物料（handle 后缀 · 注册口令）—— 问过就落，没问/没给就一个字节都不写。
  # 位置与数据目录同一处：`$SHEPHERD_HOME` 到这里才保证存在。
  identity_materials_apply || return 1
  local f="$SHEPHERD_HOME/shared.env"
  if [ -e "$f" ]; then
    sayf '   ℹ️  %s 已存在 ⇒ 不覆盖（幂等；值是你注入的，脚本永不碰）\n' \
      '   ℹ️  %s already exists => not overwriting (idempotent; the values are yours; the script never touches them)\n' "$f"
    env_skeleton_align shared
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
      printf '\n# 默认工作区（未设时按 workspace.mode 推导：team=团队根 / solo=按 profile）\n# SHEPHERD_WORKSPACE=\n'
    } >"$f"
  )
  chmod 600 "$f"
  sayf '   ✅ 已生成键名骨架（**无任何凭据值**）: %s（权限 600）\n' \
    '   ✅ Key-name skeleton generated (no credential values): %s (mode 600)\n' "$f"
  # 新装也走同一入口：骨架刚写完就体检一次（两套分支一套逻辑）
  env_skeleton_align shared
}

# ── 6 profile ─────────────────────────────────────────────────────────
stage_profile() {
  if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$SKIP_PROFILE" -eq 1 ]; then
      dry_skip "略过建身份（--skip-profile：只装框架）" \
        "skip identity creation (--skip-profile: framework only)"
    elif [ "$ADMIN" -eq 1 ]; then
      dry_skip "建身份 $PROFILE（已存在则不重建）+ 声明 role: platform-admin" \
        "create identity $PROFILE (do not rebuild if present) + declare role: platform-admin"
    else
      dry_skip "建身份 $PROFILE（已存在则不重建）" \
        "create identity $PROFILE (do not rebuild if present)"
    fi
    return 0
  fi
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    say '   ℹ️  --skip-profile：只装框架，不建身份' \
      '   ℹ️  --skip-profile: install the framework only; no identity'
    return 0
  fi
  local pdir="$SHEPHERD_HOME/profiles/$PROFILE"
  if [ -z "$MODEL" ]; then
    say '⛔ 建身份需要 --model（本脚本不替你猜模型名）' \
      '⛔ Creating an identity requires --model (the script does not guess a model name)' >&2
    return 1
  fi
  if [ -d "$pdir" ]; then
    sayf '   ℹ️  Profile 已存在 ⇒ 不重建: %s\n' \
      '   ℹ️  Profile already exists => not rebuilding: %s\n' "$PROFILE"
  else
    run "shepherd profile create $PROFILE" \
      "$VENV/bin/shepherd" profile create "$PROFILE" --name "$NAME" --model "$MODEL" \
      --gateway-mode standalone --base-dir "$SHEPHERD_HOME" || return 1
  fi
  # 实例级环境骨架（键名 only）+ 人格骨架 —— 已存在的**值**一律不覆盖（骨架齐全性补齐
  # 只追加缺失的键，见 env_skeleton_align）
  local pf="$pdir/profile.env"
  if [ ! -e "$pf" ]; then
    (
      umask 077
      {
        printf '# Shepherd 实例环境骨架 · per-profile env skeleton\n'
        printf '# 只列**键名**：值由部署侧注入（权限 600，不进仓库、不进日志）。\n\n'
        printf 'FEISHU_APP_ID=\nFEISHU_APP_SECRET=\n'
        printf '\n# 飞书域名（留空 = 官方 open.feishu.cn；Lark 国际版填 https://open.larksuite.com/open-apis）\n'
        printf 'FEISHU_BASE_URL=\n'
        printf '\n# 自定义模型端点（留空 = 用 provider 内置官方端点；填前缀，如 http://127.0.0.1:8000/v1）\n'
        printf 'SHEPHERD_BASE_URL=\n'
        printf '# 接口风格：anthropic | openai_chat | openai_responses（留空 = 按端点自动判断）\n'
        printf 'SHEPHERD_API_STYLE=\n'
      } >"$pf"
    )
    chmod 600 "$pf"
    sayf '   ✅ 已生成实例环境骨架: %s\n' '   ✅ Profile environment skeleton generated: %s\n' "$pf"
  fi
  # 骨架齐全性补齐（**新装与重装同一入口**）：只追加缺失的键，已有行不动。
  # 这里**再查一次 shared**：profile.yaml 现在才存在 ⇒ 自定义 `model.api_key_env`
  # （provider 注册表里没有的键名）此刻才判得出来（stage 5 时还判不出）。
  env_skeleton_align shared
  env_skeleton_align profile
  # 人格骨架：**只为操作者显式声明的普通身份**生成占位文件。框架默认管理员
  # （`$FRAMEWORK_DEFAULT_PROFILE` / 牧羊人）不生成 —— 它的人格由框架自己给，安装器
  # 不替它留占位；已有文件一律不删不改（幂等，尊重人工内容）。
  # 文件名走规范大写 `SOUL.md`（kernel 大写优先，见 gateway/core.py / tests/test_soul_case.py）；
  # 历史小写 `soul.md` 也算「已有」⇒ 跳过生成，免得并生第二份把人工内容顶掉。
  if [ "$PROFILE" != "$FRAMEWORK_DEFAULT_PROFILE" ] \
     && [ ! -e "$pdir/SOUL.md" ] && [ ! -e "$pdir/soul.md" ]; then
    local soul="$pdir/SOUL.md"
    {
      printf '# %s\n\n' "$NAME"
      if lang_is_en; then
        printf '> Persona skeleton · fill in as needed (generated by the installer; yours to maintain from now on).\n\n'
        printf -- '- Profile ID: %s\n' "$PROFILE"
        printf -- '- Role: to be filled in\n'
      else
        printf '> 人格骨架 · 按需补充（本文件由安装器生成，之后归你维护）。\n\n'
        printf -- '- 档案 ID：%s\n' "$PROFILE"
        printf -- '- 角色：待补充\n'
      fi
    } >"$soul"
    sayf '   ✅ 已生成人格骨架: %s\n' '   ✅ Persona skeleton generated: %s\n' "$soul"
  fi
  # 管理员角色（**只在 --admin 时**，只补不覆盖）：写 profile.yaml 顶层
  # `role: platform-admin`。已声明 role（含 skill-admin 等）⇒ 一个字不动 ——
  # 防一次误跑的 --admin 把人悄悄降级。不带 --admin 时**永不**触碰 role。
  if [ "$ADMIN" -eq 1 ]; then
    local role_out
    role_out="$("$VENV_PY" -m shepherd.deploy.profile_role ensure \
      --profile-yaml "$pdir/profile.yaml" --role platform-admin 2>&1)" || {
      sayf '⛔ 无法声明管理员角色: %s\n%s\n' \
        '⛔ Cannot declare the admin role: %s\n%s\n' "$pdir/profile.yaml" "$role_out" >&2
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
  # `--enable` **只属于**「装 unit 并启服务」的子命令（install / finalize）。
  # `mark` 只落完成标记（`--skip-profile` 的收尾走它），它的 argparse **不认** `--enable` ——
  # 无条件追加会让「前 8 阶段全绿、venv 建好、install.json 已写」的最后一步挂成
  # `unrecognized arguments: --enable`（看起来像装失败，其实只差一个完成标记）。
  case "$action" in
    install|finalize)
      if [ "$ENABLE" -eq 1 ]; then args+=(--enable); fi
      ;;
  esac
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

# ── enable 前置 · Real preflight（取代只看 shared.env 的旧凭据门）──────────────
# 旧门只判一件事（shared.env 里模型 key 有没有值），由此产生三种**假结论**：
#   · key 只在 profile.env（systemd 两个 EnvironmentFile 都加载）⇒ 被误判「没 key」；
#   · key 齐但**飞书凭据缺** ⇒ 照 enable，网关随即
#     `FileNotFoundError: feishu-creds.json` 每 5 秒重启一次（实测 462 次）；
#   · 解释器存在但 `import shepherd` 失败 ⇒ 同样进重启风暴。
# 现在三项判据与运行期**同源**（模型 key 看两份 env、飞书凭据走同一个 resolver、
# 解释器真跑一次 import），并抽成可单跑的 `python -m shepherd.deploy.enable_preflight`
# （退出码 0 = 可启用 / 3 = 缺前置但不致命）。bash 只调它，不自己判。
stage_service() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "渲染并安装网关 unit（单元名按 profile 角色派生）→ $UNIT_DIR" \
      "render and install the gateway unit (unit name derived from the profile role) -> $UNIT_DIR"
    return 0
  fi
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    say '   ℹ️  --skip-profile：跳过 service 阶段（没有身份就没有网关服务）' \
      '   ℹ️  --skip-profile: skipping the service stage (no identity means no gateway service)'
    return 0
  fi
  # 预检未过 ⇒ 单元照落盘、**不 enable**，并打印「缺哪项 + 补法」；安装退出码仍为 0
  # （缺值是部署侧的事，不是安装失败）。显式 --no-enable 依旧完全跳过这一段。
  if [ "$ENABLE" -eq 1 ]; then
    local pf_out="" pf_rc=0
    pf_out="$("$VENV_PY" -m shepherd.deploy.enable_preflight \
      --profile "$PROFILE" --shepherd-home "$SHEPHERD_HOME" \
      --venv-python "$VENV_PY" 2>&1)" || pf_rc=$?
    # 0 = 三项全过；3 = 缺前置 —— 这两个都说明「预检真跑完了」。
    # 其它退出码 = 预检自己都起不来（`import shepherd` 就挂了）⇒ 那就是解释器那一项没过，
    # 不能把 Python 的 traceback 当成「缺哪项」丢给人看。
    case "$pf_rc" in
      0|3)
        if [ "$pf_rc" -ne 0 ]; then
          ENABLE=0
          ENABLE_SKIPPED=1
          say '   ⚠️  enable 前置预检未通过 ⇒ **本次不 enable**（单元照落盘）：' \
            '   ⚠️  Enable preflight failed => **not enabling this run** (the unit is still written):'
          [ -n "$pf_out" ] && printf '%s\n' "$pf_out" | sed 's/^/       /'
          sayf '       按上面每项「补法」补齐后：systemctl --user enable --now %s\n' \
            '       After applying each fix above: systemctl --user enable --now %s\n' \
            "$(basename -- "$(service_unit_resolve 2>/dev/null)")"
        elif [ -n "$pf_out" ]; then
          printf '%s\n' "$pf_out" | sed 's/^/   /'
        fi
        ;;
      *)
        ENABLE=0
        ENABLE_SKIPPED=1
        sayf '   ⚠️  enable 前置预检**跑不起来**（退出码 %s）⇒ **本次不 enable**（单元照落盘）：\n' \
          '   ⚠️  Enable preflight **could not run** (exit %s) => **not enabling this run** (the unit is still written):\n' \
          "$pf_rc"
        [ -n "$pf_out" ] && printf '%s\n' "$pf_out" | tail -n 3 | sed 's/^/       /'
        sayf '       缺项：框架解释器 —— %s 跑不了 `import shepherd`\n' \
          '       Missing: framework interpreter — %s cannot run `import shepherd`\n' "$VENV_PY"
        say '       补法：重跑安装器的 python-deps 阶段（该解释器必须 editable 安装本仓库）' \
          '       Fix: re-run the installer python-deps stage (that interpreter must have this repository installed editable)'
        ;;
    esac
  fi
  if [ "$ENABLE" -eq 1 ]; then
    run "渲染并安装网关 unit（+ enable --now）" service_unit_call install || return 1
  else
    run "渲染并安装网关 unit" service_unit_call install || return 1
  fi
}

# ── 8 verify ──────────────────────────────────────────────────────────
stage_verify() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "验收（profile validate + unit 静态校验）" \
      "verify (profile validate + unit static check)"
    return 0
  fi
  # 解释器硬闸（每阶段反复确认这一条，因为它是「看起来装上了、其实跑不起来」的来源）
  "$VENV_PY" -c 'import shepherd' >/dev/null 2>&1 || {
    say '⛔ 解释器不能 import shepherd' '⛔ The interpreter cannot import shepherd' >&2
    return 1
  }
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    say '   ✅ 框架解释器就绪（未建身份，跳过实例验收）' \
      '   ✅ Framework interpreter ready (no identity; skipping instance verification)'
    return 0
  fi
  run "shepherd profile validate $PROFILE" \
    "$VENV/bin/shepherd" profile validate "$PROFILE" --base-dir "$SHEPHERD_HOME" || return 1

  local unit
  unit="$(service_unit_resolve)" || return 1
  if [ ! -f "$unit" ]; then
    sayf '⛔ unit 未生成: %s\n' '⛔ Unit was not generated: %s\n' "$unit" >&2
    return 1
  fi
  if command -v systemd-analyze >/dev/null 2>&1; then
    local bad
    bad="$(systemd-analyze verify "$unit" 2>&1 | grep -F "$unit" || true)"
    if [ -n "$bad" ]; then
      sayf '⛔ unit 静态校验不通过:\n%s\n' \
        '⛔ Unit static check failed:\n%s\n' "$bad" >&2
      return 1
    fi
    say '   ✅ unit 静态校验通过（systemd-analyze verify 无本单元告警）' \
      '   ✅ Unit static check passed (systemd-analyze verify reports no warnings for this unit)'
  else
    say '   ⚠️  无 systemd-analyze ⇒ 跳过 unit 静态校验' \
      '   ⚠️  systemd-analyze is unavailable => skipping the unit static check'
  fi
  # 起服务与「WS connected」属真机验收（需在场），**不在**本阶段做：安装器不碰运行态
}

# ── 9 complete ────────────────────────────────────────────────────────
stage_complete() {
  if [ "$DRY_RUN" -eq 1 ]; then
    dry_skip "落完成标记: $SHEPHERD_HOME/.shepherd-bootstrap-complete" \
      "write the completion marker: $SHEPHERD_HOME/.shepherd-bootstrap-complete"
    link_cli_entry
    return 0
  fi
  # 收尾 = 调用生成器的 finalize（渲染并安装 unit + 落完成标记，同一个入口）
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    run "落完成标记（只装框架、未建身份）" service_unit_call mark || return 1
  else
    # 与将来的 update 复用同一段收尾：刚落完的末态 = 刚升级完的末态
    run "收尾（安装 unit + 落完成标记）" service_unit_call finalize || return 1
  fi
  # CLI 入口（与身份无关：只装框架也建链 —— 「装完敲得到 shepherd」正是这一段的事）
  link_cli_entry
  # 单元名由生成器派生（单一真源）—— 提示语里的名字也取它，不另拼一份。
  # 只装框架（--skip-profile）没有身份、也没有单元 ⇒ 走一段不误导的收尾文案
  # （否则会打印出空 profile 的路径与一个并不存在的单元名）。
  if [ "$SKIP_PROFILE" -eq 1 ]; then
    sayf '\n✅ 安装完成（只装框架，未建身份）· %s\n' '\n✅ Installation complete (framework only, no identity) · %s\n' "$INSTALL_DIR"
    say '   下一步：填凭据（值由你注入；脚本只写键名）' '   Next: fill in credentials (you provide the values; the script writes keys only)'
    sayf '     - %s/shared.env\n' '     - %s/shared.env\n' "$SHEPHERD_HOME"
    say '   重跑本脚本 = 幂等补差。' '   Re-run this script = idempotent repair.'
    return 0
  fi
  local unit_name
  unit_name="$(basename -- "$(service_unit_resolve)")" || return 1
  sayf '\n✅ 安装完成 · %s\n' '\n✅ Installation complete · %s\n' "$INSTALL_DIR"
  if [ "$ENABLE_SKIPPED" -eq 1 ]; then
    say '   注意：本次**未 enable**（enable 前置预检未过：缺模型 key / 飞书凭据 / 解释器，见 service 阶段）' '   Note: not enabled this run (enable preflight failed: missing model key / Feishu credentials / interpreter; see the service stage)'
    say '         —— 补齐后按下面第 2 步启用。' '         — complete them, then enable with step 2 below.'
  fi
  say '   下一步：' '   Next steps:'
  say '     1) 填凭据（值由你注入；脚本只写键名）:' '     1) Fill in credentials (you provide the values; the script writes keys only):'
  sayf '          %s/shared.env\n' '          %s/shared.env\n' "$SHEPHERD_HOME"
  sayf '          %s/profiles/%s/profile.env\n' '          %s/profiles/%s/profile.env\n' "$SHEPHERD_HOME" "$PROFILE"
  if [ "$ENABLE_SKIPPED" -eq 1 ]; then
    say '     2) 启用服务（本次未 enable：enable 前置预检未过）:' '     2) Enable the service (not enabled this run: enable preflight failed):'
    sayf '          systemctl --user enable --now %s\n' '          systemctl --user enable --now %s\n' "$unit_name"
  elif [ "$ENABLE" -eq 0 ]; then
    say '     2) 启用服务（本次未 enable：--no-enable）:' '     2) Enable the service (not enabled this run: --no-enable):'
    sayf '          systemctl --user enable --now %s\n' '          systemctl --user enable --now %s\n' "$unit_name"
  else
    sayf '     2) 服务已 enable（--now 已拉起）: systemctl --user status %s\n' '     2) Service enabled (started with --now): systemctl --user status %s\n' "$unit_name"
  fi
  say '     3) 真机验收（看到 WS connected ⇒ 网关已就绪，不是「进程起来了」）:' '     3) Live verification (WS connected ⇒ gateway ready, not merely "process started"):'
  sayf '          systemctl --user is-active %s\n' '          systemctl --user is-active %s\n' "$unit_name"
  sayf '          journalctl --user -u %s -n 50 --no-pager\n' '          journalctl --user -u %s -n 50 --no-pager\n' "$unit_name"
  say '     重跑本脚本 = 幂等补差（不重建 profile / 不覆盖已改 unit）' '     Re-run this script = idempotent repair (no profile rebuild / no overwrite of an edited unit)'
}

# ── 主流程 ────────────────────────────────────────────────────────────
main() {
  # 用法错误（`--optional` 与 flute 两开关同时给）必须在**任何落盘之前**收口。
  optional_check_flags
  # **一个决定贯穿全程**：更新到最新 / 保持不更新，只在这里问**一次**
  # （在任何落盘之前 ⇒ 更新后重跑是安全的：前面没有任何阶段做过事）。
  update_ask_once all
  # 第二件「装一次就该问完」的事：本机 handle 后缀（紧挨上面那次一次性决策）。
  # 没有任何写入 —— 落盘在 config 阶段（`identity_materials_apply`）。
  identity_materials_prepare
  # 框架自更新（独立脚本 + exec 重跑）：更新成功时本函数**不返回**。
  framework_update_apply
  sayf '🐑 Shepherd 一键安装 · profile=%s · dir=%s · unit-dir=%s%s\n' \
       '🐑 Shepherd installer · profile=%s · dir=%s · unit-dir=%s%s\n' \
    "${PROFILE:-—}" "$INSTALL_DIR" "$UNIT_DIR" "$([ "$DRY_RUN" -eq 1 ] && printf ' · DRY-RUN')"

  step "1/9 prerequisites";  stage_prerequisites  || return 1
  step "2/9 repository";     stage_repository     || return 1
  step "3/9 venv";           stage_venv           || return 1
  step "4/9 python-deps";    stage_python_deps    || return 1
  step "5/9 config";         stage_config         || return 1
  # 两问（身份 + 模型）**后置到这里**：候选模型要向装好的解释器（落点 venv）问才读得到，
  # 实例配置也才存在（位置 = config 之后、profile 之前 —— 位置的理由见「零参数交互向导」段）。
  # 身份默认值与模型前置检查与两问**同一处**收口：非交互路径已在早期就地收口（零落盘），
  # 交互路径在这里收口 —— 即便走到这里，它仍在**建身份之前** ⇒ 不产生半个 profile。
  if [ "$WIZARD_PENDING" -eq 1 ]; then
    wizard_ask_identity_and_model || return $?
    resolve_identity_defaults     || return $?
    require_model                 || return $?
  fi
  step "6/9 profile";        stage_profile        || return 1
  step "7/9 service";        stage_service        || return 1
  step "8/9 verify";         stage_verify         || return 1
  step "9/9 complete";       stage_complete       || return 1
  # 九阶段之外：可选组件（牧笛 / Web 壳）一次多选 + 顺序安装 ——
  # 失败隔离，不改变安装结果与退出码。
  optional_offer
}

rc=0
main || rc=$?
redact_log
if [ "$rc" -ne 0 ]; then
  sayf '\n❌ 安装失败（阶段 1-9 见上；日志已脱敏: %s）\n' '\n❌ Installation failed (see stages 1-9 above; log redacted: %s)\n' "$LOG" >&2
  exit "$rc"
fi
exit 0

# >>> HELP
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
#                                                      #   （安装目录在取代码前问；身份/模型在 config 之后问）
#   bash scripts/install.sh --admin --model <模型> [--dir <落点>]          # 管理员实例
#   bash scripts/install.sh --profile <id> --model <模型> [--dir <落点>]   # 普通实例
#   bash scripts/install.sh doctor [--profile <id>] [--dir <检出>] [--unit-dir <dir>]   # 自检
#   bash scripts/install.sh doctor --deps                                   # 只查运行期依赖闭包（A10/A11/A11b）
#   bash scripts/install.sh bundle [--bundle <产物>]                       # 探查内置运行时产物
#   bash scripts/install.sh link [--dir <落点>]                            # 单独建 CLI 入口软链（重跑/测试）
#   bash scripts/install.sh optional [--optional <list>] [--update latest|keep] [--dry-run]   # 单独装可选组件（装完再装 / 重试）
#
# 选项
#   --dir DIR         安装目录（检出落点；默认 $HOME/.shepherd/shepherd-flow）
#   --bundle PATH     内置运行时 bundle（离线 / 内网 / 测试用；等价 SHEPHERD_BUNDLE）。
#                     不给则按「SHEPHERD_BUNDLE → 同目录 dist/ → 发布地址」找，最后才回落联网
#   --bundle-sha256 HEX
#                     该 bundle 的期望 sha256（摘要闸门；不给则取同名 .sha256 / SHA256SUMS / pin）
#   --profile ID      实例身份（未给时的默认值见下「身份默认值」）
#   --name NAME       显示名（未给时：取到框架默认身份 ⇒ 牧羊人；其余 ⇒ 同 --profile）
#   --model MODEL     默认模型（建身份时必填；--skip-profile 可省）
#   --repo-url URL    仓库来源（默认 $SHEPHERD_REPO_URL；都没有则用本脚本所在检出）
#   --commit SHA      锁定到某个提交（对齐「今天装的和昨天装的行为一致」）
#   --unit-dir DIR    unit 落盘目录（测试用；默认 $HOME/.config/systemd/user）
#   --repo DIR        仅 doctor：**源仓库**（你改代码的那份）显式落点 —— 部署拷贝的
#                     HEAD 按它比对（`D8 部署与仓库`）。不给则按同名仓库找：
#                     $INSTALL_DIR / $SHEPHERD_HOME/<repo> / $HOME/<repo>
#   --admin           把该实例建成**管理员**：写 profile.yaml 顶层
#                     `role: platform-admin`（缺才写，已声明一个字不动）。
#                     单元名随之派生为 shepherd-listener.service —— 管理员一眼可辨。
#                     同时它是「框架默认身份」的开关（见下）。与 --skip-profile
#                     互斥（不建身份就无处声明角色）⇒ exit 2。
#   --skip-profile    只装框架，不建身份（同时跳过 service 阶段）
#   --skip-flute      装完**不**问、只装框架（= 对「可选组件」一问答「都不装」的牧笛部分；
#                     也是非交互的默认行为）
#   --with-flute      装完**委派**牧笛安装（= 只装牧笛、不装 Web 壳）；
#                     与 --skip-flute 互斥（exit 2）
#   --optional LIST   装完直接装可选组件，**不问人**：LIST ∈ flute,web（逗号分隔）、
#                     all、none（等价 SHEPHERD_OPTIONAL）。与 --with-flute / --skip-flute
#                     互斥（exit 2，零落盘）。例：--optional flute,web
#                     Game 垂类不在可选组件内，需单独安装。
#   --update V        安装物的**更新策略**（总开关；等价 SHEPHERD_UPDATE_MODE）：
#                     `latest` = 全部更新到最新（框架快进 + 扩展跟随 main）、
#                     `keep` = 全部保持不更新（一个字节都不碰、不 clone、不 fetch）。
#                     不给时：有已装 unit 且可交互 ⇒ 开头问一次；非交互 ⇒ latest；
#                     首次安装（没有任何已装 unit）⇒ keep（无副作用）。
#                     其它值 ⇒ 用法错误（exit 2，零落盘）
#   --ext-version V   同上，但**只**管已装扩展（`latest` / `keep`）。保留为别名：
#                     给了它就不问人；与 `--update` 同时给时以它为准（更具体）。
#                     其它值 ⇒ 用法错误（exit 2，零落盘）
#   --no-link         跳过 CLI 入口建链（~/.local/bin/shepherd → <落点>/.venv/bin/shepherd）
#   --allow-foreign-home
#                     放行「身份与落点」守卫：`$HOME` 与登录 home 不一致时**静默**继续
#                     （CI / 容器 / 确实要装到别处）。默认：不一致 ⇒ 打印显著告警后继续
#                     （落点仍按 `$HOME`，不自动改写）；root 身份（`id -u` = 0）⇒ **拒绝**
#                     （exit 2，零落盘）—— 见下「身份与落点守卫」段。
#   --no-enable       不执行 systemctl --user enable --now（只落 unit）
#   --handle-suffix S 本机 handle 后缀（等价 SHEPHERD_HANDLE_SUFFIX；如 `-a`）：
#                     落到 `$SHEPHERD_HOME/shared.yaml` 的 `agent.handle_suffix`，
#                     同机**所有** profile 的 handle 都是 `<profile><后缀>` ⇒ 多机批量
#                     安装互不冲突。规则：小写字母/数字/连字符，最长 8 位，不能以 `-`
#                     结尾；空 = 不配。已存在**不覆盖**（要改加 --force）。不给且可交互
#                     ⇒ 安装时问一次（默认按主机名派生）；非交互且不给 ⇒ 不配。
#   --invite-token T  注册口令（等价 SHEPHERD_AGENT_INVITE）：写 `$SHEPHERD_HOME/agent-invite`
#                     （0600）—— 首次启动据此向牧笛注册（拿 uid / handle / agent_key）。
#                     🔴 密钥：回显与日志一律打码；文件已存在 ⇒ **沿用已有口令**不覆盖。
#   --force           覆盖「已存在」的身份物料（目前只影响 `agent.handle_suffix`）。
#                     显式授权语义：不给就永不覆盖用户写过的值。
#   --dry-run         只说明会做什么，不落盘
#   --lang zh|en      安装提示语言（默认 en；也可用 SHEPHERD_INSTALL_LANG）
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
# 自检 · doctor（D11–D15；只读，不修）
#   `bash <检出>/scripts/install.sh doctor`（离线可用）；
#   机器上什么都没有时：`curl -fsSL https://shepherd-flow.io/install.sh | bash -s -- doctor`
#   （引导文件把当前 main 取成临时检出再执行安装器 ⇒ doctor 看到的仍是「一个真检出」）。
#   为什么是安装器的子命令：智能体起不来时它**必须还能跑** ⇒ 不依赖网关进程、不 import 网关。
#   检查分层（按「起不来」的真实因果排序）：
#     A 环境 → B 检出与运行环境 → C 身份与配置 → D 服务 → E 日志特征
#                    → F 数据面 → G 出站可达性 → H 框架校验（能委托的都委托）
#   输出：一行一检查 `[OK]/[WARN]/[FAIL] <检查项> — <结论>`；非 OK 的行附**一条**修复
#   命令（**不自动修**）。退出码：无 FAIL ⇒ 0；有 FAIL ⇒ 1。
#   只读：不改任何文件、不落任何值（env 只报「空 / 非空」，绝不打印值）；DB 用只读
#   URI + 2s 超时（照 Hermes doctor：短超时让 doctor 在写者持锁时也能秒回）。
#   doctor 的落点默认 = **脚本自己所在的检出**（跑的就是它）；--profile 未给时取
#   SHEPHERD_PROFILE，再回落到框架默认身份。
#
# 依赖闭包 · Dependency closure（issue #16；`doctor --deps`）
#   `doctor --deps` 只跑三条，是「装完 / 卸包 / 升级之后，这东西还能跑吗」的最快出口：
#     A10  离线依赖：uv cache 目录在 ⇒ OK；不在 ⇒ **WARN**（离线重装 / 升级解析不到依赖）
#     A11  依赖闭包：逐个 import 运行期顶层包（httpx / lark_oapi / yaml / requests /
#          websockets / croniter / aiohttp）；**任一失败 ⇒ FAIL** + 重装 / 补 bundle 的修法
#     A11b 依赖一致性：`uv pip check`；版本约束不互相满足 ⇒ **WARN**（元数据级信号）
#   分级理由：cache 只影响离线重装，不挡在跑的实例；导入失败则一定跑不起来。
#   发布包的契约是**运行期闭包**（锁定清单 + uv cache 离线装），dev 工具（pytest / ruff）
#   不进包 —— 见 docs/design/bundled-runtime.md §13「依赖契约」。
#
# 零参数范式 · Zero-parameter wizard（D5–D8；对齐 Hermes 的交互取向）
#   什么都不带、且有终端 ⇒ 进**三问向导**（安装目录 / 身份 / 模型），全部回车即用默认值；
#   向导只负责把参数问出来，产出直接喂给同一条九阶段流程 —— 等价于显式
#   `--admin --model … --dir …`，两套入口不分叉。
#   三问**分两处问**（同一份产出，不是两条流程）：
#     · 问「安装目录」在九阶段**之前** —— 它是 repository 阶段的输入（`INSTALL_DIR`
#       要在取代码前落定），不能跟着后移；
#     · 问「身份」「模型」在 `config` 之后、`profile` 之前 —— 那一刻框架才装好：
#       候选模型要向**装好的解释器**（落点 venv）问，实例配置也才存在。
#     · 交互**读 fd 3**（默认 `exec 3</dev/tty`），**绝不读 stdin** —— `curl … | bash`
#       时 stdin 就是脚本本身。调用方若已显式打开 fd 3（`3< answers.txt`）则只读它，
#       这就是把「整条向导」做成可测试的缝（测试不需要 pty）；两处提问**共用**这条缝。
#     · 无 /dev/tty（CI / 容器）⇒ **不失败、不挂起**：跳过向导，随后由「身份默认值」
#       块给出 exit 2 / 或按显式参数继续。该收口在非交互路径上**就地**发生在九阶段
#       之前（用法错误零落盘）—— 不先白跑完取代码 / 建 venv / 装依赖再报「缺 --model」。
#     · 向导**不收集凭据值**（脚本只写键名，值由人在目标机注入）。
#     · 模型候选**只从框架侧问**（预设名单 `providers/model_catalog.py` + 实例配置声明的
#       models / fallback / default）—— bash 里不写死任何模型名。候选做成**两级选项菜单**
#       （先提供商、再该组模型；「手动输入」永远是菜单里的一行）；框架**调不到** ⇒ 提示带
#       原因后手输，框架说**没有** ⇒ 另一句 —— 两种都不造假默认（见「模型一问」段）。
#
# enable 前置预检 · Pre-enable preflight
#   enable 之前跑 `python -m shepherd.deploy.enable_preflight`（与运行期同源的**三项**判据）：
#     1) 模型 key：`shared.env` **或** `profiles/<id>/profile.env` 任一有值即可
#        （systemd 对两个 EnvironmentFile 都加载）；
#     2) 飞书凭据：走运行期同一个 resolver（环境变量 → feishu-creds-<profile>.json →
#        feishu-creds.json），非飞书实例跳过；
#     3) 解释器：`venv/bin/python -c "import shepherd"` 真跑一次。
#   任一项不满足 ⇒ 单元照落盘但**不 enable**（否则网关缺凭据/解释器只会反复重启），
#   并打印**具体缺哪项 + 补法**；安装退出码仍为 0（缺值是部署侧的事，不是安装失败）。
#   显式 `--no-enable` 依旧完全跳过这一段。
#
# 更新策略 · 一个决策贯穿全程（框架 / 扩展同一套）
#   安装器碰到的每个 git 安装物都是一个 **unit**：框架（`$INSTALL_DIR`）、扩展
#   （`$SHEPHERD_HOME/extensions/web|game`）、牧笛（委派给它自己的安装器，本次只透传
#   决定）。三者的**决定 / 守卫 / 输出**是同一套 —— 不按仓库各写一份。
#   问**一次**（在任何落盘之前；仅当至少有一个已装 unit）：
#     已装：框架 edffe37 · Web 0.2.0 · Game 0.1.0
#       1) 全部更新到最新
#       2) 全部保持不更新
#     选择 [1-2，回车 = 1]：
#   结果写 `UPDATE_MODE` 并导出 `SHEPHERD_UPDATE_MODE` 给子进程（扩展阶段 / exec 重跑）。
#   显式：`--update latest|keep` / `SHEPHERD_UPDATE_MODE`（给了就不问）；扩展另有更具体的
#   别名 `--ext-version` / `SHEPHERD_EXT_VERSION`（行为不变，优先级更高）。
#   非交互（无 fd 3 且无 /dev/tty）⇒ 不问，默认 `latest`；首次安装（没有任何已装 unit）
#   ⇒ 不问，`keep`（无副作用）。非法输入重问 3 次 ⇒ `keep`（**绝不**因非法输入触发覆盖）。
#   守卫（每个 unit 一律三条，缺一不可）：
#     1) 是 git 检出 —— 不是（tarball / 手工拷贝）⇒ 跳过，明说原因，不失败
#     2) 工作区干净 —— `git status --porcelain` 非空 ⇒ 跳过并报「有 N 处未提交改动」；
#        **不 stash、不 reset、不 clean**
#     3) 只做快进 —— `git merge --ff-only`（先 `git fetch --prune`）；分叉（本地有自己的
#        提交）⇒ 拒绝并给一条可复制命令，**不 rebase、不猜**
#   框架自更新**必须**走独立脚本 `scripts/self_update.sh`（纯 bash，不依赖 venv / python）：
#   `install.sh` 正在被执行时被 git 改写，bash 会按旧偏移读到错位字节 ⇒ 更新成功后
#   `exec bash "$INSTALL_DIR/scripts/install.sh" "$@"` 用**新代码**重跑，带
#   `SHEPHERD_SELF_UPDATED=1` 防环（重跑不再提问，但 `UPDATE_MODE` 继续生效）。
#   只有正在执行的脚本**在 `$INSTALL_DIR` 内**才自动重跑；来自别处（`curl | bash` 的
#   临时文件）⇒ 只更新目录 + 提示「从新目录重跑」，不 exec、不死循环。
#   输出（所有 unit 一种格式）：
#     🔄 框架 edffe37 → 4a1b2c3（已快进）        ✅ 框架 已是最新（edffe37），未改动
#     ⏭ 框架 保持 edffe37（未更新）              ⚠️ 框架 未更新：工作区有 3 处未提交改动
#     ⛔ 框架 未更新：本地与上游已分叉（本地 2 个提交），不自动合并
#     🔄 0.1.0 (a1b2c3d) → 0.2.0 (e4f5g6h)     （扩展沿用这一行）
#   更新失败**不影响安装**：除「已更新」外的任何结果都只打一行提示，安装继续用当前代码
#   完成（安装器退出码不变）。分因码见 `bash scripts/self_update.sh --help`
#   （0 已更新 / 10 已是最新 / 11 跳过 / 12 分叉 / 2 真错误）。
#
# 可选组件 · 多选菜单（牧笛 / Web 壳）
#   九阶段跑完之后问**一次**（不是三次追问），读的是同一条 fd 3：
#     ▶ 可选组件 · 牧笛 · Web 壳（可多选，回车 = 都不装）
#       1) 牧笛 Flute    A2A 消息总线 · 智能体之间的消息通道
#       2) Web 壳        Web 界面：会话 / 对话 / 面板槽
#   答案解析（纯字符串逻辑，用例钉住）：
#     空 = 都不装 · a/all/全部 = 牧笛 + Web 壳 · 0/n/no/否/none = 都不装 ·
#     y/yes/是 = 只装牧笛（兼容旧答案）· 1,2 / 1 2 / 1、2 = 集合 ·
#     ? = 重印菜单（不消耗重试）· 非法 ⇒ 提示后重问，最多 3 次；仍非法 ⇒ 都不装（exit 0）。
#   Game 垂类不再作为可选组件（需单独安装），因此菜单里没有第 3 项，也没有依赖补全。
#   顺序固定 flute → web；单个组件失败只影响它自己（⚠️ + 一行可复制重试命令），
#   **不改**安装器退出码。
#   非交互（无 fd 3 且无 /dev/tty）⇒ 不提问、不阻塞、不失败，只打印两条可复制命令。
#   --dry-run ⇒ 只打印计划（「将安装 牧笛 → Web 壳」），不执行、不落盘。
#   成功判定 = **rc == 0 且回读通过**：牧笛委派恒 0（取它自己那条失败行）；扩展看
#   `extensions install` 的 rc **加**回读 `$SHEPHERD_HOME/extensions/<name>` +
#   契约文件（shell.json）非空 —— 只看目录会把「⛔ 冲突」也印成 ✅。
#   版本与 commit 从 extensions.json 取（用落点解释器读账本，不 grep 目录猜）。
#   重装时的**更新策略**不在这里问 —— 决策在开头**一次**定下（见「更新策略」段），
#   扩展阶段只是**读** `UPDATE_MODE`：`latest` ⇒ 已装且上游有新提交时显式授权覆盖
#   （`extensions install --force`，打印 `0.1.0 (a1b2c3d) → 0.2.0 (e4f5g6h)`）；
#   `keep` ⇒ 不 clone、不调 extensions install，只报「⏭ Web 壳 保持 0.1.0（未更新）」。
#   来源与账本不一致（换源）⇒ 不自动覆盖，只报原因 + 带 `--force` 的命令。
#   网页端 · shepherd-web.service
#     Web 壳由**独立的** `shepherd-web.service` 消费（网关进程不起 HTTP 服务，
#     unit 里的 WEB_UI_DIR 没有消费者）⇒ 装完只做：
#     单元存在 ⇒ `systemctl --user try-restart shepherd-web.service`（未运行则不启动），
#     不存在 ⇒ 告知「壳已就位，但本机没有 shepherd-web.service —— 浏览器端不会出现」
#     并指向 deploy/README.md §3。**不生成**、也**不自动改**用户的 unit。
#   单独入口：`bash <检出>/scripts/install.sh optional [--optional …]`
#     （与收尾那条路径同一份实现 —— 装完再装 / 失败重试 / 测试都用它；恒 exit 0）。
#
# CLI 入口 · CLI entry（`~/.local/bin/shepherd`）
#   为什么要有这一段：牧笛有全局 `flute`、Hermes 有 `hermes`，而框架的 CLI 只躺在
#   `<落点>/.venv/bin/shepherd` 里 —— 装完只有敲绝对路径才用得上，与另两处**不对称**。
#   收尾时把它补进用户的 `~/.local/bin`，装完 `command -v shepherd` 就解析得到。
#   三条纪律（与「不做第二份真相」同源，判据见 tests/test_install_link.py）：
#     · **幂等**：`ln -sfn`（重复跑只重指，不留第二份）；
#     · **绝不接管用户文件**：目标已存在且**不是本安装器的软链** ⇒ **只告警、不覆盖**；
#     · `~/.local/bin` 不在 `$PATH` ⇒ **明说**（该加什么、加到哪），**不擅自改 shell rc**。
#   落点 = 解析出的 `$HOME/.local/bin`（与单元目录同款口径：**可重定向** —— 否则无法在
#   隔离环境验证；不是「拿会话 `$HOME` 猜登录 home」）。`--no-link` 跳过整段（其余照旧）；
#   子命令 `bash <检出>/scripts/install.sh link` 是**单独建链入口**（重跑 / 测试都用它）。
#   `shepherd-body` **不**一并建链：它是框架 SOUL 执行体入口，正常调用路径是 systemd
#   单元 + `deploy/systemd/shepherd-body-launch`（启动器自己解析解释器，**从不依赖 PATH**），
#   它的部署也刻意不在本安装器内 —— 多一个未文档化的全局名只有坏处。
#
# 身份与落点守卫 · Identity ↔ landing guard（`--allow-foreign-home`）
#   本安装器是**用户级**（免 sudo）：一切落点从 `$HOME` 推、单元进 `systemctl --user`
#   的用户管理器 ⇒ 以谁的身份跑就装到谁家。两种「身份 ≠ 落点」的错位会**静默**发生：
#     · `sudo` / root（HOME=/root）⇒ 落到 /root/… ，服务挂到 root 的用户管理器
#       （登录用户侧看不到、通常没开 linger ⇒ 注销即停）；
#     · CI / worker 把 `$HOME` 指到别处 ⇒ 落到那个 `$HOME`。
#   守卫在**任何落盘之前**跑一次，判据以**登录 home**（passwd；**不读会话 `$HOME`**）为参照：
#     · root 身份（`id -u` = 0）⇒ **拒绝**（exit 2，零落盘）—— 不静默提权、也不静默降权；
#     · `$HOME` != 登录 home ⇒ **告警后继续**（默认语义不变：落点仍按 `$HOME`）；
#     · 判不出登录 home ⇒ 不猜、不告警；
#     · `--allow-foreign-home` ⇒ 静默放行（CI / 容器 / 确实要装到别处）。
#   两种错位都附**可复制**的修正命令（以正确身份重跑那一行）。doctor 用同一份判据只读报
#   一行（`A7 身份与落点`，WARN 级）—— 语义与牧笛仓对齐，实现各自独立。
#
# 内置运行时 · Bundled runtime（设计：docs/design/bundled-runtime.md）
#   把「必须联网才能装」改成「一次拿到完整包，之后零网络」：工具链随**发布产物**分发，
#   落到实例自己的目录，不与宿主上任何其它框架（含 Hermes）共享。形态对齐 Hermes 的
#   包仓库模型三层：store（解压即用的目录）+ facts（清单）+ 离线依赖（staged uv cache）。
#   bundle = `shepherd-bundle-<版本>-linux-x64.tar.zst`，内含
#     manifest.json / facts.json / requirements.lock.txt / dist/*.tar.gz / uv-cache/
#   来源解析顺序（内置优先，下载退到最后）：
#     ① `--bundle PATH`  ② `$SHEPHERD_BUNDLE`  ③ 安装器同目录 `dist/`
#     ④ 发布地址（**必须**有 pinned 摘要 —— `BUNDLE_PIN_SHA256` 为空则拒绝下载）
#     ⑤ 以上都没有 ⇒ 才回落到原有的「自取 uv + `uv python install`」联网路径，并**明确告警**
#   安装步骤：摘要闸门 → 双层摘要（bundle 内 dist/*.tar.gz == facts.json 声明）→ 解到
#     `$SHEPHERD_HOME/tools/<entry>/` → 双自证（Python 3.14.7 / uv 0.12.3）→
#     `uv venv --python <内置解释器>` → `uv pip install --offline -r <锁定清单>` →
#     写 `install.json`（解释器绝对路径 / Python 版本 / uv 版本 / bundle 摘要）。
#   幂等：tools 与 venv 已存在 ⇒ 不重建（重复跑末态一致）。
#   独立性（硬约束）：安装与运行**不读取 Hermes 的任何目录**；解释器 / uv / venv / 依赖 /
#     数据全部在 `$SHEPHERD_HOME` 内 —— 两个实例同机互不影响。
#   探查入口：`bash scripts/install.sh bundle [--bundle …]` —— 试装到临时目录、不动落点，
#     退出码就是分因码（见「退出码」）。
#
# 自取工具链 · Self-bootstrapped toolchain（免 sudo；方式照 Hermes 方案）
#   安装器**自给自足**：唯一硬前提 = `git` + 出网（见 README「前置依赖」）。uv 与 Python
#   都由它取到**用户级**目录，不要求用户预装 uv / python3-venv：
#     · uv     —— 按本机 <os>-<arch> 取 pinned 官方 release 产物（`UV_PIN_VERSION`），
#                 落地前**一律 SHA256 校验**（摘要现取自官方 release ⇒ 见 UV_PIN_SHA256）
#     · Python —— 交给 uv 托管（`uv python install`），钉**精确补丁号**
#                 （`PY_PIN_VERSION` = 3.14.7，与 bundle 同一个版本常量）。
#                 兜底路径也必须是这个版本：取不到 ⇒ 硬失败并给两条出路（装 bundle /
#                 确认上游有该版本资产），**不**退回 3.14 再装个别的补丁号 ——
#                 否则同机会出现两个 3.14.x，「统一版本」在兜底场景失效。
#   两条兜底：机器上已有 uv ⇒ 直接复用（不重复下载）；uv 完全不可得 ⇒ `python3 -m venv`
#   （依赖 ensurepip = python3-venv 包）。机器**有** python3 只是「可复用」，不是前提。
#
# 环境变量
#   HOME / SHEPHERD_HOME      路径重定向（SHEPHERD_HOME 默认 $HOME/.shepherd）
#   SHEPHERD_REPO_URL         仓库来源（等价 --repo-url）
#   SHEPHERD_UV_URL           自取 uv 的下载地址（可给**本地路径 / file://**，离线与测试用）
#   SHEPHERD_UV_SHA256        该下载物的期望 SHA256（默认取 pin 表）。给了 SHEPHERD_UV_URL
#                             且产物与官方 release 不一致时必须同时给，否则校验必然失败
#                             —— 这是「离线自备产物」的口径，不是放宽校验。
#   SHEPHERD_UV_MIRROR        镜像基址：主源网络不可达时改用
#                             `<MIRROR>/<sha256>/uv-<版本>-<target>.tar.gz`（内容寻址）
#   SHEPHERD_INSTALL_LANG    安装提示语言（zh|en；等价 --lang）
#   SHEPHERD_INSTALL_VERBOSE  1 = 不折叠子进程输出（CI / 排障）
#   SHEPHERD_BUNDLE           内置运行时 bundle 的路径 / URL（等价 --bundle）
#   SHEPHERD_BUNDLE_SHA256    该 bundle 的期望 sha256（等价 --bundle-sha256）
#   SHEPHERD_BUNDLE_URL_BASE  发布地址的基址（默认 https://shepherd-flow.io/dist）
#   SHEPHERD_VERSION          shepherd 版本（拼 bundle 文件名；给不出则不试「发布地址」这一级）
#   SHEPHERD_FLUTE_INSTALL_URL 牧笛引导件地址（默认见 FLUTE_INSTALL_URL_DEFAULT）；
#                             可给本地路径 / file:// ⇒ 测试与内网打桩
#   SHEPHERD_OPTIONAL         可选组件清单（等价 --optional：flute,web / all / none）
#   SHEPHERD_UPDATE_MODE      安装物的更新策略（等价 --update：latest / keep）。
#                             也是 exec 重跑时把「开头那次问答」传给新进程的通道
#   SHEPHERD_SELF_UPDATED     1 = 框架刚被自更新过（安装器自己设；重跑时不再提问、
#                             不再更新 —— 防环）。不要手工设，除非在复现这条路径
#   SHEPHERD_EXT_VERSION      已装扩展的更新策略（等价 --ext-version：latest / keep）
#   SHEPHERD_EXT_SRC_WEB      Web 壳来源（默认 https://github.com/shepherd-io/shepherd-web.git）
#   SHEPHERD_EXT_SRC_GAME     Game 垂类来源（默认 https://github.com/shepherd-io/shepherd-game.git）
#   SHEPHERD_EXT_REF_WEB / SHEPHERD_EXT_REF_GAME
#                             可选：钉到某提交 / tag（默认跟随默认分支；发布版建议钉版本）
#
# 退出码: 0 = 成功（doctor：无 FAIL）; 1 = 安装失败 / doctor 有 FAIL;
#         2 = 用法/环境错误（含非交互缺 --model、向导输入非法 ——
#         非交互路径**在任何落盘之前**退出 ⇒ 一个目录/文件都不产生；
#         交互路径的「身份 / 模型」两问在 config 之后，其用法错误最迟在
#         **建身份之前**响亮失败 ⇒ 不产生半个 profile）
#         20 = bundle 摘要不符（截断 / 篡改，在解压之前拒绝）
#         21 = 归档损坏（bundle 解不开 / 里面的 dist 压缩包坏了）
#         22 = 版本不符（产物与本安装器 pin 不匹配 / 自证跑不过）
#         23 = 离线解析失败（uv cache 与锁定清单漂移 —— 刻意不静默联网）
# <<< HELP

# >>> HELP-EN
# install.sh — Shepherd one-command installer (nine stages)
#
# Usage
#   bash scripts/install.sh
#   bash scripts/install.sh --admin --model <model> [--dir <path>]
#   bash scripts/install.sh --profile <id> --model <model> [--dir <path>]
#   bash scripts/install.sh doctor [--profile <id>] [--dir <checkout>]
#   bash scripts/install.sh doctor --deps            # dependency closure only (A10/A11/A11b)
#   bash scripts/install.sh bundle [--bundle <artifact>]
#   bash scripts/install.sh link [--dir <path>]
#   bash scripts/install.sh optional [--optional <list>] [--update latest|keep] [--dry-run]
#
# Options
#   --dir DIR              install checkout (default $HOME/.shepherd/shepherd-flow)
#   --bundle PATH          offline runtime bundle (also SHEPHERD_BUNDLE)
#   --bundle-sha256 HEX    expected bundle SHA-256
#   --profile ID           instance profile id
#   --name NAME            display name
#   --model MODEL          model id (required for non-interactive installs)
#   --admin                install the framework administrator identity
#   --skip-profile         install the framework only, without an identity
#   --with-flute           install Flute Post as an optional component
#   --skip-flute           do not install Flute Post
#   --optional LIST        optional components (comma separated)
#   --update latest|keep   update mode for managed components
#   --ext-version MODE     extension version mode
#   --repo-url URL         repository source
#   --commit REV           pin the checkout revision
#   --repo PATH            existing repository for doctor comparison
#   --unit-dir DIR         user systemd unit directory
#   --no-enable            write the unit but do not start it
#   --no-link              do not create the CLI symlink
#   --allow-foreign-home   allow a $HOME different from the login home
#   --handle-suffix TEXT   local handle suffix
#   --invite-token TOKEN   registration token (never printed)
#   --force                overwrite an existing identity
#   --dry-run              show the plan without writing
#   --lang zh|en           installer language (default en; or SHEPHERD_INSTALL_LANG)
#   -h, --help             show this help
#
# Environment
#   SHEPHERD_HOME, SHEPHERD_INSTALL_LANG, SHEPHERD_BUNDLE,
#   SHEPHERD_BUNDLE_SHA256, SHEPHERD_INSTALL_VERBOSE
#
# Exit codes
#   0 success; 1 install or doctor failure; 2 usage/environment error.
# <<< HELP-EN
