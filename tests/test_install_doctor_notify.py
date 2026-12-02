"""doctor D5b · 启动播报解释器漂移（ExecStartPost ≠ venv 解释器）。

设计对齐：[`docs/design/configuration.md`](../docs/design/configuration.md) §7.2 / §7.6
—— 2026-12-03 的事故是「生成器对、产物错」：线上 unit 的 ``ExecStartPost`` 仍写系统
``/usr/bin/python3``，而 helper 的 import 链需要 venv 依赖 ⇒ 控制进程非零退出 ⇒
``Type=simple`` 的**整个单元 failed、主进程被杀**。生成器改对不等于产物改对，
只有读**已装产物**的漂移检查能发现。

本文件钉住四件事：

  ① 系统解释器 ⇒ ``[WARN] D5b 播报解释器`` + 一行可复制的修法（**不是 FAIL**：
     不挡网关启动，但必须被看见）
  ② drop-in「先清空再重设」⇒ ``[OK]``（按 systemd 语义合并，别把旧行也读进来）
  ③ venv 解释器（生成器产物）⇒ ``[OK]``
  ④ **只读**：判完前后 unit 逐字节不变（doctor 的纪律：只报，不修）

全部用例在隔离 ``HOME`` + 临时 ``--unit-dir`` 里跑真 doctor；落点用
``_checkout_with_venv``（自带可 ``import shepherd`` 的 ``.venv``）造，CI 上同样成立。
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_install_doctor import (  # noqa: E402
    _checkout_with_venv,
    _healthy_world,
    _line,
    _out,
    _run_doctor,
)

LABEL = "D5b 播报解释器"


def _gateway_unit(unit_dir: Path) -> Path:
    return unit_dir / "shepherd-listener.service"


def _set_exec_start_post(unit: Path, *commands: str) -> Path:
    """把 unit 的 ``ExecStartPost`` 行替换成给定命令（模拟旧产物 / 手改）。"""
    kept = [ln for ln in unit.read_text().splitlines() if not ln.startswith("ExecStartPost=")]
    kept += [f"ExecStartPost={cmd}" for cmd in commands]
    unit.write_text("\n".join(kept) + "\n")
    return unit


def _doctor(tmp_path: Path, checkout: Path, home: Path, unit_dir: Path):
    return _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )[0]


def _sha(unit_dir: Path) -> dict:
    return {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(unit_dir.rglob("*"))
        if p.is_file()
    }


def test_system_interpreter_is_warn_with_fix_command(tmp_path):
    """旧产物（系统 python3）⇒ WARN + 重渲染修法；**永不 FAIL**（不挡主通道）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    _set_exec_start_post(_gateway_unit(unit_dir), "/usr/bin/python3 scripts/startup_notify.py demo")

    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[WARN]"), line
    assert "/usr/bin/python3" in line
    assert str(checkout / ".venv" / "bin" / "python") in line
    # 修法要能直接抄：重渲染 + daemon-reload + 重启才生效
    out = _out(proc)
    assert "service_unit install" in out and "--force" in out and "daemon-reload" in out
    assert proc.returncode == 0, _out(proc)


def test_dropin_reset_counts_as_venv(tmp_path):
    """drop-in 先清空再重设 ⇒ 只认重设后的那条（线上止血形态）⇒ OK。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    unit = _set_exec_start_post(
        _gateway_unit(unit_dir), "/usr/bin/python3 scripts/startup_notify.py demo"
    )
    dropin_dir = Path(str(unit) + ".d")
    dropin_dir.mkdir()
    venv_py = checkout / ".venv" / "bin" / "python"
    (dropin_dir / "99-startup-notify-venv.conf").write_text(
        "[Service]\nExecStartPost=\n"
        f"ExecStartPost={venv_py} scripts/startup_notify.py demo\n"
    )

    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert "drop-in" in line


def test_venv_interpreter_is_ok_and_check_is_read_only(tmp_path):
    """生成器产物（venv 解释器）⇒ OK；判完 unit 逐字节不变（只读纪律）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    venv_py = checkout / ".venv" / "bin" / "python"
    _set_exec_start_post(
        _gateway_unit(unit_dir), f"{venv_py} scripts/startup_notify.py demo"
    )
    before = _sha(unit_dir)

    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert str(venv_py) in line
    assert _sha(unit_dir) == before


def test_legacy_named_unit_is_checked_where_it_lives(tmp_path):
    """历史命名的单元（``shepherd-demo-gateway.service``）也按**实际单元**判。

    身份由单元里声明的 ``SHEPHERD_PROFILE`` 认（D1），文件名是被检查的对象；漂移检查
    必须跟着「找到的那个单元」走 —— 否则历史命名的实例永远报「单元不存在」。
    D2（名字与角色）会如实 FAIL，与本项无关。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    legacy = unit_dir / "shepherd-demo-gateway.service"
    _gateway_unit(unit_dir).rename(legacy)
    venv_py = checkout / ".venv" / "bin" / "python"
    _set_exec_start_post(legacy, f"{venv_py} scripts/startup_notify.py demo")

    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert str(venv_py) in line
