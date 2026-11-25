"""归档门禁「单一入口 · 阻断态」收口（批次 4）。

历史：批次 1 把影子门禁挂在**四个调用点**上；批次 2 把 ``gate.observe`` 收进
``flow.db.archive_story``（唯一公开归档入口）；**批次 4 把影子换成阻断** ——
``observe`` 已删除，不通过就抛 :class:`shepherd.flow.gate.GateBlocked`，调用点
显式处理（自动归档不动 / 工具回 blocked / 飞书回报 + 人类覆盖 / 待收口交人工）。

因此本文件的判据是：

- 全仓**没有** ``observe``（它已经不存在了，留着它就是第二套判据）
- 四个既有入口各自声明 surface，**不**自己判断能不能归档（判定只在唯一入口里）
- 归档入口每次只问一次门禁（``gate.release_gate``）；关闭态一行都不写
- 开启态不通过 ⇒ **抛异常且一行状态都不写**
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


def test_gate_observe_is_gone_everywhere() -> None:
    """批次 4 收口：``observe``（只记录不阻断）必须彻底消失。

    留着它 = 两条路径两种语义（有人还会调它「只记录」）⇒ 门禁看起来开着却是假绿。
    """
    hits: list[tuple[str, int]] = []
    for path in _sources():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "gate.observe" in line or "flow.gate.observe" in line:
                hits.append((path.relative_to(SRC).as_posix(), number))
    assert hits == [], f"observe 应当已被删除，实际还在：{hits}"
    assert "observe" not in gate.__all__


def test_archive_gate_is_asked_only_from_the_single_entry() -> None:
    """归档判定只允许出现在 ``flow/db.py::archive_story`` 的入口函数里。"""
    hits: list[str] = []
    for path in _sources():
        rel = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        if "_require_archive_gate(" in text and rel != "flow/db.py":
            hits.append(f"{rel}（不该自己判归档）")
    assert hits == [], hits

    text = (SRC / "flow" / "db.py").read_text(encoding="utf-8")
    assert text.count("def _require_archive_gate(") == 1
    # 判定点必须被 archive_story 调用（而不是又挂回调用点）
    assert "_require_archive_gate(sid, conn=working, surface=surface)" in text


@pytest.mark.parametrize("relpath, surface", SURFACES)
def test_each_archive_path_declares_surface(relpath, surface):
    text = (SRC / relpath).read_text(encoding="utf-8")
    assert f'surface="{surface}"' in text, f"{relpath} 没把发起面传下去"
    # 调用点只声明发起面，不许自己 observe / 自己发 token
    assert "gate.observe" not in text, f"{relpath} 还在用已删除的 observe"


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


def _spy_release(monkeypatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    real = gate.release_gate

    def _spy(story_id, action, **kwargs):
        calls.append((story_id, action))
        return real(story_id, action, **kwargs)

    monkeypatch.setattr(gate, "release_gate", _spy)
    return calls


def test_archive_story_asks_gate_exactly_once(db, monkeypatch):
    calls = _spy_release(monkeypatch)
    _story(db, story_id="story-1")
    assert flow_db.archive_story("story-1") is True
    assert calls == [("story-1", "archive")]


def test_auto_archive_path_asks_once_and_archives_when_closed(db, monkeypatch):
    """关闭态（无 policy 行）：自动归档照旧成功，只问一次。"""
    calls = _spy_release(monkeypatch)
    _story(db, story_id="story-auto", creator="agent-x#2")
    reason = flow_db.auto_archive_delivered_story("story-auto", recurring=False)
    assert reason == flow_db.ARCHIVE_REASON_INCARNATION
    assert calls == [("story-auto", "archive")]
    assert db.execute("SELECT status FROM flow_stories WHERE id='story-auto'").fetchone()[0] == "archived"


def test_enforced_gate_blocks_and_writes_nothing(db, caplog):
    """开启态 + 有 blocker ⇒ 抛 GateBlocked，**一行状态都不写**。"""
    db.executescript(
        "CREATE TABLE IF NOT EXISTS gate_policy (project_id TEXT PRIMARY KEY, enforce INTEGER"
        " NOT NULL DEFAULT 0)"
    )
    db.execute("INSERT INTO gate_policy (project_id, enforce) VALUES ('', 1)")
    _story(db, story_id="story-blocked", creator="agent-x#2")
    db.execute(
        "INSERT INTO flow_phases (id, story_id, title, sequence, status)"
        " VALUES ('ph-blocked', 'story-blocked', 'P', 1, 'open')"
    )
    db.commit()

    with caplog.at_level(logging.WARNING, logger="shepherd.flow.gate"), pytest.raises(
        gate.GateBlocked
    ) as caught:
        flow_db.archive_story("story-blocked", surface="db.archive_story")

    assert caught.value.surface == "db.archive_story"
    assert caught.value.result.codes == ("unfinished_phase",)
    assert caught.value.result.can_override is True
    assert db.execute(
        "SELECT status FROM flow_stories WHERE id='story-blocked'"
    ).fetchone()[0] == "open"
    # 归档没发生 ⇒ 也没有写入任何「归档时间」痕迹
    assert db.execute(
        "SELECT archived_at FROM flow_stories WHERE id='story-blocked'"
    ).fetchone()[0] is None

