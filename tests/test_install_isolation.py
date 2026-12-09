"""隔离模式 · 参数组成与收尾（定向验收）

钉住两件事（都属「看起来装失败、其实只差一个完成标记」的形态）：

  ① ``service_unit_call()`` 的 ``--enable`` **只给**「装 unit 并启服务」的子命令
     （``install`` / ``finalize``）。``mark`` 只落完成标记 —— 它是 ``--skip-profile``
     收尾（9/9 complete）调用的那句，argparse **不认** ``--enable``：无条件追加会让
     「前 8 阶段全绿、venv 建好、install.json 已写」的最后一步以
     ``unrecognized arguments: --enable`` 收场（exit ≠ 0，看着像装失败）。
  ② ``--skip-profile`` **不带** ``--no-enable``（``ENABLE`` 默认 1，是常态路径而非边界）
     也必须 exit 0 且 ``.shepherd-bootstrap-complete`` 落盘。

分层（与仓内其他安装器用例同口径）
    默认（任意 CI）：从 ``install.sh`` 取出 ``service_unit_call()`` **真跑**它，配一个只
      打印 argv 的 stub 解释器 ⇒ 判据落在「参数组成」，不需要 venv / bundle / 网络。
    落盘级（``SHEPHERD_INSTALL_E2E=1``）：真装一遍，看退出码与完成标记。

Design: docs/design/configuration.md（安装九阶段与收尾语义）
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"

#: 落盘级（真建 venv）用例要 bundle / uv（或网络）⇒ 默认不跑
E2E = bool(os.environ.get("SHEPHERD_INSTALL_E2E"))


# ══════════════════════════════════════════════════════════════════════
# 取函数 · extract（判据对象 = 安装器里**同一份**实现，不是重写一遍）
# ══════════════════════════════════════════════════════════════════════


def _extract_function(src: str, name: str) -> str:
    """从安装器源码里取出 bash 函数 ``name`` 的原文（含定义行）。

    取原文而不是在测试里重抄一份逻辑：重抄的那份改不改都不影响安装器 —— 那就不叫判据。
    """
    lines = src.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if re.match(rf"^{re.escape(name)}\(\)\s*\{{", line)),
        None,
    )
    assert start is not None, f"install.sh 里找不到函数 {name}（判据失去对象）"
    body = [lines[start]]
    if lines[start].rstrip().endswith("}"):        # 单行函数
        return "\n".join(body)
    for line in lines[start + 1:]:
        body.append(line)
        if line.rstrip() == "}":                   # 顶层右花括号 ⇒ 函数结束
            return "\n".join(body)
    raise AssertionError(f"函数 {name} 未闭合（取函数失败）")


SERVICE_UNIT_CALL = _extract_function(INSTALL_SH.read_text(encoding="utf-8"), "service_unit_call")


def _service_unit_argv(action: str, *, enable: int, dry_run: int = 0) -> list[str]:
    """真跑 ``service_unit_call <action>``，返回它交给生成器的 argv。

    ``VENV_PY=/bin/echo`` ⇒ 函数体最后那句 ``"$VENV_PY" "${args[@]}"`` 把参数原样打印出来。
    """
    script = "\n".join(
        [
            "set -uo pipefail",
            "PROFILE=demo",
            "INSTALL_DIR=/inst",
            "VENV=/inst/.venv",
            "SHEPHERD_HOME=/sh",
            "UNIT_DIR=/units",
            "HOME=/h",
            "VENV_PY=/bin/echo",
            f"ENABLE={enable}",
            f"DRY_RUN={dry_run}",
            SERVICE_UNIT_CALL,
            f"service_unit_call {action}",
        ]
    )
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout.split()


# ══════════════════════════════════════════════════════════════════════
# ① `--enable` 只属于 install / finalize —— mark 拿到它必然崩
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("enable", [1, 0])
@pytest.mark.parametrize("dry_run", [0, 1])
def test_mark_never_receives_enable(enable, dry_run):
    """``mark`` 只落完成标记：任何开关组合下都不许出现 ``--enable``。

    这条正是 ``--skip-profile`` 收尾的调用形态（``ENABLE`` 默认 1）—— 带上就是
    ``python -m shepherd.deploy.service_unit: error: unrecognized arguments: --enable``。
    """
    argv = _service_unit_argv("mark", enable=enable, dry_run=dry_run)
    assert argv[:3] == ["-m", "shepherd.deploy.service_unit", "mark"], argv
    assert "--enable" not in argv, f"mark 收到了它不认识的 --enable: {argv}"


@pytest.mark.parametrize("action", ["install", "finalize"])
def test_install_and_finalize_still_enable(action):
    """需要启服务的两个 action 语义不变：``ENABLE=1`` ⇒ 带 ``--enable``。"""
    argv = _service_unit_argv(action, enable=1)
    assert argv[:3] == ["-m", "shepherd.deploy.service_unit", action], argv
    assert "--enable" in argv, argv


@pytest.mark.parametrize("action", ["install", "finalize"])
def test_install_and_finalize_respect_no_enable(action):
    """``--no-enable`` 仍是「只落单元、不启动」：不带 ``--enable``。"""
    argv = _service_unit_argv(action, enable=0)
    assert "--enable" not in argv, argv


# ══════════════════════════════════════════════════════════════════════
# ② 落盘级：`--skip-profile` 无论带不带 `--no-enable` 都要走完 9/9
# ══════════════════════════════════════════════════════════════════════


def _run_install(tmp_path: Path, *args: str, timeout: int = 900):
    """在**隔离 HOME**（+ 隔离 SHEPHERD_HOME / --dir / --unit-dir）里真跑安装器。

    以 ``setsid``（无控制终端）形态跑：用例判的是「非交互」形态的退出码，不能被向导拦住。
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
    cmd = [
        "bash", str(INSTALL_SH), *args,
        "--dir", str(tmp_path / "repo"),
        "--unit-dir", str(tmp_path / "units"),
        "--allow-foreign-home",                       # 隔离 HOME 必然 foreign：静默放行
    ]
    if shutil.which("setsid"):
        cmd = ["setsid", "-w", *cmd]
    proc = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        check=False, env=env, timeout=timeout,
    )
    return proc, home


@pytest.mark.skipif(not E2E, reason="落盘级要建 venv（bundle / uv）⇒ 设 SHEPHERD_INSTALL_E2E=1 才跑")
@pytest.mark.parametrize(
    "extra",
    [
        pytest.param((), id="enable-default"),        # ENABLE 默认 1 —— 本卡主判据
        pytest.param(("--no-enable",), id="no-enable"),  # 回归：既有路径不许坏
    ],
)
def test_skip_profile_completes_with_or_without_no_enable(tmp_path, extra):
    """``--skip-profile`` ⇒ 9/9 收尾成功、完成标记落盘（两种 ENABLE 形态都要）。"""
    proc, home = _run_install(tmp_path, "--skip-profile", "--no-link", *extra)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert "unrecognized arguments" not in out, out[-4000:]
    assert "❌ 安装失败" not in out, out[-4000:]

    marker = home / ".shepherd" / ".shepherd-bootstrap-complete"
    assert marker.is_file(), out[-4000:]
    # 标记里钉了这次装的形态（venv 已建好才谈得上「只差一个标记」）
    assert (tmp_path / "repo" / ".venv").is_dir(), out[-4000:]
