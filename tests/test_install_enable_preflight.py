"""安装器 enable 前置预检 · **实跑** install.sh 的四场景（离线 · 模拟 HOME）。

判据（对齐「飞书凭据双模型收口」卡 §2 与验收标准 2）：

  S1 —— key 与 creds 都缺 ⇒ **不 enable**，输出列明**两项**缺什么（不是只说 key）
  S2 —— key **只在** ``profile.env``、creds 齐全 ⇒ **能 enable**
        （修复前：被误判成「没 key」，明明配好了却不启用）
  S3 —— key 齐、creds 缺 ⇒ **不 enable**（修复前：照 enable，网关随即崩在
        ``FileNotFoundError: feishu-creds.json`` 并无限重启）
  S4 —— 全齐 ⇒ enable

全部场景 rc 均为 0：缺值是部署侧的事，不是安装失败。

怎么做到「离线实跑」
    九阶段里有网络依赖的只有 repository（取代码）与 python-deps（装依赖）。这里造一个
    **已就位**的最小世界，让它们变成幂等早退：
      · ``--dir`` 指向 tmp 里的 git 检出（自带 ``.venv/bin/python`` 与 ``uv.lock``）；
      · ``PATH`` 前置假 ``uv``（``uv sync`` 只验退出码）、假 ``systemctl``（把调用
        记进日志，判据落在**真调用记录**上）、假 ``systemd-analyze`` / ``loginctl``；
      · ``HOME`` / ``SHEPHERD_HOME`` / ``--unit-dir`` 全部重定向到 tmp（不碰真机）。
    ⇒ 跑的是**生产脚本本体**（每一行都真执行），只是外部世界被打桩。

Design: docs/design/configuration.md §7.2
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
PROFILE = "demo"
UNIT_NAME = f"shepherd-{PROFILE}.service"
MODEL_KEY = "SHEPHERD_API_KEY"
SENTINEL_KEY = "sk-SENTINEL-MODEL-KEY-3a1f"
SENTINEL_ID = "cli_SENTINEL_ID_3a1f"
SENTINEL_SECRET = "SENTINEL_SECRET_3a1f"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · 一个「已就位」的离线世界
# ══════════════════════════════════════════════════════════════════════


def _shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write(path: Path, text: str, perm: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, perm)
    return path


def _world(tmp_path: Path) -> dict:
    """造世界并返回句柄（repo / home / shepherd_home / unit_dir / systemctl 日志 / env）。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    shepherd_home = home / ".shepherd"
    profile_dir = shepherd_home / "profiles" / PROFILE
    repo = tmp_path / "repo"
    unit_dir = tmp_path / "units"

    # ① 最小检出：生成器只校验「目录在 + 网关入口在」，故 stub 即可
    _write(repo / "src" / "shepherd" / "gateway" / "run_feishu.py", "# stub\n", 0o644)
    _write(repo / "scripts" / "startup_notify.py", "# stub\n", 0o644)
    _write(repo / "uv.lock", "", 0o644)
    _write(repo / "pyproject.toml", '[project]\nname = "shepherd"\nversion = "0.0.0"\n', 0o644)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-qm", "init"],
        check=True,
    )
    # ② 落点解释器（真能 import shepherd）+ CLI 入口（profile validate 要用）
    _shim(repo / ".venv" / "bin" / "python", f'exec "{sys.executable}" "$@"')
    _shim(repo / ".venv" / "bin" / "shepherd", f'exec "{sys.executable}" -m shepherd.cli "$@"')

    # ③ 身份与 env 骨架（安装器「已存在则不覆盖」的那两处）
    (profile_dir).mkdir(parents=True, exist_ok=True)
    cfg = {
        "profile": {"id": PROFILE, "name": "Demo"},
        "model": {"provider": "deepseek", "default": "test-model",
                  "api_key_env": MODEL_KEY},
        "deployment": {
            "gateway_mode": "standalone",
            "platforms": ["feishu"],
            "feishu": {"app_id_env": "FEISHU_APP_ID", "app_secret_env": "FEISHU_APP_SECRET"},
        },
    }
    _write(profile_dir / "profile.yaml",
           yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), 0o644)
    _write(profile_dir / "profile.env", "FEISHU_APP_ID=\nFEISHU_APP_SECRET=\n")
    _write(shepherd_home / "shared.env", f"{MODEL_KEY}=\nSHEPHERD_WORKSPACE=\n")

    # ④ 打桩工具（判据落在真调用记录上）
    bin_dir = tmp_path / "bin"
    log = tmp_path / "systemctl.log"
    _shim(bin_dir / "uv", 'if [ "$1" = "--version" ]; then echo "uv 0.0.0"; fi\nexit 0')
    _shim(bin_dir / "systemctl", f'printf "%s\\n" "$*" >> "{log}"\nexit 0')
    _shim(bin_dir / "systemd-analyze", "exit 0")
    _shim(bin_dir / "loginctl", "exit 0")

    env = {k: v for k, v in os.environ.items()
           if not k.startswith("SHEPHERD_") and k != "PYTHONPATH"}
    env.update({
        "HOME": str(home),
        "SHEPHERD_HOME": str(shepherd_home),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "SHEPHERD_INSTALL_LANG": "zh",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
    })
    return {
        "home": home,
        "shepherd_home": shepherd_home,
        "profile_dir": profile_dir,
        "repo": repo,
        "unit_dir": unit_dir,
        "log": log,
        "env": env,
    }


def _run(world: dict) -> subprocess.CompletedProcess:
    """在隔离世界里真跑安装器（离线；无控制终端）。"""
    if shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")
    inner = (
        f"bash {shlex_quote(str(INSTALL_SH))} --profile {PROFILE} --model test-model "
        f"--dir {shlex_quote(str(world['repo']))} "
        f"--unit-dir {shlex_quote(str(world['unit_dir']))} --allow-foreign-home"
    )
    proc = subprocess.run(
        ["setsid", "-w", "bash", "-c", inner],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env=world["env"],
        timeout=600,
    )
    return proc


