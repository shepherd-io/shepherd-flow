"""doctor G 段 · 飞书域名可配置（``FEISHU_BASE_URL``）.

设计：``docs/design/configuration.md`` §7.1「飞书域名」。

判据与 test_install_doctor.py 里模型端点那一组同构：
  · **探哪个端口 / 要不要做 TLS** —— 假 ``getent`` / ``timeout`` / ``openssl``
    （PATH 前置）把真实调用记进日志，从**调用记录**读，不从输出里猜；
  · **认没认对域名** —— 输出里的「官方域名 / 自定义域名 host:port」，且路径不上屏；
  · **非法取值** —— ``[FAIL]`` 且点明原因 + 修正命令（不静默退回官方域名）。

夹具（``_healthy_world`` / ``_run_doctor`` / ``_write_env`` / ``_checkout_with_venv``）
全部复用 ``test_install_doctor.py`` 里的那一套 —— 不另造第二份实例形态。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_install_doctor import (  # noqa: E402
    SENTINEL,
    _checkout_with_venv,
    _healthy_world,
    _out,
    _run_doctor,
    _write_env,
)


def _probe_bin_all_ok(root: Path, log: Path) -> dict:
    """假 getent / timeout / openssl 全成功（= https 目标 DNS + TCP + TLS 全通）。"""
    bin_dir = root / "probebin_ok"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("getent", "timeout", "openssl"):
        path = bin_dir / name
        path.write_text(
            "#!/bin/sh\n"
            f"printf '{name} %s\n' \"$*\" >> \"$PROBE_LOG\"\nexit 0\n"
        )
        path.chmod(0o755)
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PROBE_LOG": str(log),
        # 外层 shell 的值不许漏进来（否则用例形态由运行者环境决定）
        "FEISHU_BASE_URL": "",
    }


def _feishu_g_line(proc: subprocess.CompletedProcess) -> str:
    """G 段里「飞书域名」那一行（模型端点那行在前，不能只取第一条 G）。"""
    for ln in _out(proc).splitlines():
        if ln.startswith(("[OK]", "[WARN]", "[FAIL]")) and " G 出站可达性 " in ln:
            if "官方域名" in ln or "自定义域名" in ln or "飞书域名" in ln:
                return ln
    raise AssertionError(f"输出里没有飞书域名的 G 行:\n{_out(proc)}")


def test_doctor_reports_official_feishu_domain_by_default(tmp_path):
    """不设 ``FEISHU_BASE_URL`` ⇒ 探官方域名 ``open.feishu.cn:443``（只给 host:port）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    log = tmp_path / "probe.log"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir,
        home=home, extra_env=_probe_bin_all_ok(tmp_path, log),
    )
    line = _feishu_g_line(proc)
    assert line.startswith("[OK]"), line
    assert "官方域名 open.feishu.cn:443" in line, line
    assert "/open-apis" not in line, f"只打印 host:port，路径不上屏: {line}"


def test_doctor_probes_custom_feishu_domain_with_tls(tmp_path):
    """``FEISHU_BASE_URL=https://open.larksuite.com/open-apis`` ⇒ 探 443 且做 TLS。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        [
            f"FEISHU_APP_ID={SENTINEL}",
            "FEISHU_APP_SECRET=dummy",
            "FEISHU_BASE_URL=https://open.larksuite.com/open-apis",
        ],
    )
    log = tmp_path / "probe.log"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir,
        home=home, extra_env=_probe_bin_all_ok(tmp_path, log),
    )
    line = _feishu_g_line(proc)
    assert line.startswith("[OK]"), line
    assert "自定义域名 open.larksuite.com:443" in line, line
    assert "/open-apis" not in line, f"只打印 host:port: {line}"
    calls = log.read_text()
    assert "/dev/tcp/open.larksuite.com/443" in calls, calls
    assert "-connect open.larksuite.com:443" in calls, calls


def test_doctor_probes_plain_http_feishu_domain_without_tls(tmp_path):
    """``http://127.0.0.1:9000/open-apis`` ⇒ 探 9000、**不**做 TLS 握手。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        [
            f"FEISHU_APP_ID={SENTINEL}",
            "FEISHU_APP_SECRET=dummy",
            "FEISHU_BASE_URL=http://127.0.0.1:9000/open-apis",
        ],
    )
    log = tmp_path / "probe.log"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir,
        home=home, extra_env=_probe_bin_all_ok(tmp_path, log),
    )
    line = _feishu_g_line(proc)
    assert line.startswith("[OK]"), line
    assert "自定义域名 127.0.0.1:9000" in line, line
    assert "未做 TLS" in line, line
    calls = log.read_text()
    assert "/dev/tcp/127.0.0.1/9000" in calls, calls
    assert "-connect 127.0.0.1:9000" not in calls, f"http 不该做 TLS: {calls}"


def test_doctor_fails_on_invalid_feishu_domain(tmp_path):
    """非法取值 ⇒ ``[FAIL]`` + 原因 + 修正命令（不静默退回官方域名）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        [
            f"FEISHU_APP_ID={SENTINEL}",
            "FEISHU_APP_SECRET=dummy",
            "FEISHU_BASE_URL=ftp://open.example.com/open-apis",
        ],
    )
    log = tmp_path / "probe.log"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir,
        home=home, extra_env=_probe_bin_all_ok(tmp_path, log),
    )
    line = _feishu_g_line(proc)
    assert line.startswith("[FAIL]"), line
    assert "飞书域名配置有误" in line, line
    assert "http" in line, f"要点明原因（必须以 http/https 开头）: {line}"
    assert "FEISHU_BASE_URL" in _out(proc), proc.stdout
    assert proc.returncode == 1, proc.returncode
