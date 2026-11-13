"""doctor C4「飞书凭据引用」· 三态实跑（env / json / none）。

为什么要重写这一组
    旧 C4 只看 ``profile.env`` 里 ``app_id_env`` 那一行**有没有值**，而网关根本不读
    那一行 —— 它读的是 systemd 注进来的**环境变量**或**凭据 JSON**。于是出现两种假结论：
      · 值在 ``feishu-creds-<profile>.json`` 里 ⇒ 报「没值」；
      · 值在 ``profile.env`` 里但对不上网关实际读的键 ⇒ 报 OK，网关却崩。
    现在 C4 走运行期同一个 resolver（经框架解释器），按**来源**报告。

判据：``[OK] C4 … 来源=环境变量 …`` / ``[OK] C4 … 来源=凭据文件 …`` /
      ``[FAIL] C4 …``（文案写清网关只认哪两种形态）。

夹具复用 ``tests/test_install_doctor.py`` 的那一套（不另造第二份实例形态）。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_install_doctor import (
    SENTINEL,
    _checkout_with_venv,
    _healthy_world,
    _out,
    _run_doctor,
    _write_env,
    _write_profile_yaml,
)


def _c4_line(proc) -> str:
    for ln in _out(proc).splitlines():
        if ln.startswith(("[OK]", "[WARN]", "[FAIL]")) and " C4 飞书凭据引用 " in ln:
            return ln
    raise AssertionError(f"输出里没有 C4 行:\n{_out(proc)}")


def test_c4_reports_env_source(tmp_path):
    """值在 profile.env（经 systemd 注入环境）⇒ OK，并注明来源=环境变量。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _c4_line(proc)
    assert line.startswith("[OK]"), line
    assert "来源=环境变量 FEISHU_APP_ID" in line, line
    # 红线：值不上屏
    assert SENTINEL not in _out(proc)


def test_c4_reports_json_source(tmp_path):
    """环境为空但凭据 JSON 在 ⇒ OK（旧判据会在这里误报 FAIL）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        ["FEISHU_APP_ID=", "FEISHU_APP_SECRET="],
    )
    creds = shepherd_home / "feishu-creds-demo.json"
    creds.write_text(json.dumps({"app_id": SENTINEL, "app_secret": "dummy"}))
    os.chmod(creds, 0o600)

    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _c4_line(proc)
    assert line.startswith("[OK]"), line
    assert "来源=凭据文件" in line and str(creds) in line, line


def test_c4_fails_when_gateway_cannot_read_credentials(tmp_path):
    """两种形态都没有 ⇒ FAIL，文案写清「网关只认哪两种形态」+ 补法。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        ["FEISHU_APP_ID=", "FEISHU_APP_SECRET="],
    )
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _c4_line(proc)
    assert line.startswith("[FAIL]"), line
    assert "feishu-creds-demo.json" in line and "feishu-creds.json" in line, line
    fix_line = [
        ln for ln in _out(proc).splitlines()
        if "修复:" in ln and "profile.env" in ln
    ]
    assert fix_line, _out(proc)
    assert proc.returncode == 1


def test_c4_non_feishu_instance_stays_ok(tmp_path):
    """未声明 ``deployment.feishu`` ⇒ 保持既有 OK 分支（非飞书实例无需飞书凭据）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(shepherd_home, "demo", role="platform-admin", app_id_env="")
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _c4_line(proc)
    assert line.startswith("[OK]"), line
    assert "非飞书实例" in line, line
