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


def test_type_defaults_to_story(flow_env):
    story = flow_db.create_story(title="新增导出功能")
    assert story.type == "story"
    with sqlite3.connect(flow_env.db_path) as conn:
        assert conn.execute(
            "SELECT type FROM flow_stories WHERE id = ?", (story.id,)
        ).fetchone()[0] == "story"


def test_bug_is_an_issue_type(flow_env):
    bug = flow_db.create_story(title="导出按钮点两次崩溃", content="复现步骤…", type="bug")
    assert bug.type == "bug"
    loaded = flow_db.get_story(bug.id)
    assert loaded.type == "bug"


def test_tool_rejects_unknown_type_before_writing(flow_env):
    out = asyncio.run(
        story_tool.create_handler(entity="story", title="x", type="incident")
    )
    payload = json.loads(out)
    assert payload["error"] == "无效的 type"
    assert payload["allowed"] == ["story", "bug"]
    with sqlite3.connect(flow_env.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0] == 0
