"""安装器默认身份收敛 · Installer default-identity acceptance.

对齐 ``docs/design/configuration.md`` §7.1 与「安装器默认身份收敛」卡的三条判据：

  D1 —— ``--admin`` 未给 ``--profile`` / ``--name`` ⇒ 取**框架默认身份**
        （单一真源 = ``shepherd.security.roles.DEFAULT_PROFILE_ID`` / 可读名 ``牧羊人``）
  D2 —— 不带 ``--admin`` 又未给 ``--profile`` ⇒ 用法错误 **exit 2**（消掉与框架默认身份
        不一致的 ``default`` 第三态），且**零落盘**
  D3 —— **行为断言**钉住 bash 侧默认值与 Python 常量一致：Python 那侧改默认值 ⇒ 本用例
        跟着炸（不靠人肉同步）

  ⊕ 显式给出的 ``--profile`` / ``--name`` 一律尊重（不覆盖）—— 既有行为不回归。

分层设计（为什么不是全跑端到端）
    默认（无外部依赖）跑 **dry-run**：真跑安装器、真解析默认值，只是不建 venv / 不装依赖
    ⇒ 可在任意 CI 上稳定判读「身份被解析成了什么」。
    端到端（真建身份、真落 unit）需要 uv/网络，故挂在 ``SHEPHERD_INSTALL_E2E=1`` 下 ——
    它才是「产出的 profile 目录名 == DEFAULT_PROFILE_ID」的落盘级断言。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``，不碰 ``~/.config/systemd/user``，不起服务。

Design: docs/design/configuration.md
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from shepherd.security import roles

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"

#: 框架默认身份的**可读名**（`src/shepherd/flute_target.py` 的对端写法示例）。
#: Python 侧没有对应常量（不为此新增），故这里只断言它出现在产出物里。
FRAMEWORK_DEFAULT_NAME = "牧羊人"


def _run_install(
    tmp_path: Path,
    *args: str,
    timeout: int = 120,
    extra_env: dict | None = None,
    derive_shepherd_home: bool = False,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在**隔离 HOME**（+ 隔离 SHEPHERD_HOME / --dir / --unit-dir）里真跑安装器。

    返回 ``(proc, home)``；``home`` 是该隔离环境的家目录（用于判「零落盘」）。

    以 **``setsid``（无控制终端）** 形态跑：本文件的判据都是「非交互」形态的默认值 / 退出码
    （有终端时安装器会进交互向导，那是另一层、见 ``tests/test_install_wizard.py``）。
    显式摘掉控制终端还能保证：人类在自己的终端里跑 pytest 时，这些用例不会被向导拦住。
    """
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    if derive_shepherd_home:
        # 「落点是否仍按 `$HOME` 推」的用例要**不钉** SHEPHERD_HOME（钉了就测的是入参）
        env.pop("SHEPHERD_HOME", None)
    env.update(extra_env or {})
    cmd = ["bash", str(INSTALL_SH), *args,
           "--dir", str(tmp_path / "repo"), "--unit-dir", str(tmp_path / "units")]
    if shutil.which("setsid"):
        cmd = ["setsid", "-w", *cmd]
    proc = subprocess.run(
        cmd, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, check=False, env=env, timeout=timeout,
    )
    return proc, home


# ══════════════════════════════════════════════════════════════════════
# D1 · --admin 时默认身份 = 框架默认身份（对齐 Python 单一真源）
# ══════════════════════════════════════════════════════════════════════


