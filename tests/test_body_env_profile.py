"""执行体启动器按 SHEPHERD_PROFILE 补载 profile.env · per-profile env loading.

卡片：P1 执行体读不到自定义模型端点 —— `shepherd-body-launch` 补载
`<SHEPHERD_HOME>/profiles/<SHEPHERD_PROFILE>/profile.env`。

为什么这条要用例（而不是看一眼脚本）：执行体单元是 `shepherd-body@.service`，
`%i` 是**执行体名**（imprint / review）而不是 profile id，所以 systemd 侧写不出
`EnvironmentFile=.../profiles/<id>/profile.env`；补载只能发生在启动器里。它一旦
没生效，症状是「主对话正常、刻印/复盘 401/404」，而任何一种行为测试都直接跑
`python -m shepherd.process.execution_body`（绕过启动器）—— 静默漏掉。

判据不是「脚本里有 source」，而是**真起子进程**读回来它真的导出的环境：
`SHEPHERD_BODY_PYTHON` 指向一个桩解释器（对 `-c 'import ...'` 返回 0，对 `-m ...`
把相关键打到 stdout），于是断言落在「子进程真的看见了什么」上。

四条验收（正样本 / 负样本 ×2 / 回归）＋ 两条现状不变的旁证（退出码 2 的两条路）。
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LAUNCHER = REPO / "deploy" / "systemd" / "shepherd-body-launch"
PROBE_PROFILE = "probe"
BASE_URL = "http://127.0.0.1:8000/v1"
INHERITED_URL = "http://inherited.example:9999/v1"

#: 桩解释器：`-c`（启动器的 import 自证）恒 0；`-m`（真起执行体）把环境打出来。
#: 只有测试桩允许把 env 值打到 stdout —— 生产脚本一个值都不许打。
STUB = """#!/bin/sh
if [ "${1:-}" = "-c" ]; then
    exit "${STUB_IMPORT_FAIL:-0}"
