"""归档门禁「单一入口」收口（操作者复核要求）。

复核背景：批次 1 把影子门禁挂在**四个调用点**上。挂点是脆的 —— 第 5 个调用者一定漏。
本批把 ``gate.observe`` 收进 ``flow.db.archive_story``（唯一公开归档入口），调用点只传
``surface``，因此：

- ``grep -rn "_gate.observe" src/`` 只剩一处（``flow/db.py`` 的 ``_observe_archive_gate``）
- 四个既有入口各自声明 surface，**不**自己再问一次
- 同一次归档只产生**一条**影子记录（开启态下恰好一条 WARN，不多不少）
"""

from __future__ import annotations

import logging
import pathlib

import _flow_foundation_db as fx
import pytest

from shepherd.flow import db as flow_db, gate

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "shepherd"

#: 四条既有归档路径 → 各自的 surface（与实现里传的字面量一致）
SURFACES = (
    ("flow/db.py", "db.auto_archive_delivered_story"),
    ("flow/story_owner.py", "story_owner.expire_awaiting_closure"),
    ("tools/story_archive.py", "tools.story_archive"),
    ("gateway/run_feishu.py", "gateway.feishu.archive"),
)


def _sources() -> list[pathlib.Path]:
    return [
        path
        for path in SRC.rglob("*.py")
        if "__pycache__" not in path.parts and "_flywheel" not in path.parts
    ]


def test_only_one_observe_call_site_in_src():
    hits: list[tuple[str, int]] = []
    for path in _sources():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "_gate.observe" in line:
                hits.append((path.relative_to(SRC).as_posix(), number))
    assert len(hits) == 1, f"门禁影子应当只有一处调用点，实际：{hits}"
    relpath, line_no = hits[0]
    assert relpath == "flow/db.py"

    # 那一处必须在 _observe_archive_gate 里（不是散落在别处）
    lines = (SRC / relpath).read_text(encoding="utf-8").splitlines()
    owners = [
        index
        for index, line in enumerate(lines[:line_no], 1)
        if line.startswith("def ")
    ]
    assert lines[owners[-1] - 1].startswith("def _observe_archive_gate(")


@pytest.mark.parametrize("relpath, surface", SURFACES)
def test_each_archive_path_declares_surface_and_does_not_observe_itself(relpath, surface):
    text = (SRC / relpath).read_text(encoding="utf-8")
    assert f'surface="{surface}"' in text, f"{relpath} 没把发起面传下去"
    # db.py 是唯一入口本身（恰一处 observe）；其余调用点一处都不许有
    expected = 1 if relpath == "flow/db.py" else 0
    assert text.count("_gate.observe") == expected, f"{relpath} 的 observe 数量不对"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent.db"))
    conn = fx.make_db(tmp_path / "flow-archive-gate.db")
    yield conn
    conn.close()


def _story(conn, *, story_id: str, creator: str = "human") -> str:
    conn.execute(
        "INSERT INTO flow_stories (id, title, status, assignee, user_id, source_type,"
        " source_ref, created_by_incarnation, owner, reply_channel, flow, flow_status,"
        " created_at, updated_at, revision, project_id) "
        "VALUES (?, 't', 'open', '', 'u', '', '', ?, '', 'none', '', '',"
        " datetime('now'), datetime('now'), 0, '')",
        (story_id, creator),
    )
    conn.commit()
    return story_id


def test_archive_story_asks_gate_exactly_once(db, monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gate,
        "observe",
        lambda story_id, action, *, surface="", conn=None, path=None: calls.append(
            (story_id, surface)
        ),
    )
    _story(db, story_id="story-1")
    assert flow_db.archive_story("story-1") is True
    assert calls == [("story-1", "db.archive_story")]


def test_auto_archive_path_records_once_not_twice(db, monkeypatch):
    """自动归档经 archive_story ⇒ 只问一次（批次 1 是两处各自问，会记两条）。"""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gate,
        "observe",
        lambda story_id, action, *, surface="", conn=None, path=None: calls.append(
            (story_id, surface)
        ),
    )
    _story(db, story_id="story-auto", creator="agent-x#2")
    reason = flow_db.auto_archive_delivered_story("story-auto", recurring=False)
    assert reason == flow_db.ARCHIVE_REASON_INCARNATION
    assert calls == [("story-auto", "db.auto_archive_delivered_story")]
    assert db.execute("SELECT status FROM flow_stories WHERE id='story-auto'").fetchone()[0] == "archived"


def test_policy_enabled_shadow_logs_exactly_one_warning(db, caplog):
    """开启态 + 有 blocker ⇒ 恰好一条 WARN（证明没有重复记账）。"""
    db.executescript(
        "CREATE TABLE IF NOT EXISTS gate_policy (project_id TEXT PRIMARY KEY, enforce INTEGER"
        " NOT NULL DEFAULT 0)"
    )
    db.execute("INSERT INTO gate_policy (project_id, enforce) VALUES ('', 1)")
    _story(db, story_id="story-shadow", creator="agent-x#2")
    db.execute(
        "INSERT INTO flow_phases (id, story_id, title, sequence, status)"
        " VALUES ('ph-shadow', 'story-shadow', 'P', 1, 'open')"
    )
    db.commit()

    with caplog.at_level(logging.WARNING, logger="shepherd.flow.gate"):
        flow_db.archive_story("story-shadow", surface="db.archive_story")

    shadow = [r for r in caplog.records if "release_gate shadow" in r.getMessage()]
    assert len(shadow) == 1, [r.getMessage() for r in shadow]
    assert "unfinished_phase" in shadow[0].getMessage()
    # 影子模式不阻断：默认态照旧归档
    assert db.execute(
        "SELECT status FROM flow_stories WHERE id='story-shadow'"
    ).fetchone()[0] == "archived"