def test_admin_defaults_to_framework_default_identity(tmp_path):
    """`--admin` 不给 --profile/--name ⇒ 身份 = 框架默认身份（与 Python 常量同源）。"""
    proc, home = _run_install(tmp_path, "--admin", "--no-enable", "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # 身份是 Python 侧声明的那个默认（不是 bash 里另外抄的一份名字）
    assert f"profile={roles.DEFAULT_PROFILE_ID}" in proc.stdout
    assert f"建身份 {roles.DEFAULT_PROFILE_ID}" in proc.stdout
    # 框架默认身份 = 管理员：同一跑里声明 role
    assert "platform-admin" in proc.stdout
    # dry-run 零落盘
    assert not (home / ".shepherd").exists()
    assert not (tmp_path / "repo").exists()
    assert not (tmp_path / "units").exists()


def test_installer_default_matches_python_source_of_truth():
    """D3 静态护栏：bash 侧默认值字面量 == Python 单一真源（改一处不改另一处 ⇒ 炸）。"""
    src = INSTALL_SH.read_text()
    match = re.search(r'(?m)^FRAMEWORK_DEFAULT_PROFILE="([^"]+)"', src)
    assert match, "安装器里找不到 FRAMEWORK_DEFAULT_PROFILE 定义（判据失去对象）"
    assert match.group(1) == roles.DEFAULT_PROFILE_ID, (
        "install.sh 的框架默认 profile 与 shepherd.security.roles.DEFAULT_PROFILE_ID 不一致"
    )


# ══════════════════════════════════════════════════════════════════════
# D2 · 消掉 `default` 第三态：非管理员实例必须显式给 --profile
# ══════════════════════════════════════════════════════════════════════


def test_non_admin_without_profile_is_a_usage_error(tmp_path):
    """不带 --admin 又未给 --profile ⇒ exit 2，一个目录都不落。"""
    proc, home = _run_install(tmp_path, "--model", "test-model")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert roles.DEFAULT_PROFILE_ID in proc.stderr     # 文案点明框架默认身份属管理员
    assert not (home / ".shepherd").exists()
    assert not (tmp_path / "repo").exists()
    assert not (tmp_path / "units").exists()


def test_skip_profile_needs_no_identity(tmp_path):
    """--skip-profile 不建身份 ⇒ D2 不适用（不因缺 --profile 而报错）。"""
    proc, home = _run_install(tmp_path, "--skip-profile", "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "只装框架" in proc.stdout
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# ⊕ · 显式给出的身份一律尊重（不覆盖）—— 既有行为不回归
# ══════════════════════════════════════════════════════════════════════


def test_explicit_profile_is_never_overridden_by_admin(tmp_path):
    proc, _ = _run_install(
        tmp_path, "--admin", "--profile", "demo", "--name", "示例",
        "--model", "test-model", "--no-enable", "--dry-run",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "profile=demo" in proc.stdout
    assert f"profile={roles.DEFAULT_PROFILE_ID}" not in proc.stdout


def test_standard_instance_stays_role_free(tmp_path):
    """非 --admin ⇒ 永不触碰 role（普通安装不改任何身份的角色）。"""
    proc, _ = _run_install(
        tmp_path, "--profile", "demo", "--model", "test-model",
        "--no-enable", "--dry-run",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "profile=demo" in proc.stdout
    assert "platform-admin" not in proc.stdout


# ══════════════════════════════════════════════════════════════════════
# 端到端（落盘级）· 需 uv/网络 ⇒ 默认不跑，SHEPHERD_INSTALL_E2E=1 时跑
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.skipif(
    not os.environ.get("SHEPHERD_INSTALL_E2E"),
    reason="端到端要建 venv / 装依赖（uv 或网络）⇒ 设 SHEPHERD_INSTALL_E2E=1 才跑",
)
def test_end_to_end_admin_instance_materializes_framework_default_identity(tmp_path):
    """D3 落盘级断言：隔离 HOME 跑 `--admin` ⇒ 产出的 profile 目录名 == DEFAULT_PROFILE_ID。"""
    proc, home = _run_install(
        tmp_path, "--admin", "--model", "test-model", "--no-enable", timeout=900,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]

    profile_dir = home / ".shepherd" / "profiles" / roles.DEFAULT_PROFILE_ID
    assert profile_dir.is_dir(), sorted(p.name for p in (home / ".shepherd" / "profiles").iterdir())

    config = yaml.safe_load((profile_dir / "profile.yaml").read_text())
    assert config["role"] == roles.ROLE_PLATFORM_ADMIN        # 名字不赋权：role 必须显式写
    assert config["profile"]["name"] == FRAMEWORK_DEFAULT_NAME

    # 实例环境骨架：只写键名 + 模型端点的**生效空行**（不写值，权限 600）
    # —— 端点是部署拓扑，与 API Key 同构，由部署侧注入
    # （设计 docs/design/provider-endpoint.md D8）。
    profile_env = profile_dir / "profile.env"
    skeleton = profile_env.read_text()
    assert "FEISHU_APP_ID=\n" in skeleton
    # 飞书域名占位（设计 docs/design/configuration.md §7.1）：一行注释 + 生效空行
    assert "# 飞书域名（留空 = 官方 open.feishu.cn；Lark 国际版填 https://open.larksuite.com/open-apis）\n" in skeleton
    assert "\nFEISHU_BASE_URL=\n" in skeleton
    # 端点键是**生效空行**（不是注释）：空值 = 未设置，消费者逐条核对过 ——
    # `resolve_base_url` 空串跳过、`config_validator.from_env = bool(value) and …`
    # ⇒ 用户可以「看见键名」又能直接就地填值；骨架因此自足（安装器的骨架齐全性
    # 检查跑完补 0 项）。理由见 `src/shepherd/deploy/env_skeleton.py` 模块头。
    assert "\nSHEPHERD_BASE_URL=\n" in skeleton
    assert "\nSHEPHERD_API_STYLE=\n" in skeleton
    assert "# 自定义模型端点（留空 = 用 provider 内置官方端点；填前缀，如 http://127.0.0.1:8000/v1）\n" in skeleton
    assert "# 接口风格：anthropic | openai_chat | openai_responses（留空 = 按端点自动判断）\n" in skeleton
    # 模型 key **不**进 profile.env：它是后加载的那份，空赋值会把 shared.env 的真 key 清掉
    assert "\nSHEPHERD_API_KEY=\n" not in skeleton
    assert (profile_env.stat().st_mode & 0o777) == 0o600

    # 单元名由角色派生（管理员形态），单一真源在生成器
    assert sorted(p.name for p in (tmp_path / "units").glob("*.service")) == [
        "shepherd-listener.service"
    ]


# ══════════════════════════════════════════════════════════════════════
# 身份 ↔ 落点守卫 · identity ↔ landing guard
#
# 判据（与牧笛仓口径对齐、实现各自独立）：
#   · `$HOME` != 登录 home（**passwd 口径**，不读会话 `$HOME`）⇒ 落盘之前打印显著告警，
#     但默认语义**不变**（落点仍按 `$HOME`，不自动改写），并附可复制的修正命令；
#   · `--allow-foreign-home` ⇒ 静默放行（CI / 容器 / 确实要装到别处）；
#   · root 身份（`id -u` = 0）⇒ **拒绝**（exit 2，零落盘）：用户级安装器以 root 跑会
#     静默落到 `/root/…`、服务挂到 root 的用户管理器 —— 不静默提权、也不静默降权；
#   · 判不出登录 home ⇒ 不猜、不告警。
#
# 「root 身份」与「判不出登录 home」两态用**假 `id`**（PATH 前置）造出来 —— 与 doctor
# 用例用假 `systemctl` 同一手法：不真提权，判据仍落在真调用上。
#
# 用例一律跑在**隔离 HOME**（= 非登录 home）里 ⇒ 天然就是「身份与落点不一致」那一态
# （这也解释了既有用例为何不受影响：告警不改默认落点、不改退出码）。真 root 环境下主流程
# 守卫必然拒绝 ⇒ 本组用例假定测试进程非 root（CI = 托管 runner 的非 root 用户；root 分支
# 另由假 `id` 用例覆盖）。
# ══════════════════════════════════════════════════════════════════════


def _fake_id(tmp_path: Path, *, uid: str | None = None, uname: str | None = None) -> str:
    """造一个假 `id`（PATH 前置）并返回新的 PATH。

    只接管给定的 `-u` / `-un`（未给的那侧转发真身）—— 于是「root 身份」这一态无需真
    提权即可造出（与 doctor 用例用假 `systemctl` / 假 `journalctl` 同一手法）。
    """
    real = shutil.which("id")
    assert real, "本用例需要真的 id（假 id 只是一层转发）"
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lines = ["#!/usr/bin/env bash", 'case "$1" in']
    if uid is not None:
        lines.append(f'  -u) printf "%s\\n" {shlex.quote(uid)} ;;')
    if uname is not None:
        lines.append(f'  -un) printf "%s\\n" {shlex.quote(uname)} ;;')
    lines.append(f'  *) exec {shlex.quote(real)} "$@" ;;')
    lines.append("esac")
    p = bin_dir / "id"
    p.write_text("\n".join(lines) + "\n")
    p.chmod(0o755)
    return f"{bin_dir}:{os.environ.get('PATH', '')}"


def test_home_mismatch_warns_and_landing_still_follows_home(tmp_path):
    """`$HOME` != 登录 home ⇒ 告警出现，且落点**仍按 `$HOME`**（默认语义不变）。

    刻意**不钉** SHEPHERD_HOME：让它从 `$HOME` 推 —— 若「告警」之外还改写了落点，
    断言 `$HOME/.shepherd` 出现在计划里就会立刻炸。
    """
    proc, home = _run_install(
        tmp_path, "--admin", "--no-enable", "--dry-run", derive_shepherd_home=True,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "身份与落点不一致" in out, out
    assert f"{home}/.shepherd" in out, out
    assert not (home / ".shepherd").exists()
    assert not (tmp_path / "repo").exists()
    assert not (tmp_path / "units").exists()


def test_allow_foreign_home_is_silent(tmp_path):
    """`--allow-foreign-home` ⇒ 静默放行：既无告警、也不拒绝。"""
    proc, home = _run_install(
        tmp_path, "--allow-foreign-home", "--admin", "--no-enable", "--dry-run",
        derive_shepherd_home=True,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "身份与落点不一致" not in out, out
    assert not (home / ".shepherd").exists()


def test_root_identity_is_refused_before_any_landing(tmp_path):
    """root 身份（`id -u` = 0）⇒ 拒绝（exit 2）+ 两条可复制出路 + 零落盘。"""
    path = _fake_id(tmp_path, uid="0", uname="root")
    proc, home = _run_install(
        tmp_path, "--admin", "--no-enable", extra_env={"PATH": path},
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 2, out
    assert "身份与落点不一致" in out, out
    assert "用户级" in out, out                       # 说清「本安装器免 sudo」
    assert "sudo -u" in out, "没给出「以登录用户重跑」那一行"
    assert "--allow-foreign-home" in out, "没给出「显式放行」那一行"
    # 零落盘：拒绝发生在任何写之前
    assert not (home / ".shepherd").exists()
    assert not (tmp_path / "repo").exists()
    assert not (tmp_path / "units").exists()


def test_root_identity_is_allowed_by_explicit_flag(tmp_path):
    """root 身份 + `--allow-foreign-home` ⇒ 不再拒绝（CI / 容器场景的出路）。"""
    path = _fake_id(tmp_path, uid="0", uname="root")
    proc, home = _run_install(
        tmp_path, "--allow-foreign-home", "--admin", "--no-enable", "--dry-run",
        extra_env={"PATH": path},
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "身份与落点不一致" not in out, out
    assert not (home / ".shepherd").exists()


def test_unresolvable_login_home_is_not_guessed(tmp_path):
    """判不出登录 home（用户不存在且 `~user` 展不开）⇒ 不猜、不告警。"""
    path = _fake_id(tmp_path, uid="1000", uname="no-such-user-xyz")
    proc, home = _run_install(
        tmp_path, "--admin", "--no-enable", "--dry-run",
        extra_env={"PATH": path}, derive_shepherd_home=True,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "身份与落点不一致" not in out, out
    assert not (home / ".shepherd").exists()


# ── 静态护栏：判据单一出处 · 守卫先于落盘 · 不读会话 HOME ─────────────────


def test_identity_decision_is_single_source():
    """守卫与 doctor 必须**同源**（同一份判据），不得各写一套。"""
    src = INSTALL_SH.read_text()
    assert src.count("identity_landing_state() {") == 1, "判据函数定义不止一处（第二份真相）"
    assert src.count("identity_landing_state)") >= 2, (
        "判据未被守卫与 doctor 共同引用（同源断言失去对象）"
    )
    assert src.count("login_home() {") == 1
    assert src.count("is_root_identity() {") == 1


def test_login_home_never_reads_the_session_home():
    """登录 home 只走 passwd：判据函数体内不得出现会话 HOME 变量（它正是被检验的对象）。"""
    src = INSTALL_SH.read_text()
    start = src.index("login_home() {")
    end = src.index("\n}\n", start)
    body = src[start:end]
    assert "$HOME" not in body and "${HOME" not in body, (
        "login_home 里出现了会话 HOME 变量 —— 它正是被检验的对象，不能当基准"
    )


def test_guard_runs_before_any_landing():
    """守卫调用点必须在**任何落盘之前**（日志落盘与九阶段之前）。"""
    src = INSTALL_SH.read_text()
    guard_call = src.index("identity_landing_guard || exit")
    log_mkdir = src.index('mkdir -p "$(dirname -- "$LOG")"')
    stages = src.index('step "1/9 prerequisites"')
    assert guard_call < log_mkdir, "守卫晚于日志落盘（告警会落在已经写过的树上）"
    assert guard_call < stages, "守卫晚于九阶段起点（落盘已经发生）"


def test_usage_documents_the_identity_guard():
    """用法头里必须出现守卫开关与语义（可发现性 —— 与 CLI 入口那张卡同款判据）。"""
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--lang", "zh", "--help"], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0
    assert "--allow-foreign-home" in proc.stdout
    assert "身份与落点" in proc.stdout
