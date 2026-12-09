"""Installer language selection for Shepherd Flow."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
CJK = re.compile(r"[\u4e00-\u9fff]")


def _run(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(INSTALL_SH), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
        timeout=60,
    )


def test_default_language_is_english_when_no_signal(tmp_path):
    """No flag, no env, no interactive answer ⇒ English (not Chinese, not an error)."""
    env = {**os.environ}
    env.pop("SHEPHERD_INSTALL_LANG", None)
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--help"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "one-command installer" in proc.stdout
    assert "一键安装" not in proc.stdout


def test_english_help_uses_english():
    proc = _run("--lang", "en", "--help")
    assert proc.returncode == 0, proc.stderr
    assert "one-command installer" in proc.stdout
    assert "一键安装" not in proc.stdout


def test_chinese_help_keeps_chinese():
    proc = _run("--lang", "zh", "--help")
    assert proc.returncode == 0, proc.stderr
    assert "一键安装" in proc.stdout


def test_environment_can_select_english():
    proc = _run("--help", env={"SHEPHERD_INSTALL_LANG": "en"})
    assert proc.returncode == 0, proc.stderr
    assert "one-command installer" in proc.stdout


def test_invalid_language_exits_before_writing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    proc = _run(
        "--lang",
        "fr",
        "--help",
        env={
            "HOME": str(home),
            "SHEPHERD_HOME": str(home / ".shepherd"),
            "SHEPHERD_INSTALL_LANG": "",
        },
    )
    assert proc.returncode == 2
    assert "Invalid --lang" in proc.stderr
    assert not (home / ".shepherd").exists()


def test_empty_language_is_rejected():
    proc = _run("--lang=", "--help")
    assert proc.returncode == 2
    assert "Invalid --lang value: (empty)" in proc.stderr


def test_missing_language_value_is_rejected():
    """`--lang` 后面没有值 ⇒ 用法错误，不能原地打转。"""
    proc = _run("--lang")
    assert proc.returncode == 2
    assert "Invalid --lang value: (missing)" in proc.stderr


def test_english_dry_run_has_no_chinese_user_output(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    proc = _run(
        "--lang",
        "en",
        "--admin",
        "--model",
        "test-model",
        "--dry-run",
        "--no-enable",
        "--no-link",
        "--skip-flute",
        "--allow-foreign-home",
        env={
            "HOME": str(home),
            "SHEPHERD_HOME": str(home / ".shepherd"),
            "SHEPHERD_INSTALL_LANG": "",
        },
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output
    assert "Prerequisite check passed" in output
    assert "Optional components" in output
    assert not CJK.search(output), output
