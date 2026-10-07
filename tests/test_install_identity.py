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


def _run_install(tmp_path: Path, *args: str, timeout: int = 120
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
    }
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

    # 单元名由角色派生（管理员形态），单一真源在生成器
    assert sorted(p.name for p in (tmp_path / "units").glob("*.service")) == [
        "shepherd-listener.service"
    ]
