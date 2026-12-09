"""安装期身份物料 —— handle 后缀 + 注册口令。

两件事在**安装时**问一次、之后只读：
  · `agent.handle_suffix` → `$SHEPHERD_HOME/shared.yaml`（同机所有 profile 共用后缀，
    即 `<profile><后缀>`；多机批量安装靠它互不冲突）；
  · 注册口令 → `$SHEPHERD_HOME/agent-invite`（0600，首次启动据此向牧笛注册）。

这组测试守的**契约**（比实现细节重要）：
  1. 只补不覆盖 —— 用户写过的值、注释、键序一个字不动；显式 `--force` 才覆盖。
  2. 零落盘 —— 直接给的值形状不对 ⇒ 在**任何写入之前**以 2 退出。
  3. 口令不回显 —— 屏幕、日志、`--help`、重跑提示里都不出现口令值（一律打码）。
  4. 只对完整安装路径生效 —— `doctor` 等平行路径不因环境变量里的脏值报错。
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "install.sh"
sys.path.insert(0, str(REPO / "src"))

from shepherd.deploy import agent_provisioning  # noqa: E402


# ── 安装器进程封装 ────────────────────────────────────────────────────────


def _clean_env(home: Path, **extra: str) -> dict:
    env = os.environ.copy()
    for k in ("SHEPHERD_HANDLE_SUFFIX", "SHEPHERD_AGENT_INVITE", "SHEPHERD_HOME", "SHEPHERD_INSTALL_LANG"):
        env.pop(k, None)
    env.update(
        {
            "HOME": str(home),
            "SHEPHERD_HOME": str(home / ".shepherd"),
            "SHEPHERD_INSTALL_LANG": "zh",   # 本文件断言中文 UX（默认已改为 en）
            "NO_COLOR": "1",
            "TERM": "dumb",
        }
    )
    env.update(extra)
    return env


def _run(home: Path, args: list[str], answers: list[str] | None = None, **env_extra: str):
    """跑安装器。`answers` 走 **fd 3**（不是 stdin）—— 与真实向导同一条通道。"""
    cmd = ["bash", str(SCRIPT), *args]
    if answers is None:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, env=_clean_env(home, **env_extra)
        )
    ans = home / "answers.txt"
    ans.write_text("\n".join(answers) + "\n", encoding="utf-8")
    wrapped = ["bash", "-c", 'ans="$1"; shift; "$@" 3<"$ans"', "_", str(ans), *cmd]
    return subprocess.run(
        wrapped, capture_output=True, text=True, timeout=180, env=_clean_env(home, **env_extra)
    )


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


# ── shared.yaml 定点写入（Python 模块）────────────────────────────────────


def test_fresh_file_creates_agent_block(tmp_path: Path) -> None:
    path = tmp_path / "shared.yaml"
    result = agent_provisioning.ensure_handle_suffix(str(path), "-a")
    assert result["action"] == "added"
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "agent": {"handle_suffix": "-a"}
    }
    assert agent_provisioning.read_handle_suffix(str(path)) == (True, "-a")


def test_second_run_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "shared.yaml"
    agent_provisioning.ensure_handle_suffix(str(path), "-a")
    first = path.read_text(encoding="utf-8")
    assert agent_provisioning.ensure_handle_suffix(str(path), "-a")["action"] == "kept"
    assert path.read_text(encoding="utf-8") == first


def test_existing_block_gains_line_only(tmp_path: Path) -> None:
    """有 `agent:` 块时**只加一行** —— 已有键、注释、键序全部原样。"""
    before = (
        "# 我的配置（注释要保住）\n"
        "timezone: Asia/Shanghai\n"
        "\n"
        "agent:\n"
        "  # 手写注释\n"
        "  tool_use_enforcement: auto\n"
        "\n"
        "perception:\n"
        "  enabled: true   # 行尾注释\n"
    )
    path = tmp_path / "shared.yaml"
    path.write_text(before, encoding="utf-8")
    agent_provisioning.ensure_handle_suffix(str(path), "-b")
    after = path.read_text(encoding="utf-8")
    assert '  handle_suffix: "-b"\n' in after
    # 除新增的那一行外，原文逐字保留
    assert after.replace('  handle_suffix: "-b"\n', "") == before
    data = yaml.safe_load(after)
    assert data["agent"] == {"tool_use_enforcement": "auto", "handle_suffix": "-b"}
    assert data["perception"]["enabled"] is True


def test_existing_suffix_not_overwritten(tmp_path: Path) -> None:
    """已有后缀默认**不动**（只补不覆盖）—— 换值必须显式 force。"""
    path = tmp_path / "shared.yaml"
    path.write_text('agent:\n  handle_suffix: "-x"\n', encoding="utf-8")
    result = agent_provisioning.ensure_handle_suffix(str(path), "-y")
    assert result["action"] == "kept"
    assert agent_provisioning.read_handle_suffix(str(path)) == (True, "-x")


def test_force_overwrites_in_place(tmp_path: Path) -> None:
    before = "# 顶注\ntimezone: UTC\nagent:\n  handle_suffix: \"-x\"\n  other: 1\n"
    path = tmp_path / "shared.yaml"
    path.write_text(before, encoding="utf-8")
    result = agent_provisioning.ensure_handle_suffix(str(path), "-y", force=True)
    assert result["action"] == "replaced"
    after = path.read_text(encoding="utf-8")
    assert after == before.replace("-x", "-y")
    assert yaml.safe_load(after)["agent"] == {"handle_suffix": "-y", "other": 1}


def test_inline_agent_map_never_duplicates_key(tmp_path: Path) -> None:
    """`agent: {…}` 行内映射也必须能加键（不能塞出一个重复的 `agent:`）。"""
    path = tmp_path / "shared.yaml"
    path.write_text("agent: {tool_use_enforcement: auto}\n", encoding="utf-8")
    agent_provisioning.ensure_handle_suffix(str(path), "-c")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["agent"] == {"tool_use_enforcement": "auto", "handle_suffix": "-c"}


@pytest.mark.parametrize("bad", ["-", "-a-", "-A", "-toolong9", "-a b", "A1"])
def test_invalid_suffix_rejected_before_write(tmp_path: Path, bad: str) -> None:
    """非法值在**落盘之前**就失败（文件根本不会被创建）。"""
    path = tmp_path / "shared.yaml"
    with pytest.raises(agent_provisioning.AgentProvisioningError):
        agent_provisioning.ensure_handle_suffix(str(path), bad)
    assert not path.exists()


def test_read_missing_file_reports_not_found(tmp_path: Path) -> None:
    assert agent_provisioning.read_handle_suffix(str(tmp_path / "nope.yaml")) == (False, "")


# ── 安装器：直答值 / 校验 / 打码（dry-run，零落盘）──────────────────────────


def test_handle_suffix_flag_dry_run(home: Path) -> None:
    r = _run(home, ["--dry-run", "--admin", "--model", "m", "--handle-suffix", "-a"])
    assert r.returncode == 0, r.stderr
    assert "handle 后缀：-a（来源 --handle-suffix）" in r.stdout
    assert "shared.yaml · agent.handle_suffix=-a" in r.stdout
    assert not (home / ".shepherd" / "shared.yaml").exists()


def test_suffix_from_env_is_used(home: Path) -> None:
    r = _run(home, ["--dry-run", "--admin", "--model", "m"], SHEPHERD_HANDLE_SUFFIX="-z")
    assert r.returncode == 0, r.stderr
    assert "来源 SHEPHERD_HANDLE_SUFFIX" in r.stdout
    assert "handle_suffix=-z" in r.stdout


@pytest.mark.parametrize("value", ["BAD_", "-toolong9", "-", "-a-"])
def test_invalid_suffix_exits_2_with_diagnostics(home: Path, value: str) -> None:
    r = _run(home, ["--dry-run", "--admin", "--model", "m", "--handle-suffix", value])
    assert r.returncode == 2
    assert "handle 后缀非法" in r.stderr
    assert "未落任何东西" in r.stderr
    assert not (home / ".shepherd").exists()


def test_invalid_env_suffix_also_exits_2(home: Path) -> None:
    """环境变量里的脏值同样要在向导之前拦住（否则会带着坏值走到写盘）。"""
    r = _run(home, ["--dry-run", "--admin", "--model", "m"], SHEPHERD_HANDLE_SUFFIX="Bad!")
    assert r.returncode == 2
    assert "SHEPHERD_HANDLE_SUFFIX" in r.stderr


def test_invite_token_never_echoed(home: Path) -> None:
    secret = "tok-very-secret-value-9f3"
    r = _run(
        home,
        ["--dry-run", "--admin", "--model", "m", "--invite-token", secret],
    )
    assert r.returncode == 0, r.stderr
    combined = r.stdout + r.stderr
    assert secret not in combined
    # 「照原样重跑」的提示里也必须打码
    assert "--invite-token ***" in combined
    assert "agent-invite（0600 · 口令不回显" in r.stdout


def test_wizard_asks_suffix_once(home: Path) -> None:
    """向导第②问：回车 = 默认后缀（按主机名派生），且只问一次。"""
    r = _run(home, ["--dry-run"], answers=["", "", "", "test-model"])
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("向导结果（handle 后缀）") == 1
    assert "handle_suffix=-" in r.stdout  # 派生出的 `-<token>`


def test_wizard_suffix_rejects_then_reprompts(home: Path) -> None:
    r = _run(home, ["--dry-run"], answers=["", "BAD_", "2", "", "test-model"])
    assert r.returncode == 0, r.stderr
    assert "后缀不合法" in r.stderr
    assert "后缀=（不配）" in r.stdout  # 第二问选 2 = 不要后缀


def test_doctor_path_ignores_dirty_env(home: Path) -> None:
    """平行路径（doctor）不识别这些开关：环境变量里的脏值不该把它打成用法错误。"""
    r = _run(home, ["doctor", "--profile", "demo"], SHEPHERD_HANDLE_SUFFIX="Bad!")
    assert r.returncode != 2
    assert "handle 后缀非法" not in r.stderr


# ── 落盘函数（从安装脚本里取出真身来跑）─────────────────────────────────────


def _extract_shell_function(name: str) -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    start = src.index(f"{name}() {{")
    end = src.index("\n}\n", start) + 3
    return src[start:end]


@pytest.fixture()
def stub_py(tmp_path: Path) -> Path:
    """假解释器：冒充 `python -m shepherd.deploy.agent_provisioning`（只回一行）。"""
    p = tmp_path / "stub-python"
    p.write_text('#!/bin/sh\necho "   ✅ 已写入本机 handle 后缀（stub）"\nexit 0\n', encoding="utf-8")
    p.chmod(0o755)
    return p


def _apply_harness(home: Path, venv_py: Path, *, suffix: str, token: str, force: int = 0) -> subprocess.CompletedProcess[str]:
    sh_home = home / ".shepherd"
    sh_home.mkdir(parents=True, exist_ok=True)
    body = _extract_shell_function("identity_materials_apply")
    harness = f"""
