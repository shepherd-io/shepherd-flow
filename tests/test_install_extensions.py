"""实例扩展安装器 · 定向验收（extensions 子命令 + 单元联动 + doctor 部署路径自检）。

对齐「安装器：extensions 子命令」卡的验收 1–5：

  ① 干净环境 ``extensions install web --from <dir>`` ⇒ 目录与 ``extensions.json`` 正确，
     重复执行**幂等**
  ② ``--ref`` 与来源不匹配 / 缺 ``shell.json`` / ``api_version`` 不符 ⇒ **明确失败**、
     退出码非 0，已装内容不被破坏
  ③ ``remove`` 后代码目录消失、``extensions.json`` 无残留、``data/`` 不受影响
  ④ 生成单元后 ``grep WEB_UI_DIR`` 落在 ``$SHEPHERD_HOME/extensions/web``
  ⑤ doctor 在工作区路径 unit 上给 WARN 且带修复提示；在实例路径上不误报

分层（与仓内其他安装器用例同口径）
    逻辑级：直接调 ``shepherd.deploy.extensions`` / ``service_unit``（快、可离线）。
    入口级：真跑 ``bash scripts/install.sh extensions …``（判据落在**同一份实现**上）。
    doctor：隔离 HOME + 临时 ``--unit-dir`` 里跑真 doctor（假 systemctl / journalctl）。

红线：用例里不出现任何本机绝对路径 —— 全部在 tmp 上构造。

Design: docs/design/configuration.md §7.4
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_install_doctor import (  # noqa: E402
    _checkout_with_venv,
    _fake_bin,
    _line,
    _out,
    _path_with,
    _run_doctor,
    _write_env,
    _write_profile_yaml,
    _write_unit,
)

from shepherd.deploy import extensions as ext  # noqa: E402
from shepherd.deploy import service_unit as su  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
PY = sys.executable


# ══════════════════════════════════════════════════════════════════════
# 夹具 · fixtures
# ══════════════════════════════════════════════════════════════════════


def _shell_src(root: Path, *, version: str = "0.1.0", api_version: int = 1,
               name: str = "demo-shell") -> Path:
    """造一个壳来源（``shell.json`` + ``ui/``）。"""
    src = root / f"src-{version}-{api_version}"
    (src / "ui").mkdir(parents=True, exist_ok=True)
    (src / "shell.json").write_text(
        json.dumps({"api_version": api_version, "name": name, "version": version,
                    "ui": "ui"}),
        encoding="utf-8",
    )
    (src / "ui" / "app.js").write_text(f"// {version}\n", encoding="utf-8")
    return src


def _vertical_src(root: Path, *, version: str = "0.1.0", api_version: int = 1) -> Path:
    """造一个垂类来源（``vertical.yaml`` + ``panel/``）。"""
    src = root / f"vert-{version}-{api_version}"
    (src / "panel").mkdir(parents=True, exist_ok=True)
    (src / "vertical.yaml").write_text(
        f"api_version: {api_version}\nkind: vertical\nname: game\nversion: {version}\n"
        "ui:\n  mode: shell\n  panel: panel/index.html\n",
        encoding="utf-8",
    )
    (src / "panel" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    return src


def _git_repo(path: Path, *, version: str = "0.1.0") -> tuple[Path, str]:
    """把 ``path`` 变成带一次提交的 git 检出（返回路径与 HEAD）。"""
    (path / "ui").mkdir(parents=True, exist_ok=True)
    (path / "shell.json").write_text(
        json.dumps({"api_version": 1, "name": "demo-shell", "version": version}),
        encoding="utf-8",
    )
    (path / "ui" / "app.js").write_text(f"// {version}\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "one"], cwd=str(path), check=True,
                   capture_output=True, env=env)
    head = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return path, head


def _manifest(home: Path) -> dict:
    return json.loads((home / "extensions.json").read_text(encoding="utf-8"))


# ══════════════════════════════════════════════════════════════════════
# ① 装 + 幂等
# ══════════════════════════════════════════════════════════════════════


def test_install_from_dir_copies_and_records(tmp_path):
    """干净环境装一次：目录、内容、``extensions.json`` 七个字段都要对。"""
    src = _shell_src(tmp_path)
    home = tmp_path / "home"

    result = ext.install("web", str(src), shepherd_home=str(home))

    assert result["action"] == "installed"
    assert (home / "extensions" / "web" / "shell.json").is_file()
    assert (home / "extensions" / "web" / "ui" / "app.js").read_text() == "// 0.1.0\n"
    entry = _manifest(home)["extensions"][0]
    assert entry["name"] == "web"
    assert entry["kind"] == "shell"
    assert entry["version"] == "0.1.0"
    assert entry["source"] == str(src.resolve())
    assert entry["sha256"] == result["sha256"]
    assert entry["installed_at"]  # 非空即可（格式是本地时区 ISO8601）


def test_install_is_idempotent(tmp_path):
    """同来源同提交 ⇒ 跳过：一个字节都不动（``installed_at`` 也不刷新）。"""
    src = _shell_src(tmp_path)
    home = tmp_path / "home"
    first = ext.install("web", str(src), shepherd_home=str(home))
    manifest_before = (home / "extensions.json").read_bytes()

    second = ext.install("web", str(src), shepherd_home=str(home))

    assert second["action"] == "unchanged"
    assert (home / "extensions.json").read_bytes() == manifest_before
    assert second["sha256"] == first["sha256"]


def test_install_skips_git_by_default_and_with_git_option(tmp_path):
    """``.git`` 默认不复制；``--with-git`` 才带（判据在落盘上）。"""
    repo, head = _git_repo(tmp_path / "repo")
    home = tmp_path / "home"

    ext.install("web", str(repo), shepherd_home=str(home))
    assert not (home / "extensions" / "web" / ".git").exists()
    assert _manifest(home)["extensions"][0]["commit"] == head

    ext.install("web", str(repo), shepherd_home=str(home), force=True, with_git=True)
    assert (home / "extensions" / "web" / ".git").exists()


# ══════════════════════════════════════════════════════════════════════
# ② 失败分因 + 已装内容不被破坏
# ══════════════════════════════════════════════════════════════════════


def test_missing_contract_fails_and_writes_nothing(tmp_path):
    src = tmp_path / "bare"
    src.mkdir()
    (src / "ui").mkdir()
    home = tmp_path / "home"

    with pytest.raises(ext.ExtensionUsageError) as err:
        ext.install("web", str(src), shepherd_home=str(home))
    assert "契约文件缺失" in str(err.value)
    assert not (home / "extensions" / "web").exists()
    assert not (home / "extensions.json").exists()


def test_source_missing_fails(tmp_path):
    with pytest.raises(ext.ExtensionUsageError) as err:
        ext.install("web", str(tmp_path / "nope"), shepherd_home=str(tmp_path / "home"))
    assert "来源不存在" in str(err.value)


def test_api_version_mismatch_keeps_installed_content(tmp_path):
    """``api_version`` 不符 ⇒ 失败，且**已经装好的那份**一个字节不动。"""
    good = _shell_src(tmp_path, version="0.1.0")
    home = tmp_path / "home"
    ext.install("web", str(good), shepherd_home=str(home))
    before = (home / "extensions" / "web" / "ui" / "app.js").read_text()

    bad = _shell_src(tmp_path, version="9.9.9", api_version=99)
    with pytest.raises(ext.ExtensionUsageError) as err:
        ext.install("web", str(bad), shepherd_home=str(home), force=True)
    assert "api_version 不匹配" in str(err.value)
    assert (home / "extensions" / "web" / "ui" / "app.js").read_text() == before
    assert _manifest(home)["extensions"][0]["version"] == "0.1.0"


def test_ref_mismatch_fails(tmp_path):
    """本地来源不在 ``--ref`` 上 ⇒ 明确失败（不猜、不静默切走）。"""
    repo, head = _git_repo(tmp_path / "repo")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    (repo / "ui" / "app.js").write_text("// second\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "two"], cwd=str(repo), check=True,
                   capture_output=True, env=env)

    with pytest.raises(ext.ExtensionUsageError) as err:
        ext.install("web", str(repo), shepherd_home=str(tmp_path / "home"), ref=head)
    assert "--ref" in str(err.value) and "不匹配" in str(err.value)


def test_ref_matching_dir_installs(tmp_path):
    repo, head = _git_repo(tmp_path / "repo")
    home = tmp_path / "home"
    result = ext.install("web", str(repo), shepherd_home=str(home), ref=head)
    assert result["action"] == "installed"
    assert result["commit"] == head


def test_git_url_with_ref_installs_that_commit(tmp_path):
    repo, head = _git_repo(tmp_path / "repo", version="0.2.0")
    home = tmp_path / "home"
    result = ext.install("web", f"file://{repo}", shepherd_home=str(home), ref=head)
    assert result["action"] == "installed"
    assert result["commit"] == head
    assert not (home / "extensions" / "web" / ".git").exists()

    with pytest.raises(ext.ExtensionUsageError):
        ext.install("web2", f"file://{repo}", shepherd_home=str(home), ref="deadbeef")


def test_conflict_without_force_then_force_replaces(tmp_path):
    """目标已存在且版本不同 ⇒ 不带 ``--force`` 拒绝并保留旧内容；带了才覆盖。"""
    home = tmp_path / "home"
    v1 = _shell_src(tmp_path, version="0.1.0")
    ext.install("web", str(v1), shepherd_home=str(home))

    v2 = _shell_src(tmp_path, version="0.2.0")
    with pytest.raises(ext.ExtensionConflictError) as err:
        ext.install("web", str(v2), shepherd_home=str(home))
    assert "已存在且版本不同" in str(err.value) and "--force" in str(err.value)
    assert (home / "extensions" / "web" / "ui" / "app.js").read_text() == "// 0.1.0\n"

    replaced = ext.install("web", str(v2), shepherd_home=str(home), force=True)
    assert replaced["action"] == "replaced"
    assert (home / "extensions" / "web" / "ui" / "app.js").read_text() == "// 0.2.0\n"
    assert _manifest(home)["extensions"][0]["version"] == "0.2.0"


def test_hand_copied_same_content_is_adopted(tmp_path):
    """手工拷进去、内容一致 ⇒ 只补记账（不改目录），不逼用户 ``--force``。"""
    src = _shell_src(tmp_path)
    home = tmp_path / "home"
    target = home / "extensions" / "web"
    target.parent.mkdir(parents=True)
    import shutil

    shutil.copytree(src, target)

    result = ext.install("web", str(src), shepherd_home=str(home))
    assert result["action"] == "adopted"
    assert _manifest(home)["extensions"][0]["name"] == "web"


# ══════════════════════════════════════════════════════════════════════
# ③ 卸载
# ══════════════════════════════════════════════════════════════════════


def test_remove_deletes_code_and_entry_but_not_data(tmp_path):
    """目录消失、清单无残留、``data/``（外部数据）不受影响。"""
    src = _shell_src(tmp_path)
    home = tmp_path / "home"
    ext.install("web", str(src), shepherd_home=str(home))
    outside = home / "data" / "extensions" / "web"
    outside.mkdir(parents=True)
    (outside / "sessions.db").write_text("db", encoding="utf-8")

    result = ext.remove("web", shepherd_home=str(home))

    assert result["action"] == "removed"
    assert not (home / "extensions" / "web").exists()
    assert _manifest(home)["extensions"] == []
    assert (outside / "sessions.db").read_text() == "db"


def test_remove_keeps_extension_internal_data(tmp_path):
    """扩展目录内自带 ``data/``（运行时数据）默认保留，并报出实际路径。"""
    src = _shell_src(tmp_path)
    home = tmp_path / "home"
    ext.install("web", str(src), shepherd_home=str(home))
    inner = home / "extensions" / "web" / "data"
    inner.mkdir()
    (inner / "state.json").write_text("{}", encoding="utf-8")

    result = ext.remove("web", shepherd_home=str(home))
    assert result["kept_data"] == str(inner)
    assert (inner / "state.json").is_file()
    assert not (home / "extensions" / "web" / "shell.json").exists()


def test_remove_unknown_fails(tmp_path):
    with pytest.raises(ext.ExtensionUsageError) as err:
        ext.remove("ghost", shepherd_home=str(tmp_path / "home"))
    assert "未安装" in str(err.value)


# ══════════════════════════════════════════════════════════════════════
# 入口级：`bash scripts/install.sh extensions …`
# ══════════════════════════════════════════════════════════════════════


def _bash_ext(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    home = tmp_path / "cli-home"
    env = {**os.environ, "HOME": str(tmp_path / "fakehome"),
           "SHEPHERD_HOME": str(home)}
    return subprocess.run(
        ["bash", str(INSTALL_SH), "extensions", *args, "--shepherd-home", str(home)],
        capture_output=True, text=True, check=False, env=env, timeout=180,
    )


def test_cli_install_list_remove_roundtrip(tmp_path):
    src = _shell_src(tmp_path)
    home = tmp_path / "cli-home"

    done = _bash_ext(tmp_path, "install", "web", "--from", str(src))
    assert done.returncode == 0, _out(done)
    assert (home / "extensions" / "web" / "shell.json").is_file()

    listed = _bash_ext(tmp_path, "list")
    assert listed.returncode == 0, _out(listed)
    assert "web" in listed.stdout and "shell" in listed.stdout and "0.1.0" in listed.stdout

    again = _bash_ext(tmp_path, "install", "web", "--from", str(src))
    assert again.returncode == 0, _out(again)
    assert "无变化" in _out(again)

    removed = _bash_ext(tmp_path, "remove", "web")
    assert removed.returncode == 0, _out(removed)
    assert not (home / "extensions" / "web").exists()


@pytest.mark.parametrize(
    "args,needle",
    [
        (("install", "web", "--from", "{tmp}/nope"), "来源不存在"),
        (("install", "bad", "--from", "{tmp}/bare"), "契约文件缺失"),
        (("install", "bad2", "--from", "{tmp}/badver"), "api_version 不匹配"),
    ],
)
def test_cli_failures_exit_nonzero(tmp_path, args, needle):
    """三类失败都必须**非 0 退出**且说清是哪一类。"""
    (tmp_path / "bare").mkdir()
    (tmp_path / "badver").mkdir()
    (tmp_path / "badver" / "shell.json").write_text(
        json.dumps({"api_version": 99, "version": "1.0"}), encoding="utf-8"
    )
    filled = tuple(a.format(tmp=tmp_path) for a in args)
    done = _bash_ext(tmp_path, *filled)
    assert done.returncode != 0, _out(done)
    assert needle in _out(done)


def test_cli_help_is_zero(tmp_path):
    done = subprocess.run(
        ["bash", str(INSTALL_SH), "extensions"], capture_output=True, text=True,
        check=False, timeout=60,
    )
    assert done.returncode == 0
    assert "extensions install" in done.stdout


# ══════════════════════════════════════════════════════════════════════
# ④ 单元生成联动
# ══════════════════════════════════════════════════════════════════════


def _unit_world(tmp_path: Path) -> tuple[Path, Path]:
    """一个能渲染 unit 的最小实例（仓库 + 假解释器 + profile + env 文件）。"""
    repo = tmp_path / "repo"
    (repo / "src" / "shepherd" / "gateway").mkdir(parents=True)
    (repo / "src" / "shepherd" / "gateway" / "run_feishu.py").write_text("# stub\n")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "startup_notify.py").write_text("# stub\n")
    (repo / ".venv" / "bin").mkdir(parents=True)
    fake = repo / ".venv" / "bin" / "python"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)

    home = tmp_path / "home"
    (home / "profiles" / "demo").mkdir(parents=True)
    (home / "profiles" / "demo" / "profile.yaml").write_text("profile:\n  id: demo\n")
    (home / "shared.env").write_text("SHEPHERD_API_KEY=\n")
    (home / "profiles" / "demo" / "profile.env").write_text("FEISHU_APP_ID=\n")
    return repo, home


def _render_unit(tmp_path: Path, home: Path, *extra: str, shepher_home_override=None) -> str:
    repo = tmp_path / "repo"
    py = sys.executable
    env = {k: v for k, v in os.environ.items()
           if k not in ("WEB_UI_DIR", "SHEPHERD_VERTICAL")}
    done = subprocess.run(
        [py, "-m", "shepherd.deploy.service_unit", "install",
         "--profile", "demo", "--repo", str(repo), "--venv", str(repo / ".venv"),
         "--home", str(tmp_path / "u-home"), "--shepherd-home", str(home),
         "--unit-dir", str(tmp_path / "units"), "--notify-python", str(repo / ".venv" / "bin" / "python"),
         *extra],
        capture_output=True, text=True, check=False, env=env, timeout=120,
    )
    assert done.returncode == 0, _out(done)
    return _out(done)


def test_unit_gets_web_ui_dir_from_instance_extension(tmp_path):
    """``extensions/web`` 存在 ⇒ 单元里写 ``WEB_UI_DIR=$SHEPHERD_HOME/extensions/web``。"""
    repo, home = _unit_world(tmp_path)
    src = _shell_src(tmp_path)
    ext.install("web", str(src), shepherd_home=str(home))

    out = _render_unit(tmp_path, home)
    unit = (tmp_path / "units" / "shepherd-demo.service").read_text(encoding="utf-8")

    expected = f"Environment=WEB_UI_DIR={home}/extensions/web"
    assert expected in unit
    assert f"WEB_UI_DIR={home}/extensions/web" in out   # 生成后打印实际写入的路径
    assert "显式设置" not in out


def test_unit_gets_vertical_and_explicit_value_wins(tmp_path):
    """``extensions/game`` 派生 ``SHEPHERD_VERTICAL``；显式给的值**永远优先**。"""
    repo, home = _unit_world(tmp_path)
    vsrc = _vertical_src(tmp_path)
    ext.install("game", str(vsrc), shepherd_home=str(home))

    _render_unit(tmp_path, home)
    unit = (tmp_path / "units" / "shepherd-demo.service").read_text(encoding="utf-8")
    assert f"Environment=SHEPHERD_VERTICAL={home}/extensions/game" in unit

    explicit = tmp_path / "dev-shell"
    explicit.mkdir()
    _render_unit(tmp_path, home, "--web-ui-dir", str(explicit), "--vertical", str(explicit),
                 "--force")
    unit = (tmp_path / "units" / "shepherd-demo.service").read_text(encoding="utf-8")
    assert f"Environment=WEB_UI_DIR={explicit}" in unit
    assert f"Environment=SHEPHERD_VERTICAL={explicit}" in unit


def test_unit_without_extensions_has_no_extension_lines(tmp_path):
    repo, home = _unit_world(tmp_path)
    _render_unit(tmp_path, home)
    unit = (tmp_path / "units" / "shepherd-demo.service").read_text(encoding="utf-8")
    assert "WEB_UI_DIR" not in unit and "SHEPHERD_VERTICAL" not in unit


# ══════════════════════════════════════════════════════════════════════
# ⑤ doctor：部署路径自检
# ══════════════════════════════════════════════════════════════════════


def _doctor_world(tmp_path: Path, *, exec_start: str) -> tuple[Path, Path]:
    """造「一个身份一个单元」的世界；``exec_start`` 决定单元跑在哪。"""
    workspace = _checkout_with_venv(tmp_path)
    home = tmp_path / "home"
    shepherd_home = home / ".shepherd"
    unit_dir = tmp_path / "units"
    _write_profile_yaml(shepherd_home, "demo", role="platform-admin")
    _write_env(shepherd_home / "shared.env", ["SHEPHERD_API_KEY=sentinel"])
    _write_env(shepherd_home / "profiles" / "demo" / "profile.env",
               ["FEISHU_APP_ID=x", "FEISHU_APP_SECRET=y"])
    _write_unit(unit_dir, "shepherd-listener.service", "demo", home,
                shepherd_home=shepherd_home, exec_start=exec_start)
    return workspace, unit_dir


def test_doctor_warns_when_unit_runs_outside_instance(tmp_path):
    """ExecStart 落在工作区 ⇒ WARN（不是 FAIL）+ 一句可复制的修复命令。"""
    workspace, unit_dir = _doctor_world(
        tmp_path, exec_start=f"{tmp_path}/ws/.venv/bin/python {tmp_path}/ws/src/shepherd/gateway/run_feishu.py"
    )
    assert workspace  # 工作区检出（仅用作「实例之外」的路径）
    proc, home = _run_doctor(
        tmp_path, "--dir", workspace, "--unit-dir", unit_dir, "--profile", "demo",
        extra_env=_path_with(_fake_bin(tmp_path, systemctl="inactive", journal="")),
    )
    line = _line(proc, "D6 部署路径")
    assert line.startswith("[WARN]"), line
    assert "实例目录之外" in line and str(tmp_path / "ws") in line
    assert "修复:" in _out(proc)
    assert "service_unit install" in _out(proc)
    assert proc.returncode == 0, _out(proc)     # 只 WARN ⇒ 不算 FAIL


def test_doctor_ok_when_unit_runs_inside_instance(tmp_path):
    """unit 指向实例目录 ⇒ D6 不误报（OK 行），且没有 WARN D6。"""
    workspace = _checkout_with_venv(tmp_path)
    home = tmp_path / "home"
    shepherd_home = home / ".shepherd"
    instance = shepherd_home / "shepherd-flow"
    (instance / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, instance / ".venv" / "bin" / "python")
    unit_dir = tmp_path / "units"
    _write_profile_yaml(shepherd_home, "demo", role="platform-admin")
    _write_env(shepherd_home / "shared.env", ["SHEPHERD_API_KEY=sentinel"])
    _write_env(shepherd_home / "profiles" / "demo" / "profile.env",
               ["FEISHU_APP_ID=x", "FEISHU_APP_SECRET=y"])
    _write_unit(unit_dir, "shepherd-listener.service", "demo", home,
                shepherd_home=shepherd_home,
                exec_start=f"{instance}/.venv/bin/python {instance}/src/shepherd/gateway/run_feishu.py")
    proc, _ = _run_doctor(
        tmp_path, "--dir", workspace, "--unit-dir", unit_dir, "--profile", "demo",
        extra_env=_path_with(_fake_bin(tmp_path, systemctl="inactive", journal="")),
    )
    line = _line(proc, "D6 部署路径")
    assert line.startswith("[OK]"), line
    assert "都在实例目录内" in line


def test_doctor_warns_when_extension_env_points_outside(tmp_path):
    """``WEB_UI_DIR`` 指向实例之外 ⇒ WARN 并**显示实际路径**。"""
    workspace, unit_dir = _doctor_world(
        tmp_path, exec_start=f"{tmp_path}/ws/.venv/bin/python {tmp_path}/ws/run.py"
    )
    unit = unit_dir / "shepherd-listener.service"
    text = unit.read_text(encoding="utf-8").replace(
        "ExecStart=", "Environment=WEB_UI_DIR=/opt/dev-shell\nExecStart="
    )
    # ExecStart 也挪进实例，单独判扩展变量那一行
    ws_path = f"{tmp_path}/ws"
    instance = tmp_path / "home" / ".shepherd" / "shepherd-flow"
    (instance / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, instance / ".venv" / "bin" / "python")
    text = text.replace(f"{ws_path}/.venv/bin/python", f"{instance}/.venv/bin/python")
    text = text.replace(f"{ws_path}/run.py", f"{instance}/run.py")
    unit.write_text(text, encoding="utf-8")

    proc, _ = _run_doctor(
        tmp_path, "--dir", workspace, "--unit-dir", unit_dir, "--profile", "demo",
        extra_env=_path_with(_fake_bin(tmp_path, systemctl="inactive", journal="")),
    )
    out = _out(proc)
    warn = [ln for ln in out.splitlines() if ln.startswith("[WARN]") and "D6 扩展变量" in ln]
    assert warn, out
    assert "/opt/dev-shell" in warn[0]
    assert f"{tmp_path}/home/.shepherd/extensions/web" in warn[0]
    assert "extensions install web" in out
