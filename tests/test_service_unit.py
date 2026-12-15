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
  ⑧ 漂移检查 —— ``ExecStartPost`` 的解释器必须是该实例的 venv 解释器（按 systemd 语义
     合并主文件 + ``<unit>.d/*.conf``，空赋值清零）；CLI 行协议 = ①状态字 ②人话，
     drift ⇒ exit 2。判据只读（判完 unit 逐字节不变）—— 「生成器对、产物错」只能靠它发现

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``，不起服务，不打任何接口。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from shepherd.deploy import profile_role as pr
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
        # 配置类退出码（2）不重启：确定性错误不许进重启风暴（实测重启 462 次的现场）
        "RestartPreventExitStatus=2",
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


# ══════════════════════════════════════════════════════════════════════
# ⑧ 单元名按角色派生（单一真源）· Unit name derived from the declared role
# ══════════════════════════════════════════════════════════════════════


def _profile_yaml_path(params: su.UnitParams) -> Path:
    return Path(params.shepherd_home) / "profiles" / params.profile / "profile.yaml"


def _declare_role(params: su.UnitParams, role: str) -> None:
    """给 _make_params 造出的 profile 补一行顶层 role。"""
    path = _profile_yaml_path(params)
    path.write_text(path.read_text() + f"role: {role}\n")


def _cli(params: su.UnitParams, action: str) -> list[str]:
    return [
        action,
        "--profile", params.profile,
        "--repo", params.repo,
        "--venv", params.venv,
        "--home", params.home,
        "--shepherd-home", params.shepherd_home,
        "--unit-dir", params.unit_dir,
    ]


def test_resolve_derives_admin_and_standard_names(tmp_path):
    standard = _make_params(tmp_path)
    name, note = su.resolve_unit_name(standard.profile, standard.shepherd_home)
    assert name == "shepherd-demo.service" and note is None

    admin = _make_params(tmp_path / "a")
    _declare_role(admin, su.ROLE_PLATFORM_ADMIN)
    name, note = su.resolve_unit_name(admin.profile, admin.shepherd_home)
    assert name == su.ADMIN_UNIT_NAME == "shepherd-listener.service"
    assert note is None

    # 已知但非 admin 的角色 ⇒ 普通命名（不因「有 role」就变名）
    skill = _make_params(tmp_path / "b")
    _declare_role(skill, "skill-admin")
    assert su.resolve_unit_name(skill.profile, skill.shepherd_home) == (
        "shepherd-demo.service", None
    )


def test_resolve_notes_missing_profile_not_silent(tmp_path):
    """读不到 profile ⇒ 普通命名 + 一行提示（**不静默猜**）。"""
    missing = tmp_path / "empty" / ".shepherd"
    name, note = su.resolve_unit_name("ghost", str(missing))
    assert name == "shepherd-ghost.service"
    assert note and "profile 不存在" in note


def test_cli_resolve_prints_derived_path(tmp_path, capsys):
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)
    rc = su.main(_cli(params, "resolve"))
    out = capsys.readouterr().out.strip()
    assert rc == su.EXIT_OK
    assert out == os.path.join(params.unit_dir, "shepherd-listener.service")


def test_cli_resolve_note_goes_to_stderr_only(tmp_path, capsys):
    """提示不能污染 stdout —— 否则安装器 `$(...)` 取到的是两行。"""
    params = _make_params(tmp_path)
    missing_home = tmp_path / "nope" / ".shepherd"
    rc = su.main([
        "resolve", "--profile", "ghost", "--repo", params.repo, "--venv", params.venv,
        "--home", params.home, "--shepherd-home", str(missing_home),
        "--unit-dir", params.unit_dir,
    ])
    captured = capsys.readouterr()
    assert rc == su.EXIT_OK
    assert captured.out.strip().endswith("shepherd-ghost.service")
    assert "profile 不存在" in captured.err


# ══════════════════════════════════════════════════════════════════════
# ⑨ 改名不静默 · Rename safety (same identity, the other naming)
# ══════════════════════════════════════════════════════════════════════


def _enable_in_dir(unit_dir: str, unit_name: str) -> None:
    """在 unit_dir 里就地制造「已 enabled」的痕迹（systemctl enable 的等价效果）。"""
    base = Path(unit_dir)
    base.mkdir(parents=True, exist_ok=True)
    (base / unit_name).write_text("[Unit]\nDescription=old\n")
    wants = base / "default.target.wants"
    wants.mkdir(exist_ok=True)
    os.symlink(base / unit_name, wants / unit_name)


def test_install_refuses_when_other_naming_enabled(tmp_path, capsys):
    """核心风险点：另一种命名已 enabled ⇒ 非零退出、**不** enable 新单元、报错含两个名字。"""
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)          # 期望 → shepherd-listener.service
    _enable_in_dir(params.unit_dir, "shepherd-demo.service")  # 旧的普通命名，已 enabled

    rc = su.main(_cli(params, "install"))
    err = capsys.readouterr().err
    assert rc == su.EXIT_CONFIG == 2
    assert "shepherd-demo.service" in err and "shepherd-listener.service" in err
    # 旧单元一个字没动，新单元**没有**落地（更没有 enable）
    assert (Path(params.unit_dir) / "shepherd-demo.service").read_text().startswith("[Unit]")
    assert not (Path(params.unit_dir) / "shepherd-listener.service").exists()


def test_install_warns_but_proceeds_when_other_naming_not_enabled(tmp_path, capsys):
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)
    base = Path(params.unit_dir)
    base.mkdir(parents=True, exist_ok=True)
    (base / "shepherd-demo.service").write_text("[Unit]\nDescription=old\n")  # 存在，未 enable

    rc = su.main(_cli(params, "install"))
    err = capsys.readouterr().err
    assert rc == su.EXIT_OK
    assert "shepherd-demo.service" in err and "未** enabled" in err
    assert (base / "shepherd-listener.service").is_file()


def test_migration_existing_listener_does_not_create_standard_unit(tmp_path):
    """既有 shepherd-listener.service（管理员形态）重跑 ⇒ **不产生** shepherd-<profile>.service。"""
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)
    base = Path(params.unit_dir)
    base.mkdir(parents=True, exist_ok=True)
    (base / "shepherd-listener.service").write_text("[Unit]\nDescription=legacy\n")

    rc = su.main(_cli(params, "install"))
    assert rc == su.EXIT_OK
    assert not (base / "shepherd-demo.service").exists()      # 绝不长出第二个身份
    assert sorted(p.name for p in base.glob("*.service")) == ["shepherd-listener.service"]
    # 用户改过的旧定义不被覆盖（幂等只补差不覆盖）
    assert (base / "shepherd-listener.service").read_text() == "[Unit]\nDescription=legacy\n"


def test_repeat_install_same_name_same_sha_single_unit(tmp_path):
    """原样重跑 2 次 ⇒ 单元内容 sha256 相同、无第二个单元、role 不重复。"""
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)

    assert su.main(_cli(params, "install")) == su.EXIT_OK
    unit = Path(params.unit_dir) / "shepherd-listener.service"
    first = hashlib.sha256(unit.read_bytes()).hexdigest()
    assert su.main(_cli(params, "install")) == su.EXIT_OK
    assert hashlib.sha256(unit.read_bytes()).hexdigest() == first
    assert sorted(p.name for p in Path(params.unit_dir).glob("*.service")) == [
        "shepherd-listener.service"
    ]
    # role 不重复出现，且文件仍是合法 YAML
    text = _profile_yaml_path(params).read_text()
    assert len(re.findall(r"(?m)^role:", text)) == 1


# ══════════════════════════════════════════════════════════════════════
# ⑩ profile.yaml 顶层 role 的补齐（只补不覆盖）
# ══════════════════════════════════════════════════════════════════════


def test_profile_role_added_then_kept(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("profile:\n  id: muyangren\n")
    first = pr.ensure_top_level_role(str(path), "platform-admin")
    assert first["action"] == "added"
    assert yaml.safe_load(path.read_text()) == {
        "profile": {"id": "muyangren"}, "role": "platform-admin",
    }

    before = path.read_text()
    second = pr.ensure_top_level_role(str(path), "platform-admin")
    assert second["action"] == "kept"
    assert path.read_text() == before
    assert len(re.findall(r"(?m)^role:", path.read_text())) == 1


def test_profile_role_never_downgrades_existing_declaration(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("role: skill-admin\nprofile:\n  id: x\n")
    before = path.read_text()
    assert pr.ensure_top_level_role(str(path), "platform-admin")["action"] == "kept"
    assert path.read_text() == before          # 不发生平台管理员/技能管理员之间的静默改写


def test_profile_role_append_survives_missing_trailing_newline(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("profile:\n  id: x")       # 故意不留末尾换行
    assert pr.ensure_top_level_role(str(path), "platform-admin")["action"] == "added"
    data = yaml.safe_load(path.read_text())
    assert data["profile"] == {"id": "x"} and data["role"] == "platform-admin"


def test_profile_role_cli_reports_action(tmp_path, capsys):
    path = tmp_path / "profile.yaml"
    path.write_text("profile:\n  id: x\n")
    assert pr.main(["ensure", "--profile-yaml", str(path), "--role", "platform-admin"]) == 0
    assert "[role] added" in capsys.readouterr().out
    assert pr.main(["ensure", "--profile-yaml", str(path), "--role", "platform-admin"]) == 0
    assert "[role] kept" in capsys.readouterr().out


# ══════════════════════════════════════════════════════════════════════
# ⑪ 安装器：--admin
# ══════════════════════════════════════════════════════════════════════


def test_install_sh_documents_admin_flag():
    text = (REPO_ROOT / "scripts" / "install.sh").read_text()
    assert "--admin" in text
    assert "platform-admin" in text


def test_install_sh_admin_with_skip_profile_exits_2(tmp_path):
    """用法错误：管理员 = 一个身份，--skip-profile 又不建身份 ⇒ 立刻 exit 2。"""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home),
           "SHEPHERD_HOME": str(home / ".shepherd"), "SHEPHERD_INSTALL_VERBOSE": "1"}
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "install.sh"),
         "--admin", "--skip-profile", "--dir", str(tmp_path / "repo")],
        capture_output=True, text=True, check=False, env=env,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert not (tmp_path / "repo").exists()
    assert not (home / ".shepherd").exists()


def test_install_sh_only_touches_role_when_admin():
    """不带 --admin 时**永不**触碰 role（防误降级）—— 静态判据：写 role 的调用被 ADMIN 包住。"""
    text = (REPO_ROOT / "scripts" / "install.sh").read_text()
    assert "profile_role ensure" in text
    idx = text.index("profile_role ensure")
    guard = text[max(0, idx - 400):idx]
    assert 'ADMIN" -eq 1' in guard or "ADMIN -eq 1" in guard



# ── ⑧ 漂移检查：ExecStartPost 的解释器（§7.2 · 2026-12-03 事故）───────────
#
# 事故：线上 unit 的 ExecStartPost 写的是系统 /usr/bin/python3（**旧产物**），而 helper
# 的 import 链需要 venv 依赖 ⇒ ExecStartPost 非零退出 ⇒ Type=simple 的整个单元 failed、
# 主进程被杀。生成器早就是 venv，所以这只能是**产物漂移**，判据必须读已装产物，
# 且按 systemd 语义合并主文件 + drop-in（否则一份「先清空再重设」的 drop-in 会被
# 判成两条、结论假红/假绿）。


def _install_rendered(params: su.UnitParams) -> Path:
    """按生成器的输出落一份 unit（模拟「已装产物」）。"""
    path = Path(params.unit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(su.render(params))
    return path


def _set_exec_start_post(path: Path, *commands: str) -> Path:
    """把手改 / 旧产物的 ExecStartPost 行写成给定命令（其它行原样保留）。"""
    kept = [
        ln for ln in path.read_text().splitlines()
        if not ln.startswith(su.EXEC_START_POST_KEY + "=")
    ]
    kept += [f"{su.EXEC_START_POST_KEY}={cmd}" for cmd in commands]
    path.write_text("\n".join(kept) + "\n")
    return path


def _write_dropin(path: Path, name: str, *lines: str) -> Path:
    dropin_dir = Path(str(path) + ".d")
    dropin_dir.mkdir(parents=True, exist_ok=True)
    dropin = dropin_dir / name
    dropin.write_text("[Service]\n" + "\n".join(lines) + "\n")
    return dropin


def test_check_notify_ok_on_rendered_unit(tmp_path):
    """生成器渲染出来的 unit ⇒ 一致（默认就是 venv 解释器）。"""
    params = _make_params(tmp_path)
    _install_rendered(params)
    state, detail = su.check_notify_interpreter(params)
    assert state == su.NOTIFY_OK, detail
    assert params.notify_python in detail


def test_check_notify_accepts_other_python_in_same_venv(tmp_path):
    """``<venv>/bin/python3.14`` 与 ``<venv>/bin/python`` 等价（同一套 site-packages）。"""
    params = _make_params(tmp_path)
    unit = _install_rendered(params)
    sibling = os.path.join(params.venv, "bin", "python3.14")
    _set_exec_start_post(unit, f"{sibling} {params.startup_notify} demo")
    assert su.check_notify_interpreter(params)[0] == su.NOTIFY_OK


def test_check_notify_drift_on_system_interpreter(tmp_path):
    """旧产物形态（系统 python3）⇒ drift，人话里点名期望解释器与后果。"""
    params = _make_params(tmp_path)
    unit = _install_rendered(params)
    _set_exec_start_post(unit, f"/usr/bin/python3 {params.startup_notify} demo")
    state, detail = su.check_notify_interpreter(params)
    assert state == su.NOTIFY_DRIFT
    assert "/usr/bin/python3" in detail and params.notify_python in detail
    assert "failed" in detail  # 后果必须写在结论里（这不是「播报失败」）


def test_check_notify_follows_dropin_reset_semantics(tmp_path):
    """drop-in「先清空再重设」⇒ 只看重设后的那条（线上止血的真实形态）。"""
    params = _make_params(tmp_path)
    unit = _install_rendered(params)
    _set_exec_start_post(unit, f"/usr/bin/python3 {params.startup_notify} demo")
    _write_dropin(
        unit, "99-startup-notify-venv.conf",
        f"{su.EXEC_START_POST_KEY}=",
        f"{su.EXEC_START_POST_KEY}={params.notify_python} {params.startup_notify} demo",
    )
    state, detail = su.check_notify_interpreter(params)
    assert state == su.NOTIFY_OK, detail
    assert "drop-in" in detail


def test_check_notify_without_reset_keeps_main_line(tmp_path):
    """drop-in 没有清空 ⇒ 主文件那条**依然生效**（systemd 是追加，不是覆盖）。"""
    params = _make_params(tmp_path)
    unit = _install_rendered(params)
    _set_exec_start_post(unit, f"/usr/bin/python3 {params.startup_notify} demo")
    _write_dropin(
        unit, "99-extra.conf",
        f"{su.EXEC_START_POST_KEY}={params.notify_python} {params.startup_notify} demo",
    )
    state, detail = su.check_notify_interpreter(params)
    assert state == su.NOTIFY_DRIFT, detail
    assert "/usr/bin/python3" in detail


def test_check_notify_none_and_missing_are_not_ok(tmp_path):
    """没有 ExecStartPost ⇒ none（不判）；单元不存在 ⇒ missing（**不是**一致）。"""
    params = _make_params(tmp_path)
    assert su.check_notify_interpreter(params)[0] == su.NOTIFY_MISSING

    unit = _install_rendered(params)
    kept = [
        ln for ln in unit.read_text().splitlines()
        if not ln.startswith(su.EXEC_START_POST_KEY + "=")
    ]
    unit.write_text("\n".join(kept) + "\n")
    assert su.check_notify_interpreter(params)[0] == su.NOTIFY_NONE


def test_effective_exec_start_post_builds_the_merged_list(tmp_path):
    """合并语义的可读断言：主文件 + drop-in，空赋值在前则清零。"""
    unit = tmp_path / "x.service"
    unit.write_text(
        "[Service]\n"
        f"{su.EXEC_START_POST_KEY}=/usr/bin/python3 a.py\n"
        f"{su.EXEC_START_POST_KEY}=/usr/bin/python3 b.py\n"
    )
    assert su.effective_exec_start_post(str(unit)) == [
        "/usr/bin/python3 a.py",
        "/usr/bin/python3 b.py",
    ]
    _write_dropin(unit, "50-z.conf", f"{su.EXEC_START_POST_KEY}=")
    assert su.effective_exec_start_post(str(unit)) == []
    _write_dropin(unit, "60-z.conf", f"{su.EXEC_START_POST_KEY}=/venv/bin/python c.py")
    assert su.effective_exec_start_post(str(unit)) == ["/venv/bin/python c.py"]


def test_cli_check_notify_line_protocol_and_exit_codes(tmp_path, capsys):
    """CLI 契约（bash 侧按行取）：① 状态字 ② 人话；drift ⇒ exit 2、ok ⇒ exit 0。"""
    params = _make_params(tmp_path)
    unit = _install_rendered(params)

    assert su.main(_cli(params, "check-notify")) == su.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    assert out[0] == su.NOTIFY_OK and "venv 解释器" in out[1]

    _set_exec_start_post(unit, f"/usr/bin/python3 {params.startup_notify} demo")
    assert su.main(_cli(params, "check-notify")) == su.EXIT_CONFIG
    out = capsys.readouterr().out.splitlines()
    assert out[0] == su.NOTIFY_DRIFT and "/usr/bin/python3" in out[1]


def test_check_notify_is_read_only(tmp_path):
    """doctor 的只读纪律：检查前后 unit 与 drop-in 逐字节不变、不多出文件。"""
    params = _make_params(tmp_path)
    unit = _install_rendered(params)
    _write_dropin(unit, "99-x.conf", f"{su.EXEC_START_POST_KEY}={params.notify_python} x.py")
    before = {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(params.unit_dir).rglob("*")) if p.is_file()
    }

    su.check_notify_interpreter(params)
    su.main(_cli(params, "check-notify"))

    after = {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(params.unit_dir).rglob("*")) if p.is_file()
    }
    assert after == before


def test_cli_check_notify_can_target_the_installed_unit_path(tmp_path, capsys):
    """``--unit`` 让判据落在**实际在跑的那个单元**上（历史命名不叫派生名时）。

    doctor 按单元里声明的 ``SHEPHERD_PROFILE`` 认身份（D1），名字只是被检查的对象 ⇒
    漂移检查必须能跟着「找到的那个单元」走，否则历史命名的实例永远报 missing。
    """
    params = _make_params(tmp_path)
    legacy = Path(params.unit_dir) / "shepherd-demo-gateway.service"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(su.render(params))
    _set_exec_start_post(legacy, f"/usr/bin/python3 {params.startup_notify} demo")

    assert su.check_notify_interpreter(params)[0] == su.NOTIFY_MISSING  # 派生名没有文件
    assert su.check_notify_interpreter(params, unit_path=str(legacy))[0] == su.NOTIFY_DRIFT
    assert su.main(_cli(params, "check-notify") + ["--unit", str(legacy)]) == su.EXIT_CONFIG


# ══════════════════════════════════════════════════════════════════════
# ⑩ 候选表与产物审计 · Candidate list + installed-artifact audit
#     （2026-12 事故：线上六个单元全叫 shepherd-<p>-gateway.service，
#      而派生只给规范名 ⇒ 除管理员外一律误报「单元不存在」）
# ══════════════════════════════════════════════════════════════════════


def test_candidates_include_the_online_suffix(tmp_path):
    """候选表要认得**线上形态**（``-gateway``），规范名排第一（生成器只产第一个）。"""
    params = _make_params(tmp_path)
    candidates, note = su.resolve_unit_candidates(params.profile, params.shepherd_home)
    assert note is None
    assert candidates == [
        "shepherd-demo.service",
        "shepherd-demo-gateway.service",
    ]
    # 规范名 = 第一个（安装面）；resolve_unit_name 与它同值（一份实现，不是两份）
    assert su.resolve_unit_name(params.profile, params.shepherd_home)[0] == candidates[0]


def test_candidates_for_admin_start_with_listener(tmp_path):
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)
    candidates, _note = su.resolve_unit_candidates(params.profile, params.shepherd_home)
    assert candidates == [
        su.ADMIN_UNIT_NAME,
        "shepherd-demo-gateway.service",
        "shepherd-demo.service",
    ]


def test_candidates_for_multiple_admins_are_per_profile(tmp_path):
    """多个 platform-admin ⇒ 逐 profile 命名在前，listener 降为历史兼容候选（#104）."""
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)
    other_dir = Path(params.shepherd_home) / "profiles" / "second"
    other_dir.mkdir(parents=True, exist_ok=True)
    (other_dir / "profile.yaml").write_text("profile:\n  id: second\nrole: platform-admin\n")

    for profile in ("demo", "second"):
        candidates, _note = su.resolve_unit_candidates(profile, params.shepherd_home)
        assert candidates == [
            f"shepherd-{profile}.service",
            f"shepherd-{profile}-gateway.service",
            su.ADMIN_UNIT_NAME,
        ]
        assert su.resolve_unit_name(profile, params.shepherd_home)[0] == candidates[0]

    # doctor D2：第二个管理员跑在自己的单元 ⇒ ok；仍跑在 listener 的那位 ⇒ legacy（不是 mismatch）
    assert su.check_unit_name("second", params.shepherd_home, "shepherd-second.service")[0] == su.NAME_OK
    assert su.check_unit_name("demo", params.shepherd_home, "shepherd-listener.service")[0] == su.NAME_LEGACY
    # 普通 profile 不受影响
    std_dir = Path(params.shepherd_home) / "profiles" / "plain"
    std_dir.mkdir(parents=True, exist_ok=True)
    (std_dir / "profile.yaml").write_text("profile:\n  id: plain\n")
    assert su.resolve_unit_candidates("plain", params.shepherd_home)[0] == [
        "shepherd-plain.service", "shepherd-plain-gateway.service",
    ]
    assert su.check_unit_name("plain", params.shepherd_home, "shepherd-plain.service")[0] == su.NAME_OK


def test_second_admin_install_ignores_other_admins_listener(tmp_path):
    """别人（另一个 admin）的 listener 不算本身份的「改名冲突」（#104）."""
    params = _make_params(tmp_path)
    _declare_role(params, su.ROLE_PLATFORM_ADMIN)
    second_dir = Path(params.shepherd_home) / "profiles" / "second"
    second_dir.mkdir(parents=True, exist_ok=True)
    (second_dir / "profile.yaml").write_text("profile:\n  id: second\nrole: platform-admin\n")
    (second_dir / "profile.env").write_text("FEISHU_APP_ID=\n")

    _enable_in_dir(params.unit_dir, su.ADMIN_UNIT_NAME)
    _install_unit_file(params, su.ADMIN_UNIT_NAME)  # 声明的身份是 demo

    other = replace(
        params,
        profile="second",
        unit_name="shepherd-second.service",
        display_name=None,
    )
    assert su._other_unit_names(other) == ["shepherd-second-gateway.service"]
    assert su._rename_conflict(other) is None
    assert su.main(_cli(other, "install")) == su.EXIT_OK
    assert (Path(params.unit_dir) / "shepherd-second.service").is_file()


def _install_unit_file(params: su.UnitParams, name: str, *, profile: str | None = None) -> Path:
    """在 unit_dir 造一份「线上产物」（内容按生成器渲染，身份默认本 profile）。"""
    path = Path(params.unit_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    text = su.render(replace(params, unit_name=name))
    if profile and profile != params.profile:
        text = text.replace(
            f"Environment=SHEPHERD_PROFILE={params.profile}",
            f"Environment=SHEPHERD_PROFILE={profile}",
        )
    path.write_text(text)
    return path


def test_audit_ok_when_name_and_interpreter_match(tmp_path):
    params = _make_params(tmp_path)
    _install_unit_file(params, "shepherd-demo.service")
    (report,) = su.audit_installed_units(params)
    assert report.state == su.AUDIT_OK
    assert report.actual == "shepherd-demo.service"
    assert report.expected == "shepherd-demo.service"


def test_audit_drifts_on_legacy_unit_name(tmp_path):
    """线上叫历史名 ⇒ drift（名字这一维就是本卡要抓的）—— 解释器可以是对的。"""
    params = _make_params(tmp_path)
    _install_unit_file(params, "shepherd-demo-gateway.service")
    (report,) = su.audit_installed_units(params)
    assert report.state == su.AUDIT_DRIFT
    assert report.actual == "shepherd-demo-gateway.service"
    assert "shepherd-demo.service" in report.detail  # 生成器产物名要出现在结论里
    assert "ExecStartPost" not in report.detail      # 解释器是对的，不冤枉它


def test_audit_drifts_on_notify_interpreter(tmp_path):
    """名字对、解释器漂移（系统 python3）⇒ drift，且结论指向解释器。"""
    params = _make_params(tmp_path)
    unit = _install_unit_file(params, "shepherd-demo.service")
    _set_exec_start_post(unit, f"/usr/bin/python3 {params.startup_notify} demo")
    (report,) = su.audit_installed_units(params)
    assert report.state == su.AUDIT_DRIFT
    assert "ExecStartPost" in report.detail


def test_audit_not_deployed_when_no_unit_and_no_ready_marker(tmp_path):
    """从未部署（模板 profile / 还没上线）⇒ not_deployed，不是缺口的那个 missing。

    两种「没有单元」性质不同：没有就绪标记 = 没跑过，不该报警；否则 `default` 这种
    模板 profile 每次 doctor 都会挂一条永远消不掉的红灯，真缺口反而被淹掉。
    """
    params = _make_params(tmp_path)
    (report,) = su.audit_installed_units(params)
    assert report.state == su.AUDIT_NOT_DEPLOYED
    assert report.actual is None
    assert report.expected == "shepherd-demo.service"
    assert "从未部署" in report.detail


def test_audit_missing_when_unit_gone_but_ready_marker_exists(tmp_path):
    """有就绪标记（确实跑过）但单元没了 ⇒ missing，这才是要抓的缺口。"""
    params = _make_params(tmp_path)
    marker = Path(params.shepherd_home) / "profiles" / "demo" / "gateway.ready.json"
    marker.write_text("{}", encoding="utf-8")
    (report,) = su.audit_installed_units(params)
    assert report.state == su.AUDIT_MISSING
    assert report.actual is None
    assert "曾启动过" in report.detail


def test_audit_reads_units_of_other_profiles_without_touching_them(tmp_path):
    """逐 profile 是**全量**扫描：另一个 profile 的历史命名单元同样被看见（doctor D5c 的判据）。"""
    params = _make_params(tmp_path)
    (Path(params.shepherd_home) / "profiles" / "other").mkdir(parents=True)
    (Path(params.shepherd_home) / "profiles" / "other" / "profile.yaml").write_text(
        "profile:\n  id: other\n", encoding="utf-8"
    )
    _install_unit_file(params, "shepherd-demo-gateway.service")
    _install_unit_file(params, "shepherd-other-gateway.service", profile="other")
    before = {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(params.unit_dir).rglob("*")) if p.is_file()
    }

    reports = {r.profile: r for r in su.audit_installed_units(params)}

    assert set(reports) == {"demo", "other"}
    assert all(r.state == su.AUDIT_DRIFT for r in reports.values())
    after = {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(params.unit_dir).rglob("*")) if p.is_file()
    }
    assert after == before  # 只读：判完产物逐字节不变


def test_cli_audit_line_protocol(tmp_path, capsys):
    """行协议：``状态 <TAB> profile <TAB> 期望名 <TAB> 实际名 <TAB> 人话``（bash 按列取）。"""
    params = _make_params(tmp_path)
    _install_unit_file(params, "shepherd-demo-gateway.service")
    rc = su.main([
        "audit",
        "--repo", params.repo,
        "--venv", params.venv,
        "--home", params.home,
        "--shepherd-home", params.shepherd_home,
        "--unit-dir", params.unit_dir,
    ])
    out = capsys.readouterr().out.strip()
    assert rc == su.EXIT_OK
    fields = out.split("\t")
    assert fields[0] == su.AUDIT_DRIFT
    assert fields[1] == "demo"
    assert fields[2] == "shepherd-demo.service"
    assert fields[3] == "shepherd-demo-gateway.service"
    assert fields[4]


def test_name_check_states(tmp_path):
    """``name-check`` 三态：规范名 ok / 历史 `-gateway` legacy / 与角色冲突 mismatch。

    这是 doctor ``D2`` 的判据（bash 不重抄）：线上叫历史名是**认得**的形态，
    而管理员跑到普通名下才是真错位 —— 两者不能同档。
    """
    params = _make_params(tmp_path)  # 普通身份：候选 [shepherd-demo, shepherd-demo-gateway]
    assert su.check_unit_name(params.profile, params.shepherd_home, "shepherd-demo.service")[0] \
        == su.NAME_OK
    state, detail = su.check_unit_name(
        params.profile, params.shepherd_home, "shepherd-demo-gateway.service"
    )
    assert state == su.NAME_LEGACY
    assert "shepherd-demo.service" in detail  # 生成器产物名要出现在人话里
    assert su.check_unit_name(
        params.profile, params.shepherd_home, "shepherd-listener.service"
    )[0] == su.NAME_MISMATCH

    admin = _make_params(tmp_path / "admin")
    _declare_role(admin, su.ROLE_PLATFORM_ADMIN)  # 候选 [listener, -gateway, 规范名]
    assert su.check_unit_name(admin.profile, admin.shepherd_home, su.ADMIN_UNIT_NAME)[0] \
        == su.NAME_OK
    # 管理员跑在普通名下 ⇒ 角色派生被忽略（不是命名风格）
    assert su.check_unit_name(
        admin.profile, admin.shepherd_home, "shepherd-demo.service"
    )[0] == su.NAME_MISMATCH


def test_cli_name_check_line_protocol(tmp_path, capsys):
    """行协议：① 状态字 ② 人话；mismatch ⇒ 退出码 2（与 check-notify 同形态）。"""
    params = _make_params(tmp_path)
    base = [
        "name-check",
        "--profile", params.profile,
        "--repo", params.repo,
        "--venv", params.venv,
        "--home", params.home,
        "--shepherd-home", params.shepherd_home,
        "--unit-dir", params.unit_dir,
    ]
    rc = su.main(base + ["--actual", "shepherd-demo-gateway.service"])
    out = capsys.readouterr()
    assert rc == su.EXIT_OK
    assert out.out.splitlines()[0] == su.NAME_LEGACY

    rc = su.main(base + ["--actual", "路径/前缀/shepherd-listener.service"])
    out = capsys.readouterr()
    assert rc == su.EXIT_CONFIG
    assert out.out.splitlines()[0] == su.NAME_MISMATCH


# ── ⑨ Description 显示名（profile.yaml 的单一真源）──────────────────────

def test_description_uses_profile_display_name(tmp_path):
    """`Description` 取 profile.yaml 顶层 ``profile.name`` —— 中文名不许在重渲染时丢。

    线上 unit 的 `Description=Shepherd Gateway (Demo 演示 · …)` 是手写件的形态，
    生成器必须能从**同一份真源**（profile.yaml）复制出来，否则每次重渲染都是一次降级。
    """
    text = su.render(_make_params(tmp_path, display_name="演示"))
    assert "Description=Shepherd Gateway (演示 · Feishu WebSocket)\n" in text


def test_description_falls_back_to_profile_id_when_unnamed(tmp_path):
    """没有显示名 ⇒ 回落 profile id（不是 `None` 字面量、不是空括号）。"""
    text = su.render(_make_params(tmp_path))
    assert "Description=Shepherd Gateway (demo · Feishu WebSocket)\n" in text
    assert "None" not in text.splitlines()[1]


def test_read_profile_display_name_reads_profile_name(tmp_path):
    """取值来源 = 顶层 ``profile.name``；缺失 / 非字符串 / 空串 ⇒ None（never raises）。"""
    profile_dir = tmp_path / "home" / ".shepherd" / "profiles" / "demo"
    profile_dir.mkdir(parents=True)
    yaml_path = profile_dir / "profile.yaml"
    home_arg = str(tmp_path / "home" / ".shepherd")

    yaml_path.write_text("profile:\n  id: demo\n  name: 演示\n")
    assert su.read_profile_display_name("demo", home_arg) == "演示"

    yaml_path.write_text("profile:\n  id: demo\n")
    assert su.read_profile_display_name("demo", home_arg) is None

    yaml_path.write_text("profile:\n  name: [1, 2]\n")     # 类型不对 ⇒ 不猜
    assert su.read_profile_display_name("demo", home_arg) is None

    yaml_path.write_text("profile:\n  name: '   '\n")     # 空白 ⇒ 视同没名字
    assert su.read_profile_display_name("demo", home_arg) is None

    yaml_path.unlink()                                     # 文件没了 ⇒ 不抛
    assert su.read_profile_display_name("demo", home_arg) is None


def test_cli_render_picks_display_name_from_profile_yaml(tmp_path, capsys):
    """命令行路径也要接上：``render`` 读出来的名字来自该 profile 的 profile.yaml。"""
    params = _make_params(tmp_path)
    Path(str(tmp_path / "home" / ".shepherd" / "profiles" / "demo" / "profile.yaml")).write_text(
        "profile:\n  id: demo\n  name: 演示羊\n"
    )
    rc = su.main([
        "render",
        "--profile", params.profile,
        "--repo", params.repo,
        "--venv", params.venv,
        "--home", params.home,
        "--shepherd-home", params.shepherd_home,
        "--unit-dir", params.unit_dir,
    ])
    assert rc == su.EXIT_OK
    assert "Description=Shepherd Gateway (演示羊 · Feishu WebSocket)" in capsys.readouterr().out
