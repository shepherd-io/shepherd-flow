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
