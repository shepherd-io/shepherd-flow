"""项目家 · ``projects/<id>/project.yaml`` 的**惰性**落盘（#26c）。

真源 · Source of truth:

- ``docs/design/project-home.md``（目录布局 / 字段 / 惰性触发点 / 失败语义）
- ``src/shepherd/flow/projects.py``（``get_project_home`` / ``ensure_project_home`` /
  ``sync_project_home``）
- ``src/shepherd/flow/commands.py``（``create_issue`` 与 ``set_project_display_name``
  的两处提交后触发）
- ``src/shepherd/paths.py``（``get_projects_dir``）

本卡断言九件事（每件都是**可失败**的判据）:

1. ``create_project`` **零文件副作用**：目录和清单都不存在，连 ``projects/`` 根都不建。
2. 第一次 ``add_path`` ⇒ 目录 + ``project.yaml`` 出现，字段与 DB 一致；
   目录里**只有**清单（没有 ``knowledge/``、没有工程子目录）。
3. 第一次 ``create_issue`` ⇒ 同样落盘（``workspace_mode='none'`` 的管理型项目也成立）。
4. 幂等：连续 ensure，内容逐字不变（内容一致就不重写）。
5. ``display_name`` 变更：已存在清单被同步；不存在清单时改名**不创建**目录。
6. 清单被手改成错误值 ⇒ 下次 ensure 重写回 DB 事实。
7. ``knowledge/`` 始终不存在。
8. ``SHEPHERD_HOME`` 指向 tmp ⇒ 路径跟随；非法 ``project_id`` 不逃逸目录。
9. 落盘失败（``os.replace`` 抛 OSError）⇒ 业务仍成功，**不抛**异常。

⚠️ 只跑本批：``pytest tests/test_project_home.py -q``
"""

from __future__ import annotations

import os
from pathlib import Path

import _flow_foundation_db as fx
import pytest
import yaml

from shepherd import paths as spaths
from shepherd.flow import commands, subjects
from shepherd.flow import db as flow_db
from shepherd.flow import projects as P

PROJECT_ID = "project-home0001"
OWNER_UID = "human-h1"
AGENT_UID = "agent-a"

MANIFEST_FIELDS = {
    "schema",
    "id",
    "name",
    "display_name",
    "workspace_mode",
    "created_at",
}


# ── helpers ──────────────────────────────────────────────────────────


def _root() -> Path:
    return Path(spaths.get_projects_dir())


def _home(project_id: str) -> Path:
    return Path(P.get_project_home(project_id))


def _manifest(project_id: str) -> Path:
    return Path(P.get_project_manifest_path(project_id))


def _load(project_id: str) -> dict:
    return yaml.safe_load(_manifest(project_id).read_text(encoding="utf-8"))


def _db_fact(project_id: str) -> dict:
    project = P.get_project(project_id)
    return {
        "schema": P.PROJECT_MANIFEST_SCHEMA,
        "id": project.id,
        "name": project.name,
        "display_name": project.display_name,
        "workspace_mode": project.workspace_mode,
        "created_at": project.created_at,
    }


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    """真 schema + 真命令服务的临时 flow.db（成员由 ``create_project`` 自举）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = str(tmp_path / "flow-home.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path, raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path, raising=False)
    conn = fx.make_db(path)
    fx.add_account(conn, AGENT_UID, owner_uid=OWNER_UID)
    fx.bind_agent(AGENT_UID, OWNER_UID)
    fx.add_account(conn, OWNER_UID, kind="human")
    yield conn
    conn.close()


def _credential() -> subjects.Credential:
    return subjects.Credential(
        AGENT_UID, key_label="k-a", authz_revision=1, owner_uid=OWNER_UID
    )


def _owner_credential() -> subjects.Credential:
    """人类 owner 的凭据（``project:update`` 历史要求 owner；#110 起 maintainer 也可）。"""
    return subjects.Credential(OWNER_UID, key_label="k-h", authz_revision=1)


# ══════════════════════════════════════════════════════════════════════
# ① create_project 零文件副作用
# ══════════════════════════════════════════════════════════════════════


def test_create_project_touches_no_files():
    project = P.create_project("惰性项目", project_key="LAZY")
    assert project.id.startswith("project-")
    assert not _home(project.id).exists()
    assert not _manifest(project.id).exists()
    # 连 ``projects/`` 根都不该被顺手建出来
    assert not _root().exists()


def test_read_paths_never_create_anything():
    project = P.create_project("只被读的项目", project_key="READ")
    P.list_projects()
    assert P.get_project(project.id).id == project.id
    assert P.list_paths(project.id) == []
    assert P.get_project_opt(project.name) is not None
    assert not _home(project.id).exists()
    assert not _root().exists()


