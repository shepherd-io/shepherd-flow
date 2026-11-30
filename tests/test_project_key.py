"""项目 KEY：创建时显式提供、2–6 位大写字母/数字、创建后不可改。

真源：
- ``flow/projects.py::normalize_project_key`` / ``create_project``
- ``flow/issues.py::ensure_project_key``（空 KEY ⇒ 明确报错，不再静默生成 PRJ）
- ``GET /v1/projects`` 投影 ``project_key``
"""

from __future__ import annotations

import sqlite3
import sys

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import issues as issue_store
from shepherd.flow import projects as P


@pytest.fixture()
def flow_env(tmp_path, monkeypatch):
    flow_path = str(tmp_path / "flow-key.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()
    return flow_path


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def test_project_key_is_required_and_saved_verbatim(flow_env):
    with pytest.raises(P.ProjectKeyInvalid) as exc:
        P.create_project("中文项目")
    assert "必填" in str(exc.value)

    project = P.create_project("中文项目", project_key="GAME01")
    assert project.project_key == "GAME01"
    assert P.get_project(project.id).project_key == "GAME01"


def test_project_key_shape_is_2_to_6_uppercase_alnum(flow_env):
    assert P.normalize_project_key("PAY") == "PAY"
    assert P.normalize_project_key("GAME01") == "GAME01"
    assert P.normalize_project_key("12") == "12"

    for bad in ("", "A", "ABCDEFG", "pay", "PA-Y", "中文", "PAY 1"):
        with pytest.raises(P.ProjectKeyInvalid):
            P.normalize_project_key(bad)


def test_duplicate_key_is_rejected_and_does_not_create_second_row(flow_env):
    P.create_project("first", project_key="SAME")
    with pytest.raises(P.ProjectConflict) as exc:
        P.create_project("second", project_key="SAME")
    assert "KEY" in str(exc.value) or "key" in str(exc.value).lower()
    assert [p.name for p in P.list_projects()] == ["first"]


def test_issue_key_uses_explicit_project_key(flow_env):
    project = P.create_project("中文项目", project_key="XL")
    conn = _connect(flow_env)
    try:
        for index in (1, 2):
            issue_id = f"story-key-{index}"
            conn.execute(
                "INSERT INTO issues (id, title, status, project_id, created_at, updated_at)"
                " VALUES (?, 't', 'open', ?, datetime('now', 'localtime'),"
                " datetime('now', 'localtime'))",
                (issue_id, project.id),
            )
            assert issue_store.assign_issue_key(conn, issue_id, project.id) == f"XL-{index}"
        conn.commit()
    finally:
        conn.close()


def test_empty_legacy_key_fails_loudly_instead_of_prj(flow_env):
    conn = _connect(flow_env)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, description, created_by, project_key)"
            " VALUES ('project-legacy', '老项目', '', 'test', '')"
        )
        conn.commit()
        with pytest.raises(issue_store.ProjectKeyMissing) as exc:
            issue_store.ensure_project_key(conn, "project-legacy")
        assert "不能" in str(exc.value) and "自动生成" in str(exc.value)
    finally:
        conn.close()