fi
printf 'BASE_URL=%s\\n' "${SHEPHERD_BASE_URL:-<unset>}"
printf 'API_STYLE=%s\\n' "${SHEPHERD_API_STYLE:-<unset>}"
printf 'PROFILE=%s\\n' "${SHEPHERD_PROFILE:-<unset>}"
printf 'ARGS=%s\\n' "$*"
exit 0
"""


def _write_stub(path: Path) -> Path:
    path.write_text(STUB, encoding="utf-8")
    path.chmod(0o755)
    return path


def _profile_env(home: Path, *, body: str, mode: int = 0o600) -> Path:
    """造 `<home>/profiles/<probe>/profile.env`（默认 600，与安装器一致）。"""
    pdir = home / "profiles" / PROBE_PROFILE
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / "profile.env"
    path.write_text(body, encoding="utf-8")
    path.chmod(mode)
    return path


def _run(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(LAUNCHER), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )


def _base_env(tmp_path: Path, stub: Path, **overrides: str | None) -> dict:
    """干净环境：不继承调用者的 SHEPHERD_* （否则断言会被宿主环境弄假绿）。"""
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("SHEPHERD_")
    }
    env["HOME"] = str(tmp_path / "home")
    env["SHEPHERD_BODY_PYTHON"] = str(stub)
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


@pytest.fixture
def stub(tmp_path) -> Path:
    return _write_stub(tmp_path / "python-stub")


# ── 正样本 · the happy path ─────────────────────────────────────────────


def test_profile_env_is_sourced_and_reaches_the_body_process(tmp_path, stub):
    """SHEPHERD_PROFILE=probe ⇒ profile.env 里的模型端点**真的**进了子进程环境。"""
    home = tmp_path / "shepherd-home"
    _profile_env(
        home,
        body=(
            "# 安装器骨架\n"
            f"SHEPHERD_BASE_URL={BASE_URL}\n"
            "SHEPHERD_API_STYLE=anthropic\n"
        ),
    )
    env = _base_env(
        tmp_path, stub, SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=PROBE_PROFILE,
    )

    done = _run(env, "run", "imprint")

    assert done.returncode == 0, done.stderr
    assert f"BASE_URL={BASE_URL}" in done.stdout, done.stdout
    assert "API_STYLE=anthropic" in done.stdout, done.stdout
    assert "ARGS=-m shepherd.process.execution_body run imprint" in done.stdout, (
        "启动器必须把 CLI 参数原样转发：" + done.stdout
    )
    assert "profile.env" not in done.stderr, (
        "正常加载不该有 WARN：" + done.stderr
    )


def test_shepherd_home_falls_back_to_home_dot_shepherd(tmp_path, stub):
    """SHEPHERD_HOME 未设 ⇒ 按 `${SHEPHERD_HOME:-$HOME/.shepherd}` 找同一份文件。"""
    home = tmp_path / "home" / ".shepherd"
    _profile_env(home, body=f"SHEPHERD_BASE_URL={BASE_URL}\n")
    env = _base_env(tmp_path, stub, SHEPHERD_PROFILE=PROBE_PROFILE)  # 无 SHEPHERD_HOME

    done = _run(env, "run", "review")

    assert done.returncode == 0, done.stderr
    assert f"BASE_URL={BASE_URL}" in done.stdout, done.stdout


# ── 负样本 1 · 权限不合格 ⇒ 不加载 ＋ 一行 WARN ＋ 照常退出 ────────────


def test_world_writable_profile_env_is_refused_with_one_warn(tmp_path, stub):
    """666 ⇒ 不 source、stderr 一行 WARN（带路径与原因）、进程仍正常退出。"""
    home = tmp_path / "shepherd-home"
    path = _profile_env(
        home, body=f"SHEPHERD_BASE_URL={BASE_URL}\n", mode=0o666,
    )
    env = _base_env(
        tmp_path, stub, SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=PROBE_PROFILE,
    )

    done = _run(env, "run", "imprint")

    assert done.returncode == 0, "权限问题不得让执行体起不来：" + done.stderr
    assert "BASE_URL=<unset>" in done.stdout, "可写文件里的值一个都不许进环境"
    assert "profile.env" in done.stderr and str(path) in done.stderr, done.stderr
    assert "可写" in done.stderr, done.stderr
    warnings = [ln for ln in done.stderr.splitlines() if "profile.env" in ln]
    assert len(warnings) == 1, f"WARN 只许一行：{warnings}"


def test_group_writable_profile_env_is_refused(tmp_path, stub):
    """664 也算不合格（group 可写 = 同组进程可改端点与凭据）。"""
    home = tmp_path / "shepherd-home"
    _profile_env(home, body=f"SHEPHERD_BASE_URL={BASE_URL}\n", mode=0o664)
    env = _base_env(
        tmp_path, stub, SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=PROBE_PROFILE,
    )

    done = _run(env, "run", "imprint")

    assert done.returncode == 0, done.stderr
    assert "BASE_URL=<unset>" in done.stdout, done.stdout
    assert "profile.env" in done.stderr, done.stderr


def test_read_only_for_group_and_other_is_accepted(tmp_path, stub):
    """640 / 400 这类「non-writable」不该被误杀 —— 守的是写位，不是读位。"""
    home = tmp_path / "shepherd-home"
    _profile_env(home, body=f"SHEPHERD_BASE_URL={BASE_URL}\n", mode=0o640)
    env = _base_env(
        tmp_path, stub, SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=PROBE_PROFILE,
    )

    done = _run(env, "run", "imprint")

    assert done.returncode == 0, done.stderr
    assert f"BASE_URL={BASE_URL}" in done.stdout, done.stdout
    assert "profile.env" not in done.stderr, done.stderr


# ── 负样本 2 · 文件不存在 ⇒ 静默跳过 ───────────────────────────────────


def test_missing_profile_env_is_silent_and_harmless(tmp_path, stub):
    """profile.env 不存在 ⇒ 正常执行、无 WARN（保持今天的可用性）。"""
    home = tmp_path / "shepherd-home"
    home.mkdir()
    env = _base_env(
        tmp_path, stub, SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=PROBE_PROFILE,
    )

    done = _run(env, "run", "imprint")

    assert done.returncode == 0, done.stderr
    assert done.stderr == "", f"文件不存在不该有任何输出：{done.stderr!r}"
    assert "BASE_URL=<unset>" in done.stdout, done.stdout
    assert "ARGS=-m shepherd.process.execution_body run imprint" in done.stdout, done.stdout


# ── 回归 · 不设 SHEPHERD_PROFILE ⇒ 与今天一致 ──────────────────────────


def test_without_shepherd_profile_nothing_is_sourced(tmp_path, stub):
    """无 SHEPHERD_PROFILE ⇒ 即便同名文件存在也不加载，环境原样传给执行体。"""
    home = tmp_path / "shepherd-home"
    _profile_env(home, body=f"SHEPHERD_BASE_URL={BASE_URL}\n", mode=0o600)
    env = _base_env(
        tmp_path, stub,
        SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=None, SHEPHERD_BASE_URL=INHERITED_URL,
    )

    done = _run(env, "run", "review")

    assert done.returncode == 0, done.stderr
    assert f"BASE_URL={INHERITED_URL}" in done.stdout, (
        "不设 profile 时不许去 source 任何 profile.env：" + done.stdout
    )
    assert done.stderr == "", done.stderr


def test_profile_env_overrides_values_from_the_unit_environment(tmp_path, stub):
    """profile.env 覆盖 unit 里先给的值（与 systemd EnvironmentFile 后者覆盖一致）。"""
    home = tmp_path / "shepherd-home"
    _profile_env(home, body=f"SHEPHERD_BASE_URL={BASE_URL}\n")
    env = _base_env(
        tmp_path, stub, SHEPHERD_HOME=str(home), SHEPHERD_PROFILE=PROBE_PROFILE,
        SHEPHERD_BASE_URL=INHERITED_URL,
    )

    done = _run(env, "run", "imprint")

    assert done.returncode == 0, done.stderr
    assert f"BASE_URL={BASE_URL}" in done.stdout, done.stdout


# ── 现状不变 · 退出码语义 ------------------------------------------------


def test_interpreter_resolution_and_exit_code_2_are_unchanged(tmp_path):
    """解释器不存在 ⇒ 仍是退出码 2（单元靠它不进退避重启环）。"""
    env = _base_env(tmp_path, tmp_path / "python-stub", SHEPHERD_BODY_PYTHON=None)
    env["SHEPHERD_BODY_PYTHON"] = str(tmp_path / "no-such-interpreter")

    done = _run(env, "run", "imprint")

    assert done.returncode == 2, done.stderr
    assert "解释器不可用" in done.stderr, done.stderr


def test_import_self_check_failure_is_still_exit_code_2(tmp_path, stub):
    """解释器在、但 import 不了本仓库 ⇒ 仍是退出码 2，且不 exec 执行体。"""
    env = _base_env(tmp_path, stub, STUB_IMPORT_FAIL="1")

    done = _run(env, "run", "imprint")

    assert done.returncode == 2, done.stderr
    assert "shepherd not importable" in done.stderr, done.stderr
    assert done.stdout == "", "自证失败时不许再起执行体：" + done.stdout


def test_launcher_stays_posix_sh_and_executable():
    """脚本是 `#!/bin/sh`（不许 bash-only 语法），且保持可执行。"""
    text = LAUNCHER.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n"), text.splitlines()[0]
    assert "[[ " not in text and "function " not in text, "POSIX sh 里没有这些"
    assert "set -a" in text and 'set +a' in text, "source 必须配 set -a/-+a 才导出"
    assert os.stat(LAUNCHER).st_mode & stat.S_IXUSR, f"启动器丢了可执行位：{LAUNCHER}"
    out = subprocess.run(
        ["dash", "-n", str(LAUNCHER)], capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stderr