# ══════════════════════════════════════════════════════════════════════
# ② 第一次 add_path ⇒ 落盘（字段与 DB 一致 · 不建 knowledge/ 不建工程子目录）
# ══════════════════════════════════════════════════════════════════════


def test_first_add_path_materialises_manifest(tmp_path):
    project = P.create_project("首路径项目", project_key="FPA")
    P.add_path(project.id, str(tmp_path / "repo"), name="app")

    home = _home(project.id)
    manifest = _manifest(project.id)
    assert home.is_dir()
    assert manifest.is_file()
    assert manifest.name == P.PROJECT_MANIFEST_NAME

    data = _load(project.id)
    assert set(data) == MANIFEST_FIELDS
    assert data == _db_fact(project.id)
    assert data["schema"] == 1
    assert data["workspace_mode"] == "integrated"

    # 只建元数据目录：没有 knowledge/，没有工程子目录，目录里只有清单
    names = sorted(p.name for p in home.iterdir())
    assert names == [P.PROJECT_MANIFEST_NAME]
    assert not (home / "knowledge").exists()


# ══════════════════════════════════════════════════════════════════════
# ③ 第一次 create_issue ⇒ 落盘（管理型项目 workspace_mode='none' 也成立）
# ══════════════════════════════════════════════════════════════════════


def test_first_create_issue_materialises_manifest(engine):
    project = P.create_project(
        "管理型项目",
        project_key="MGMT",
        created_by=OWNER_UID,
        agent_uid=AGENT_UID,
        workspace_mode="none",
    )
    # 建项目本身仍然零副作用
    assert not _home(project.id).exists()

    result = commands.create_issue(
        _credential(),
        project_id=project.id,
        title="第一张卡",
        # 052 · 0.4.0：task_required 默认 ON，新 Issue 必须带至少一个 Task
        phases=[{"title": "P1", "tasks": [{"title": "T1"}]}],
    )
    assert result.ok, result.to_dict()

    data = _load(project.id)
    assert data == _db_fact(project.id)
    assert data["workspace_mode"] == "none"
    assert data["display_name"] == ""
    # 管理型项目没有工程，落盘也不许顺手造工程子目录
    assert sorted(p.name for p in _home(project.id).iterdir()) == [
        P.PROJECT_MANIFEST_NAME
    ]
    assert not (_home(project.id) / "knowledge").exists()


# ══════════════════════════════════════════════════════════════════════
# ④ 幂等：内容一致就不重写（连续两次，逐字相同）
# ══════════════════════════════════════════════════════════════════════


def test_ensure_is_idempotent_and_content_stable(tmp_path):
    project = P.create_project("幂等项目", project_key="IDEM")
    first = P.ensure_project_home(project.id)
    text1 = _manifest(project.id).read_text(encoding="utf-8")
    second = P.ensure_project_home(project.id)
    text2 = _manifest(project.id).read_text(encoding="utf-8")

    assert first == second == P.get_project_home(project.id)
    assert text1 == text2
    # 内容一致 ⇒ 不写（文件里没有多余内容，也不产生 tmp 残留）
    assert sorted(p.name for p in Path(first).iterdir()) == [P.PROJECT_MANIFEST_NAME]


def test_ensure_unknown_project_creates_nothing(tmp_path):
    assert P.ensure_project_home(PROJECT_ID) == ""
    assert not _root().exists()


# ══════════════════════════════════════════════════════════════════════
# ⑤ display_name 变更：已存在清单被同步；不存在清单时改名不创建目录
# ══════════════════════════════════════════════════════════════════════


def test_rename_syncs_existing_manifest(engine, tmp_path):
    project = P.create_project(
        "改名项目", project_key="RENM", created_by=OWNER_UID, agent_uid=AGENT_UID
    )
    P.add_path(project.id, str(tmp_path / "repo"))
    assert _load(project.id)["display_name"] == ""

    result = commands.set_project_display_name(
        _owner_credential(), project_id=project.id, display_name="新显示名"
    )
    assert result.ok, result.to_dict()
    assert result.data["changed"] is True

    data = _load(project.id)
    assert data["display_name"] == "新显示名"
    assert data == _db_fact(project.id)


def test_rename_without_home_keeps_lazy(engine):
    project = P.create_project(
        "非惰性反例", project_key="LAZR", created_by=OWNER_UID, agent_uid=AGENT_UID
    )
    assert not _home(project.id).exists()

    result = commands.set_project_display_name(
        _owner_credential(), project_id=project.id, display_name="只在库里改"
    )
    assert result.ok, result.to_dict()
    # 改名不负责把从未用过的项目落盘
    assert not _home(project.id).exists()
    assert not _root().exists()
    # 下次首次使用时按**当时**的 DB 事实生成
    P.ensure_project_home(project.id)
    assert _load(project.id)["display_name"] == "只在库里改"


