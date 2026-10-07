"""网关服务定义生成器 · 验收用例（服务定义生成 / 安装 / 收尾）。

逐条对齐 ``docs/design/configuration.md`` §7.2 与「一键安装」卡的验收判据：

  ① 渲染确定性 —— 同一组参数渲染两次**逐字相同**
  ② 可重定向 —— ``HOME`` / ``SHEPHERD_HOME`` / ``--unit-dir`` 都能重定向；unit 里
     用**字面绝对路径**（不是 systemd 的 ``%h``）—— 否则 SHEPHERD_HOME 被搬到非 ~
     场景时 unit 会偷偷指回 ~
  ③ 幂等 —— 重复安装只补差：内容相同 ⇒ 不动；**用户改过的不覆盖**（要改走显式 --force）
  ④ 失败分层 —— 配置类错误**一次列全**并立刻非零退出（exit 2），不进重试环
  ⑤ 不写值 —— 生成物里没有任何凭据值（只可能有键名）
  ⑥ 单一完成路径 —— ``finalize`` 一个入口同时落 unit 与完成标记
  ⑦ 静态红线 —— 安装器与生成器里零 ``git clean / stash / restore`` / ``checkout -- .``

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``，不起服务，不打任何接口。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from shepherd.deploy import service_unit as su

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── fixture：一个完整可安装的（假）实例 ─────────────────────────────────


def _make_params(tmp_path: Path, **overrides) -> su.UnitParams:
    """造一个「仓库 + venv + profile + 两个 env 文件」齐备的实例，返回参数。"""
    repo = tmp_path / "repo"
    (repo / "src" / "shepherd" / "gateway").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "shepherd" / "gateway" / "run_feishu.py").write_text("# stub\n")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "startup_notify.py").write_text("# stub\n")

    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    # 假解释器：`import shepherd` 那条闸只关心退出码，不问它真的能 import 什么
    fake_python = venv_bin / "python"
    fake_python.write_text("#!/bin/sh\nexit 0\n")
    fake_python.chmod(0o755)

    home = tmp_path / "home"
    shepherd_home = home / ".shepherd"
    profile_dir = shepherd_home / "profiles" / "demo"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "profile.yaml").write_text("profile:\n  id: demo\n")
    (shepherd_home / "shared.env").write_text("SHEPHERD_API_KEY=\n")
    (profile_dir / "profile.env").write_text("FEISHU_APP_ID=\n")

    values = dict(
        profile="demo",
        repo=str(repo),
        venv=str(repo / ".venv"),
        home=str(home),
        shepherd_home=str(shepherd_home),
        unit_dir=str(tmp_path / "units"),
        unit_name="shepherd-demo.service",
        notify_python=str(fake_python),
    )
    values.update(overrides)
    return su.UnitParams(**values)


@pytest.fixture(autouse=True)
def _no_real_daemon_reload(monkeypatch):
    """安装不该在测试里真的去 `systemctl --user daemon-reload`（那是运行态）。"""
    monkeypatch.setattr(su, "daemon_reload", lambda: False)


# ── ① 渲染确定性 ──────────────────────────────────────────────────────


def test_render_is_deterministic(tmp_path):
    params = _make_params(tmp_path)
    assert su.render(params) == su.render(params)


def test_render_changes_with_params(tmp_path):
    """参数真的流进文本（否则「让差异成为参数」只是一句口号）。"""
    a = su.render(_make_params(tmp_path))
    b = su.render(_make_params(tmp_path, profile="other", unit_name="shepherd-other.service"))
    assert a != b
    assert "SHEPHERD_PROFILE=demo" in a and "SHEPHERD_PROFILE=other" in b


# ── ② 可重定向 / 字面路径 ─────────────────────────────────────────────


def test_render_reflects_redirected_paths(tmp_path):
    text = su.render(_make_params(tmp_path))
    home = str(tmp_path / "home")
    shepherd_home = os.path.join(home, ".shepherd")
    assert f"Environment=HOME={home}\n" in text
    assert f"Environment=SHEPHERD_HOME={shepherd_home}\n" in text
    assert f"EnvironmentFile={shepherd_home}/shared.env\n" in text
    assert f"EnvironmentFile={shepherd_home}/profiles/demo/profile.env\n" in text
    assert f"WorkingDirectory={tmp_path / 'repo'}\n" in text


def test_render_uses_literal_paths_not_systemd_specifiers(tmp_path):
    """`%h` 由 systemd 按部署用户解析 —— 会把 SHEPHERD_HOME 的重定向悄悄吃掉。"""
    text = su.render(_make_params(tmp_path))
    assert "%h" not in text


def test_generator_source_has_no_hardcoded_home_path(tmp_path):
    """生成器是代码资产：不得写死别人的家目录（部署信息必须走参数）。"""
    src = (REPO_ROOT / "src" / "shepherd" / "deploy" / "service_unit.py").read_text()
    assert not re.search(r"/home/[A-Za-z0-9_.-]+/", src)


def test_required_unit_directives_present(tmp_path):
    """对齐本机真身的形态（少一条都是漂移）。"""
    text = su.render(_make_params(tmp_path))
    for directive in (
        "Environment=SHEPHERD_PROFILE=demo",
        "ExecStart=",
        "ExecStartPost=",
        "WorkingDirectory=",
        "Restart=always",
        "KillSignal=SIGTERM",
        "TimeoutStopSec=210",
    ):
        assert directive in text, directive
    # ExecStart 第一个参数必须是**字面路径**（systemd 不接受变量）
    exec_line = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")][0]
    assert not exec_line.split("=", 1)[1].startswith("$")


# ── ③ 幂等 ────────────────────────────────────────────────────────────


def test_install_writes_unit_then_is_idempotent(tmp_path):
    params = _make_params(tmp_path)
    first = su.install_unit(params)
    assert first["action"] == "installed"
    assert Path(first["unit_path"]).read_text() == su.render(params)

    second = su.install_unit(params)
    assert second["action"] == "unchanged"
    assert Path(second["unit_path"]).read_text() == su.render(params)


def test_install_keeps_user_modified_unit_until_force(tmp_path):
    """重跑只补差：用户改过的定义**不被**悄悄抹掉。"""
    params = _make_params(tmp_path)
    su.install_unit(params)
    unit = Path(params.unit_path)
    edited = unit.read_text() + "\n# USER-EDIT\n"
    unit.write_text(edited)

    result = su.install_unit(params)
    assert result["action"] == "kept-existing"
    assert unit.read_text() == edited                      # 一个字没动

    forced = su.install_unit(replace(params, force=True))
    assert forced["action"] == "overwritten"
    assert unit.read_text() == su.render(params)


def test_dry_run_writes_nothing(tmp_path):
    params = replace(_make_params(tmp_path), dry_run=True)
    result = su.install_unit(params)
    assert result["action"] == "dry-run"
    assert not Path(params.unit_path).exists()
    assert not Path(params.shepherd_home, su.COMPLETION_MARKER_NAME).exists()


# ── ④ 失败分层（配置类错误一次列全、立刻非零退出）───────────────────────


def test_validate_lists_all_config_problems_at_once(tmp_path):
    params = _make_params(tmp_path)
    # 一次制造四类配置问题：仓库没了 / 解释器没了 / 两个 env 文件没了 / profile 没了
    Path(params.repo).rename(tmp_path / "moved-repo")
    params = replace(params, venv=str(tmp_path / "nope" / ".venv"))
    os.remove(params.shared_env)
    os.remove(params.profile_env)
    os.remove(str(tmp_path / "home" / ".shepherd" / "profiles" / "demo" / "profile.yaml"))

    with pytest.raises(su.UnitConfigError) as excinfo:
        su.validate_for_install(params)
    message = str(excinfo.value)
    assert "仓库目录不存在" in message
    assert "解释器不存在" in message
    assert "shared.env" in message and "profile.env" in message
    assert "Profile 不存在" in message


def test_validate_rejects_interpreter_without_repo(tmp_path):
    """解释器存在 ≠ 装得上本仓库 —— 这是 §7.2 点名的硬闸。"""
    params = _make_params(tmp_path)
    fake = Path(params.venv_python)
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    with pytest.raises(su.UnitConfigError) as excinfo:
        su.validate_for_install(params)
    assert "没有本仓库" in str(excinfo.value)


def test_cli_install_exits_2_on_config_error(tmp_path, capsys):
    missing_profile = tmp_path / "empty-home"
    (missing_profile / ".shepherd").mkdir(parents=True)
    rc = su.main([
        "install",
        "--profile", "demo",
        "--repo", str(tmp_path / "repo"),
        "--venv", str(tmp_path / "repo" / ".venv"),
        "--home", str(missing_profile),
        "--shepherd-home", str(missing_profile / ".shepherd"),
        "--unit-dir", str(tmp_path / "units"),
    ])
    assert rc == su.EXIT_CONFIG == 2
    assert "配置类错误" in capsys.readouterr().err


def test_cli_render_exits_0_without_touching_disk(tmp_path, capsys):
    rc = su.main([
        "render", "--profile", "demo",
        "--repo", str(tmp_path / "repo"), "--venv", str(tmp_path / "repo" / ".venv"),
        "--home", str(tmp_path / "home"),
        "--shepherd-home", str(tmp_path / "home" / ".shepherd"),
        "--unit-dir", str(tmp_path / "units"),
    ])
    assert rc == su.EXIT_OK
    assert capsys.readouterr().out.startswith("[Unit]")


# ── ⑤ 不写值 ──────────────────────────────────────────────────────────


def test_generated_artifacts_carry_no_credential_values(tmp_path):
    params = _make_params(tmp_path)
    su.finalize(params, commit="c0ffee", branch="main")
    unit_text = Path(params.unit_path).read_text()
    # unit 只引用**路径**，不含任何形如 KEY=value 的赋值（EnvironmentFile 才是值的地点）
    assert not re.search(r"(?m)^[A-Z_]*KEY[A-Z_]*=", unit_text)
    assert not re.search(r"(APP_ID|APP_SECRET|TOKEN|PASSWORD)\s*=\s*\S+", unit_text)

    marker = json.loads(Path(params.completion_marker).read_text())
    assert set(marker) == {"schemaVersion", "pinnedCommit", "pinnedBranch", "completedAt"}


def test_install_sh_skeleton_has_key_names_only():
    """安装器写 env 骨架的代码里**只能**出现键名赋值（`KEY=`），不能有值。"""
    src = (REPO_ROOT / "scripts" / "install.sh").read_text()
    assignments = re.findall(r"printf '([A-Za-z_][A-Za-z0-9_]*)=+\\n", src)
    assert assignments, "没找到环境骨架的写入点（判据失去对象）"

    # 逐条检查所有 printf 载荷：形如 `KEY=` 的赋值**必须**右侧为空
    # （`\n` 是源码里的两个字符，先还原成换行再逐行看）
    for payload in re.findall(r"printf '([^']*)'", src):
        normalized = payload.replace("\\n", "\n")
        for match in re.finditer(r"(?m)^([A-Z][A-Z0-9_]{2,})=(.*)$", normalized):
            assert match.group(2) == "", f"env 骨架里出现了值: {payload!r}"


# ── ⑥ 单一完成路径 ────────────────────────────────────────────────────


def test_finalize_installs_unit_and_marker_in_one_entry(tmp_path):
    params = _make_params(tmp_path)
    result = su.finalize(params, commit="deadbeef", branch="main")
    assert Path(params.unit_path).is_file()
    assert Path(params.completion_marker).is_file()
    assert result["marker"]["marker"]["pinnedCommit"] == "deadbeef"


def test_completion_marker_is_idempotent_then_updates_on_new_commit(tmp_path):
    params = _make_params(tmp_path)
    marker = Path(params.completion_marker)

    assert su.write_completion_marker(params, "c1", "main")["action"] == "created"
    before = marker.read_text()
    # 同 commit / 同 branch ⇒ 逐字不动（`completedAt` 也不许漂，否则幂等无从判读）
    assert su.write_completion_marker(params, "c1", "main")["action"] == "unchanged"
    assert marker.read_text() == before

    # 升级（换了 commit）⇒ 重写并刷新 completedAt
    result = su.write_completion_marker(params, "c2", "main")
    assert result["action"] == "updated"
    assert json.loads(marker.read_text())["pinnedCommit"] == "c2"


def test_marker_carries_schema_version(tmp_path):
    params = _make_params(tmp_path)
    su.write_completion_marker(params, "c1", "main")
    payload = json.loads(Path(params.completion_marker).read_text())
    assert payload["schemaVersion"] == su.COMPLETION_SCHEMA_VERSION
    assert payload["completedAt"].endswith("Z")


# ── ⑦ 静态红线 / 安装器结构 ────────────────────────────────────────────


DESTRUCTIVE_GIT_RE = re.compile(r"git (clean|stash|restore)|checkout -- \.")


def test_no_destructive_git_commands_in_installer_or_generator():
    for rel in ("scripts/install.sh", "src/shepherd/deploy/service_unit.py"):
        text = (REPO_ROOT / rel).read_text()
        assert not DESTRUCTIVE_GIT_RE.search(text), rel


def test_install_sh_is_syntactically_valid():
    proc = subprocess.run(
        ["bash", "-n", str(REPO_ROOT / "scripts" / "install.sh")],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_install_sh_declares_the_nine_stages_in_order():
    text = (REPO_ROOT / "scripts" / "install.sh").read_text()
    stages = re.findall(r'(?m)^\s*step "(\d)/9 (\S+)"', text)
    assert [name for _, name in stages] == [
        "prerequisites", "repository", "venv", "python-deps", "config",
        "profile", "service", "verify", "complete",
    ]


def test_install_sh_dry_run_creates_nothing(tmp_path):
    """dry-run 的判据：跑完 INSTALL_DIR / SHEPHERD_HOME 里不新增任何东西。"""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home),
           "SHEPHERD_HOME": str(home / ".shepherd"), "SHEPHERD_INSTALL_VERBOSE": "1"}
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "install.sh"),
         "--dry-run", "--profile", "demo", "--model", "test-model",
         "--dir", str(tmp_path / "repo"), "--unit-dir", str(tmp_path / "units")],
        capture_output=True, text=True, check=False, env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (tmp_path / "repo").exists()
    assert not (home / ".shepherd").exists()
    assert not (tmp_path / "units").exists()
    assert "[dry-run]" in proc.stdout


def test_install_sh_requires_model_when_building_a_profile(tmp_path):
    """不替用户猜模型名：缺 --model 时在 profile 阶段明确失败（而不是建个错的）。"""
    text = (REPO_ROOT / "scripts" / "install.sh").read_text()
    assert "建身份需要 --model" in text
