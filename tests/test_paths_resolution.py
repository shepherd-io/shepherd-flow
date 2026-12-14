"""路径出口：三个库必须**整组**跟着 `SHEPHERD_HOME` 搬。

半迁移是**静默**的 —— 只要有一个库自己拼 `~/.shepherd/...`，改了 `SHEPHERD_HOME`
之后进程照跑、数据却分了家，没有任何一处会报错（只是"数据看起来不见了"）。
设计依据：`docs/design/configuration.md` §三「路径解析」。

第二节钉**工作区布局模式**（`workspace.mode`）：默认 `team` = 单团队根，
`solo` = 按 profile 分目录；`SHEPHERD_WORKSPACE` 仍然最高优先。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import pytest

from shepherd import paths


def test_three_db_paths_follow_shepherd_home(monkeypatch, tmp_path):
    """`SHEPHERD_HOME` 一改，记忆库 / 运行时库 / 流程库**整组**跟着搬。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    for name in ("SHEPHERD_DB_PATH", "SHEPHERD_RUNTIME_DB_PATH", "SHEPHERD_FLOW_DB_PATH"):
        monkeypatch.delenv(name, raising=False)

    data = str(tmp_path / "data")
    assert paths.get_data_dir() == data
    assert paths.get_memory_db_path() == os.path.join(data, "memory.db")
    assert paths.get_runtime_db_path() == os.path.join(data, "runtime.db")
    assert paths.get_flow_db_path() == os.path.join(data, "flow.db")


def test_flow_db_path_explicit_env_wins(monkeypatch):
    """显式环境变量优先（容器 / 特殊部署用）。"""
    monkeypatch.setenv("SHEPHERD_HOME", "/srv/home")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", "/srv/elsewhere/flow.db")
    assert paths.get_flow_db_path() == "/srv/elsewhere/flow.db"


def test_flow_db_module_constant_comes_from_the_outlet(tmp_path):
    """`flow/db.py` 的模块常量必须来自**同一个出口**，不自己拼 `~/.shepherd/...`。

    在新进程里验（模块常量是 **import 期**计算的，进程内改环境变量测不到）——
    这条正是"手拼路径"那个缺陷的回归判据：它会跟着 `SHEPHERD_HOME` 走。
    """
    env = {k: v for k, v in os.environ.items() if k != "SHEPHERD_FLOW_DB_PATH"}
    env["SHEPHERD_HOME"] = str(tmp_path)

    result = subprocess.run(
        [sys.executable, "-c", "import shepherd.flow.db as d; print(d.FLOW_DB_PATH)"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / "data" / "flow.db")


def test_test_session_home_is_isolated_from_the_developer_home():
    """测试会话的 `~` 必须是**临时目录** —— "跑测试不动开发者家目录"的总闸自检。

    为什么需要这道闸：框架里仍有一批模块把默认值写成 `expanduser("~/.shepherd/…")`
    （`approval/engine.py`、`process/requirement_log.py`、`cron/storage.py` …），
    它们**不走 paths 出口**，而且 `run_feishu` 在 **import 期**就连接那个库 ——
    只钉 `SHEPHERD_*` 环境变量挡不住。`tests/conftest.py` 因此在 import 期把 `HOME`
    摘到临时目录（`SHEPHERD_HOME` **反向钉住真身**：profiles 要读真实配置）。

    没人看着的闸等于没有闸 —— 这条用例把它变成红绿判据。
    判据出处：`docs/design/configuration.md` §三（跑完全量测试，家目录 `.shepherd` 零变化）。
    """
    temp_home = os.environ.get("HOME", "")

    assert temp_home.startswith(tempfile.gettempdir()), f"HOME 未被摘走: {temp_home}"
    for hardcoded in (
        "~/.shepherd/data/flow.db",
        "~/.shepherd/data/memory.db",
        "~/.shepherd/data/runtime.db",
        "~/.shepherd/data/audit.db",
    ):
        assert os.path.expanduser(hardcoded).startswith(temp_home), hardcoded


# ── 工作区布局模式 · Workspace layout mode（`workspace.mode`）─────────────
#
# 单团队模式（默认）：所有智能体共用**同一个**团队根 —— 团队知识库因此天然共享，
# 不需要跨 profile 拷文件。`solo` 保留单人安装的历史布局。


@pytest.fixture
def team_home(monkeypatch, tmp_path):
    """干净实例：`SHEPHERD_HOME` 指向空目录，工作区走配置解析（无 env 覆盖）。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.delenv("SHEPHERD_WORKSPACE", raising=False)
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    return tmp_path


def test_default_mode_is_team_and_path_is_the_team_root(team_home, monkeypatch):
    """默认 = `team`：不论什么 profile，都落在 `$SHEPHERD_HOME/workspaces/team`。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")

    assert paths.get_workspace_mode() == "team"
    assert paths.get_team_workspace_path() == str(team_home / "workspaces" / "team")
    assert paths.get_workspace_path("alice") == str(team_home / "workspaces" / "team")
    assert paths.get_workspace_path() == str(team_home / "workspaces" / "team")


def test_solo_mode_keeps_one_directory_per_profile(team_home, monkeypatch):
    """显式 `solo`：`$SHEPHERD_HOME/workspaces/<profile>`，解析顺序与历史一致。"""
    (team_home / "shared.yaml").write_text("workspace:\n  mode: solo\n", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")

    assert paths.get_workspace_mode() == "solo"
    # ① 传入的 profile 优先
    assert paths.get_workspace_path("alice") == str(team_home / "workspaces" / "alice")
    # ② 未传 ⇒ SHEPHERD_PROFILE
    assert paths.get_workspace_path() == str(team_home / "workspaces" / "bob")
    # ③ 两者都没有 ⇒ default
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    assert paths.get_workspace_path() == str(team_home / "workspaces" / "default")


def test_shepherd_workspace_env_wins_over_both_modes(team_home, monkeypatch):
    """`SHEPHERD_WORKSPACE` 非空 ⇒ 原样返回（部署 / 测试覆盖的最高优先）。"""
    explicit = str(team_home / "explicit-ws")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", explicit)
    assert paths.get_workspace_path("alice") == explicit

    (team_home / "shared.yaml").write_text("workspace:\n  mode: solo\n", encoding="utf-8")
    assert paths.get_workspace_path("alice") == explicit


def test_empty_shepherd_workspace_is_treated_as_unset(team_home, monkeypatch):
    """空串 = 未设置（env 骨架写的就是 `# SHEPHERD_WORKSPACE=` 占位）⇒ 回到模式解析。"""
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")
    assert paths.get_workspace_path("alice") == str(team_home / "workspaces" / "team")


def test_unknown_mode_fails_loudly(team_home):
    """拼错的模式**报错**而不是静默回退 —— 否则生效的是另一套目录布局。"""
    (team_home / "shared.yaml").write_text("workspace:\n  mode: teamwork\n", encoding="utf-8")
    with pytest.raises(ValueError, match="workspace.mode"):
        paths.get_workspace_mode()


def test_resolution_never_creates_directories(team_home):
    """解析 ≠ 落盘：团队模式下不得凭空多出 `workspaces/`（更没有 `workspaces/<profile>`）。"""
    paths.get_workspace_path("ghost")
    assert not (team_home / "workspaces").exists()

    (team_home / "shared.yaml").write_text("workspace:\n  mode: solo\n", encoding="utf-8")
    paths.get_workspace_path("ghost")
    assert not (team_home / "workspaces").exists()