set -u
SHEPHERD_HOME={sh_home}
LOG={sh_home}/apply.log
VENV_PY={venv_py}
HANDLE_SUFFIX_WANT={suffix}
INVITE_TOKEN={token}
FORCE_IDENTITY={force}
mask_invite() {{ printf '***(%s 位)' "${{#1}}"; }}
{body}
identity_materials_apply
"""
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=60)


def test_apply_writes_invite_0600_and_masks_value(home: Path, stub_py: Path) -> None:
    secret = "invite-secret-123"
    r = _apply_harness(home, stub_py, suffix="-a", token=secret)
    assert r.returncode == 0, r.stderr
    f = home / ".shepherd" / "agent-invite"
    assert f.read_text(encoding="utf-8") == secret + "\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    out = r.stdout + r.stderr
    assert secret not in out
    assert "***(%d 位)" % len(secret) in out


def test_apply_keeps_existing_invite(home: Path, stub_py: Path) -> None:
    """口令是密钥：安装器不替人换代 —— 文件已存在就沿用。"""
    f = home / ".shepherd" / "agent-invite"
    f.parent.mkdir(parents=True)
    f.write_text("old-token\n", encoding="utf-8")
    f.chmod(0o600)
    r = _apply_harness(home, stub_py, suffix="-a", token="new-token")
    assert r.returncode == 0, r.stderr
    assert f.read_text(encoding="utf-8") == "old-token\n"
    assert "沿用已有口令" in r.stdout + r.stderr


def test_apply_without_materials_writes_nothing(home: Path, stub_py: Path) -> None:
    r = _apply_harness(home, stub_py, suffix="", token="")
    assert r.returncode == 0, r.stderr
    assert [p.name for p in (home / ".shepherd").iterdir()] == ["apply.log"]


def test_apply_reports_module_failure_with_fix(tmp_path: Path) -> None:
    """后缀写不进去 = 配置坏了 ⇒ 必须**停下**并给可复制修法（不能静默继续）。"""
    home = tmp_path / "h"
    (home / ".shepherd").mkdir(parents=True)
    bad_py = tmp_path / "bad-python"
    bad_py.write_text("#!/bin/sh\necho boom >&2\nexit 2\n", encoding="utf-8")
    bad_py.chmod(0o755)
    r = _apply_harness(home, bad_py, suffix="-a", token="")
    assert r.returncode == 1
    assert "handle 后缀写入失败" in r.stderr
    assert "agent: {handle_suffix:" in r.stderr
