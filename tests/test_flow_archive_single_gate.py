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

import ast
import logging
import pathlib

import _flow_foundation_db as fx
import pytest

from shepherd.flow import db as flow_db, gate

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "shepherd"

#: 四条既有归档路径 → 各自的 surface（与实现里传的字面量一致）
SURFACES = (
    ("flow/db.py", "db.auto_archive_delivered_story"),
    ("flow/issue_owner.py", "issue_owner.expire_awaiting_closure"),
    ("tools/issue_archive.py", "tools.issue_archive"),
    ("gateway/run_feishu.py", "gateway.feishu.archive"),
)


def _sources() -> list[pathlib.Path]:
    return [
        path
        for path in SRC.rglob("*.py")
        if "__pycache__" not in path.parts and "_flywheel" not in path.parts
    ]


def _function_source(text: str, name: str) -> str:
    """取 ``flow/db.py`` 里某个顶层函数的源码（结构断言用，比找字面量稳）。"""
    tree = ast.parse(text)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"flow/db.py 里找不到 {name}()")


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
    """终态判定只允许出现在**写入方**里（不许挂回调用点）。

    2026-11 补丁：``_require_archive_gate`` 泛化为 ``_require_story_gate``（带 ``action``）。
    036 上线前补口：完成（``done`` / ``resolved``）的判定与写入一起搬到
    ``flow/completion.py::resolve_issue`` —— ``update_story_status`` 只转发，
    不再自己问门禁；于是「问门禁」的两个写入方是 ``db.archive_story``（归档）
    与 ``completion.resolve_issue``（完成）。
    """
    hits: list[str] = []
    for path in _sources():
        rel = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        if "_require_story_gate(" in text and rel != "flow/db.py":
            hits.append(f"{rel}（不该自己判归档/完成）")
    assert hits == [], hits

    text = (SRC / "flow" / "db.py").read_text(encoding="utf-8")
    assert text.count("def _require_story_gate(") == 1
    # 归档判定：唯一公开归档入口自己问（ACTION_ARCHIVE）
    body = _function_source(text, "archive_story")
    assert "_require_story_gate(" in body, "archive_story 是归档写入方，必须自己问门禁"
    assert "ACTION_ARCHIVE" in body, "archive_story 问门禁时用错了 action"

    # 完成判定：唯一完成写入者自己问（ACTION_COMPLETE）。工具层与命令层都不许自己判。
    completion_text = (SRC / "flow" / "completion.py").read_text(encoding="utf-8")
    assert "release_gate(" in completion_text, "完成服务必须自己问发布门禁"
    assert "ACTION_COMPLETE" in completion_text, "完成服务问门禁时用错了 action"
    assert "require_resolution_ready(" in completion_text, "完成服务必须过 resolved 守卫"
    # 转发方（update_story_status）不再自己写判定
    body = _function_source(text, "update_story_status")
    assert "_require_story_gate(" not in body
    assert "require_resolution_ready(" not in body
    assert "resolve_issue(" in body, "update_story_status 必须转发到完成服务"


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
        "INSERT INTO issues (id, title, status, assignee, user_id, source_type,"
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


def test_update_story_status_archived_forwards_to_archive_story(db, monkeypatch):
    """``update_story_status(id,'archived')`` 不是第二个归档写入者：转发 + 只问一次门禁。

    曾经它自己写 ``UPDATE ... status='archived'``，绕过门禁全靠 024 触发器兜底 ——
    那是「最后一道」，不该当「第一道」用。
    """
    calls = _spy_release(monkeypatch)
    _story(db, story_id="story-via-status")
    flow_db.update_story_status("story-via-status", "archived")
    assert calls == [("story-via-status", "archive")]
    row = db.execute(
        "SELECT status, archived_at FROM issues WHERE id='story-via-status'"
    ).fetchone()
    assert row[0] == "archived"
    assert row[1]                    # 归档时间仍然落上（老的兼容语义不变）


def test_update_story_status_done_asks_complete_gate(db, monkeypatch):
    """``update_story_status(id,'done')`` 仍受 ``gate_policy`` 约束（问的是 complete），
    但落点是 ``resolved``（036 上线前补口：done 只当老动作名）。"""
    calls = _spy_release(monkeypatch)
    _story(db, story_id="story-done")
    # 完成收口只接受 in_progress（#46）；本用例只验门禁，不起 Flow。
    db.execute("UPDATE issues SET status='in_progress' WHERE id='story-done'")
    db.commit()
    flow_db.update_story_status("story-done", "done")
    assert calls == [("story-done", "complete")]
    assert db.execute(
        "SELECT status FROM issues WHERE id='story-done'"
    ).fetchone()[0] == "resolved"


def test_auto_archive_path_asks_once_and_archives_when_closed(db, monkeypatch):
    """关闭态（无 policy 行）：自动归档照旧成功，只问一次。"""
    calls = _spy_release(monkeypatch)
    _story(db, story_id="story-auto", creator="agent-x#2")
    reason = flow_db.auto_archive_delivered_story("story-auto", recurring=False)
    assert reason == flow_db.ARCHIVE_REASON_INCARNATION
    assert calls == [("story-auto", "archive")]
    assert db.execute("SELECT status FROM issues WHERE id='story-auto'").fetchone()[0] == "archived"


def test_enforced_gate_blocks_and_writes_nothing(db, caplog):
    """开启态 + 有 blocker ⇒ 抛 GateBlocked，**一行状态都不写**。"""
    db.execute(
        "INSERT INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
        "VALUES ('', 1, 1, 'tester')"
    )
    _story(db, story_id="story-blocked", creator="agent-x#2")
    db.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence, status)"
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
        "SELECT status FROM issues WHERE id='story-blocked'"
    ).fetchone()[0] == "open"
    # 归档没发生 ⇒ 也没有写入任何「归档时间」痕迹
    assert db.execute(
        "SELECT archived_at FROM issues WHERE id='story-blocked'"
    ).fetchone()[0] is None

