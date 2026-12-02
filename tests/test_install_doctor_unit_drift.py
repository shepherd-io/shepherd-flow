"""doctor D5c · 单元**产物**漂移（逐 profile：名字 + ExecStartPost 解释器）。

设计对齐：[`docs/design/configuration.md`](../docs/design/configuration.md) §7.2 / §7.6。

2026-12 的第二例「生成器对、线上产物错」：线上六个网关单元全叫
``shepherd-<p>-gateway.service``，生成器按角色产出 ``shepherd-<p>.service``；
而当时的验收只在**一个** profile（管理员）上跑过 —— **单 profile 验收覆盖不到
命名分叉**。所以 D5c 的判据是**扫全部 profile**。

本文件钉住四件事：

  ① 线上是历史命名 ⇒ ``[WARN] D5c 单元产物`` + 一条 ``install --dry-run`` 预览命令
     （**不是 FAIL**：restart 已按候选表认得它，不挡主通道）
  ② 全部一致 ⇒ ``[OK]``，并报「N 个 profile 一致」
  ③ **跨 profile**：doctor 跑的是 A 身份，B 身份的漂移同样被看见（本卡的核心）
  ④ **只读**：判完 unit 目录逐字节不变

全部用例在隔离 ``HOME`` + 临时 ``--unit-dir`` 里跑真 doctor。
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
    _write_profile_yaml,
    _write_unit,
)

LABEL = "D5c 单元产物"


def _doctor(tmp_path: Path, checkout: Path, home: Path, unit_dir: Path, profile: str = "demo"):
    return _run_doctor(
        tmp_path,
        "--profile",
        profile,
        "--dir",
        checkout,
        "--unit-dir",
        unit_dir,
        home=home,
    )[0]


def _sha(unit_dir: Path) -> dict:
    return {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(unit_dir.rglob("*"))
        if p.is_file()
    }


def _standard_world(tmp_path: Path) -> tuple[Path, Path, Path]:
    """一个**非管理员**身份的实例：``shepherd-demo.service``（生成器产物名）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(shepherd_home, "demo")  # 无 role ⇒ 普通命名
    (unit_dir / "shepherd-listener.service").unlink()
    _write_unit(unit_dir, "shepherd-demo.service", "demo", home, shepherd_home=shepherd_home)
    return home, shepherd_home, unit_dir


def test_consistent_unit_names_are_ok(tmp_path):
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _standard_world(tmp_path)
    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert "1 个 profile" in line
    assert proc.returncode == 0, _out(proc)


def test_legacy_gateway_suffix_is_warned_with_dry_run(tmp_path):
    """线上是历史命名 ⇒ WARN + 预览命令；**永不 FAIL**（restart 已认这个形态）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _standard_world(tmp_path)
    (unit_dir / "shepherd-demo.service").rename(unit_dir / "shepherd-demo-gateway.service")

    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[WARN]"), line
    assert "shepherd-demo-gateway.service" in line
    assert "shepherd-demo.service" in line
    out = _out(proc)
    assert "service_unit install" in out and "--dry-run" in out
    # D2 只判「角色说得通」⇒ 历史形态是 OK（风格漂移归 D5c）
    assert _line(proc, "D2 单元名与角色").startswith("[OK]"), _out(proc)
    assert proc.returncode == 0, _out(proc)


def test_drift_of_another_profile_is_seen(tmp_path):
    """**跨 profile**：doctor 跑 demo，另一个身份的历史命名单元同样被看见。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _standard_world(tmp_path)
    (shepherd_home / "profiles" / "other").mkdir(parents=True, exist_ok=True)
    _write_profile_yaml(shepherd_home, "other")
    _write_unit(unit_dir, "shepherd-other-gateway.service", "other", home,
                shepherd_home=shepherd_home)

    proc = _doctor(tmp_path, checkout, home, unit_dir)  # 只跑 demo
    line = _line(proc, LABEL)
    assert line.startswith("[WARN]"), line
    assert "other" in line and "shepherd-other-gateway.service" in line


def test_notify_interpreter_drift_is_also_caught(tmp_path):
    """名字对、``ExecStartPost`` 是系统解释器 ⇒ 也判 drift（与 D5b 同一根因）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _standard_world(tmp_path)
    unit = unit_dir / "shepherd-demo.service"
    kept = [ln for ln in unit.read_text().splitlines() if not ln.startswith("ExecStartPost=")]
    kept.append("ExecStartPost=/usr/bin/python3 scripts/startup_notify.py demo")
    unit.write_text("\n".join(kept) + "\n")

    proc = _doctor(tmp_path, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[WARN]"), line
    assert "ExecStartPost" in line


def test_check_is_read_only(tmp_path):
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _standard_world(tmp_path)
    (unit_dir / "shepherd-demo.service").rename(unit_dir / "shepherd-demo-gateway.service")
    before = _sha(unit_dir)

    _doctor(tmp_path, checkout, home, unit_dir)

    assert _sha(unit_dir) == before