def shlex_quote(text: str) -> str:
    import shlex

    return shlex.quote(text)


def _enable_calls(world: dict) -> list[str]:
    log = world["log"]
    if not log.exists():
        return []
    return [ln for ln in log.read_text().splitlines() if "enable" in ln]


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


# ══════════════════════════════════════════════════════════════════════
# S1 · key 与 creds 都缺 ⇒ 不 enable，两项都列出来
# ══════════════════════════════════════════════════════════════════════


def test_missing_key_and_creds_skips_enable_and_lists_both(tmp_path):
    world = _world(tmp_path)
    proc = _run(world)
    out = _out(proc)
    assert proc.returncode == 0, out[-4000:]
    # 单元照落盘
    assert (world["unit_dir"] / UNIT_NAME).is_file(), out[-4000:]
    # 不 enable
    assert _enable_calls(world) == []
    assert "不 enable" in out
    # 两项都列出来（旧门只会说 key 那一项）
    assert MODEL_KEY in out and "未找到飞书凭据" in out, out[-4000:]
    assert "补法" in out
    assert f"systemctl --user enable --now {UNIT_NAME}" in out


# ══════════════════════════════════════════════════════════════════════
# S2 · key 只在 profile.env + creds 齐全 ⇒ 能 enable（修复前会漏 enable）
# ══════════════════════════════════════════════════════════════════════


def test_key_in_profile_env_only_with_creds_enables(tmp_path):
    world = _world(tmp_path)
    _write(
        world["profile_dir"] / "profile.env",
        f"{MODEL_KEY}={SENTINEL_KEY}\n"
        f"FEISHU_APP_ID={SENTINEL_ID}\nFEISHU_APP_SECRET={SENTINEL_SECRET}\n",
    )
    proc = _run(world)
    out = _out(proc)
    assert proc.returncode == 0, out[-4000:]
    assert "不 enable" not in out
    calls = _enable_calls(world)
    assert calls, f"应 enable: {out[-4000:]}"
    assert set(calls) == {f"--user enable --now {UNIT_NAME}"}
    # 红线：凭据值不上屏
    assert SENTINEL_SECRET not in out and SENTINEL_KEY not in out


# ══════════════════════════════════════════════════════════════════════
# S3 · key 齐、creds 缺 ⇒ 不 enable（修复前会 enable 然后崩）
# ══════════════════════════════════════════════════════════════════════


def test_missing_creds_only_skips_enable(tmp_path):
    world = _world(tmp_path)
    _write(world["shepherd_home"] / "shared.env", f"{MODEL_KEY}={SENTINEL_KEY}\n")
    proc = _run(world)
    out = _out(proc)
    assert proc.returncode == 0, out[-4000:]
    assert (world["unit_dir"] / UNIT_NAME).is_file()
    assert _enable_calls(world) == []
    assert "不 enable" in out
    assert "未找到飞书凭据" in out and "feishu-creds-demo.json" in out, out[-4000:]
    # 模型 key 那一项是过的（不能连坐）
    assert "[preflight] ✅ 模型 key" in out, out[-4000:]


# ══════════════════════════════════════════════════════════════════════
# S4 · 全齐 ⇒ enable
# ══════════════════════════════════════════════════════════════════════


def test_all_present_enables(tmp_path):
    world = _world(tmp_path)
    _write(world["shepherd_home"] / "shared.env", f"{MODEL_KEY}={SENTINEL_KEY}\n")
    _write(
        world["shepherd_home"] / f"feishu-creds-{PROFILE}.json",
        json.dumps({"app_id": SENTINEL_ID, "app_secret": SENTINEL_SECRET}),
    )
    proc = _run(world)
    out = _out(proc)
    assert proc.returncode == 0, out[-4000:]
    assert "不 enable" not in out
    calls = _enable_calls(world)
    assert calls and set(calls) == {f"--user enable --now {UNIT_NAME}"}, out[-4000:]
    assert "三项全过" in out, out[-4000:]


# ══════════════════════════════════════════════════════════════════════
# S5 · 解释器跑不起来（预检自己都起不来）⇒ 不 enable，且不把 traceback
#      当成「缺哪项」丢给人看
# ══════════════════════════════════════════════════════════════════════


def test_broken_interpreter_skips_enable_and_names_the_interpreter(tmp_path):
    world = _world(tmp_path)
    _write(world["shepherd_home"] / "shared.env", f"{MODEL_KEY}={SENTINEL_KEY}\n")
    _write(
        world["shepherd_home"] / f"feishu-creds-{PROFILE}.json",
        json.dumps({"app_id": SENTINEL_ID, "app_secret": SENTINEL_SECRET}),
    )
    # 落点解释器「跑得动安装器其它调用、但 import shepherd 挂了」：只对预检模块失败
    _shim(
        world["repo"] / ".venv" / "bin" / "python",
        'case "$*" in\n'
        f'  *enable_preflight*) echo "ModuleNotFoundError: No module named \'shepherd\'" >&2; exit 1 ;;\n'
        'esac\n'
        f'exec "{sys.executable}" "$@"',
    )
    proc = _run(world)
    out = _out(proc)
    assert proc.returncode == 0, out[-4000:]
    assert (world["unit_dir"] / UNIT_NAME).is_file()
    assert _enable_calls(world) == []
    assert "前置预检**跑不起来**" in out or "前置预检" in out, out[-4000:]
    assert "框架解释器" in out, out[-4000:]
    assert "不 enable" in out