# ══════════════════════════════════════════════════════════════════════
# ⑥ 清单被手改 ⇒ 下次 ensure 重写回 DB 事实（DB 是唯一真源）
# ══════════════════════════════════════════════════════════════════════


def test_hand_edited_manifest_is_overwritten_from_db(tmp_path):
    project = P.create_project("手改项目", project_key="HAND")
    P.ensure_project_home(project.id)
    manifest = _manifest(project.id)
    manifest.write_text(
        "schema: 99\nid: someone-else\nname: 假名字\n"
        "display_name: 假显示名\nworkspace_mode: none\ncreated_at: 1999\n",
        encoding="utf-8",
    )

    P.ensure_project_home(project.id)
    assert _load(project.id) == _db_fact(project.id)


# ══════════════════════════════════════════════════════════════════════
# ⑦/⑧ 路径跟随 SHEPHERD_HOME · 非法 project_id 不逃逸
# ══════════════════════════════════════════════════════════════════════


def test_home_follows_shepherd_home(tmp_path, monkeypatch):
    # 夹具用 ``SHEPHERD_PROJECTS_DIR`` 隔离；这条用例要验**默认推导**，先摘掉覆盖
    monkeypatch.delenv("SHEPHERD_PROJECTS_DIR", raising=False)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "gnome"))
    assert P.get_project_home("project-abc") == os.path.join(
        str(tmp_path / "gnome"), "projects", "project-abc"
    )
    assert P.get_project_manifest_path("project-abc") == os.path.join(
        str(tmp_path / "gnome"), "projects", "project-abc", "project.yaml"
    )
    # 解析函数**只给路径**：什么都没建
    assert not (tmp_path / "gnome").exists()


def test_projects_dir_env_override_wins(tmp_path, monkeypatch):
    """``SHEPHERD_PROJECTS_DIR`` 优先于 ``SHEPHERD_HOME``（与 ``SHEPHERD_PROFILES_DIR`` 同款）.

    这条是**测试隔离的承重墙**：CLI 端到端用例用子进程，只能继承环境变量。
    """
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "gnome"))
    monkeypatch.setenv("SHEPHERD_PROJECTS_DIR", str(tmp_path / "elsewhere"))
    assert P.get_project_home("project-abc") == os.path.join(
        str(tmp_path / "elsewhere"), "project-abc"
    )


@pytest.mark.parametrize("bad", ["", "   ", ".", "..", "a/b", "a\\b", "../escape"])
def test_illegal_project_id_never_escapes(bad):
    assert P.get_project_home(bad) == ""
    assert P.get_project_manifest_path(bad) == ""
    assert P.ensure_project_home(bad) == ""
    assert not _root().exists()
    # 没有在 projects/ 的**外面**造出任何东西
    assert not (_root().parent / "escape").exists()


# ══════════════════════════════════════════════════════════════════════
# ⑨ 落盘失败不反噬业务（os.replace 抛 OSError）
# ══════════════════════════════════════════════════════════════════════


def test_write_failure_does_not_break_business(tmp_path, monkeypatch):
    project = P.create_project("磁盘不听话", project_key="FAIL")
    real_replace = os.replace

    def _boom(*args, **kwargs):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(P.os, "replace", _boom)
    path = P.add_path(project.id, str(tmp_path / "repo"))  # 不抛
    assert path.project_id == project.id
    assert P.list_paths(project.id)  # 库里真的写进去了
    assert not _manifest(project.id).exists()
    # 目录建了、清单没写成，也没有 tmp 残留
    assert sorted(p.name for p in _home(project.id).iterdir()) == []

    # 只还原这一个补丁：``monkeypatch.undo()`` 会把 conftest 的隔离（flow.db /
    # projects 根）一起撤掉 —— 那条路会让用例写到真实实例目录。
    monkeypatch.setattr(P.os, "replace", real_replace)
    P.ensure_project_home(project.id)  # 下次访问自动重试
    assert _load(project.id) == _db_fact(project.id)


def test_write_failure_does_not_break_create_issue(engine, monkeypatch):
    project = P.create_project(
        "建卡也要活", project_key="CARD", created_by=OWNER_UID, agent_uid=AGENT_UID
    )

    def _boom(*args, **kwargs):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(P.os, "replace", _boom)
    result = commands.create_issue(
        _credential(),
        project_id=project.id,
        title="照样建",
        phases=[{"title": "P1", "tasks": [{"title": "T1"}]}],
    )
    assert result.ok, result.to_dict()
    assert not _manifest(project.id).exists()


# ══════════════════════════════════════════════════════════════════════
# 清单字段恒定（防漂移：字段集合变动必须改文档与契约）
# ══════════════════════════════════════════════════════════════════════


def test_manifest_field_set_is_fixed():
    project = P.create_project("字段口径", project_key="FIEL")
    assert set(P.project_manifest(project)) == MANIFEST_FIELDS
