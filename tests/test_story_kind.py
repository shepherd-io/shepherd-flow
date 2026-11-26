"""Story.kind：需求与 Bug 是同类工作项，只是分类不同（迁移 033）。

不引入第二套状态机：kind 只影响「这是什么」，claim / delivery / acceptance 一字不改。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

import src.shepherd.flow.db as flow_db
from src.shepherd.tools import story as story_tool


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    return SimpleNamespace(db_path=db_path)


def test_kind_defaults_to_requirement(flow_env):
    story = flow_db.create_story(title="新增导出功能")
    assert story.kind == "requirement"
    with sqlite3.connect(flow_env.db_path) as conn:
        assert conn.execute(
            "SELECT kind FROM flow_stories WHERE id = ?", (story.id,)
        ).fetchone()[0] == "requirement"


def test_bug_is_a_story_kind_roundtrip(flow_env):
    bug = flow_db.create_story(title="导出按钮点两次崩溃", content="复现步骤…", kind="bug")
    assert bug.kind == "bug"
    loaded = flow_db.get_story(bug.id)
    assert loaded.kind == "bug"


def test_tool_rejects_unknown_kind_before_writing(flow_env):
    out = asyncio.run(
        story_tool.create_handler(entity="story", title="x", kind="incident")
    )
    payload = json.loads(out)
    assert payload["error"] == "无效的 kind"
    assert payload["allowed"] == ["requirement", "bug"]
    with sqlite3.connect(flow_env.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0] == 0
