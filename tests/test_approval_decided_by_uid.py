"""审批人规范 uid 快照（#405 · M1）：``decided_by_uid`` 落库 + 接线 + 老库自愈.

被测的四层 · What is under test
------------------------------
1. **落库**（``ApprovalEngine.resolve``）：``decided_by`` 机器键**原样不改**；
   ``decided_by_uid`` 写规范 uid 快照；证据写 ``context.decided_identity`` 且
   **保留既有 context key**；条件更新 ``WHERE id = ? AND status = 'pending'``
   ⇒ 重复 / 并发决策不覆盖已落的双键。
2. **老库自愈**：无 ``decided_by_uid`` 列的审批库 ⇒ ``_ensure_schema_on`` 幂等补列。
3. **接线**（``run_feishu._resolve_approval_and_notify``）：回调真走解析器，
   落 canonical uid + 证据；展示名快照跟随链接。
4. **展示名**（``people_lookup._ledger_name``）：聊天侧 uid 无 display_name 时
   跟随 active 链接取 canonical 的 display_name；未知仍空串。
5. **HTTP 投影不变**：``approval/project_actions._view`` 不暴露新列。

隔离 · Isolation
    审批库在 ``tmp_path``；身份账本用 ``SHEPHERD_IDENTITY_DB`` 指向 tmp。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import time
from pathlib import Path

import pytest

from shepherd import identity, identity_store
from shepherd.approval import project_actions
from shepherd.approval.decider_identity import resolve_decider
from shepherd.approval.engine import ApprovalEngine
from shepherd.gateway import people_lookup

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

OPEN_ID = "ou_TEST_DECIDER_ID_00000000"
OPEN_ID_2 = "ou_TEST_DECIDER_ID_22222222"
CHAT_ID = "oc_decider_chat"


def _make_ledger(path: str) -> dict:
    store = identity_store.IdentityStore(path)
    try:
        canonical = store.create_identity(
            "human", handle="canonical-person", display_name="规范姓名"
        )
        alias = store.create_identity("human", handle="chat-person", display_name="")
        store.bind("feishu", "open_id", OPEN_ID, alias.uid)
        store.bind("feishu", "open_id", OPEN_ID_2, canonical.uid)
    finally:
        store.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES ('lnk-0001', ?, ?, 'active', 'u-admin', 'p-admin', 'test',"
            " '2026-12-01', '2026-12-01')",
            (alias.uid, canonical.uid),
        )
        conn.commit()
    finally:
        conn.close()
    return {"canonical": canonical, "alias": alias, "path": path}


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    path = str(tmp_path / "identity.db")
    info = _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    return info


def _pending(engine: ApprovalEngine, **kwargs) -> str:
    req = asyncio.run(
        engine.open_request(
            "code.modify", "tool: 改配置", risk_level="P1", chat_id=CHAT_ID,
            timeout=0, **kwargs
        )
    )
    return req.id


# ══════════════════════════════════════════════════════════════════
#  1 · 落库
# ══════════════════════════════════════════════════════════════════


def test_resolve_persists_uid_snapshot_and_merges_context(tmp_path, ledger):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine, context={"origin": "cron", "nested": {"n": 1}})
    decider = resolve_decider(OPEN_ID, channel="feishu")

    ok = asyncio.run(
        engine.resolve(
            approval_id, "approve",
            decided_by=OPEN_ID,
            decided_by_name="规范姓名",
            decided_by_uid=decider.uid,
            decided_identity=decider.as_evidence(),
        )
    )
    assert ok is True
    row = engine.get(approval_id)
    assert row.status == "approved"
    assert row.decided_by == OPEN_ID              # 机器键原样
    assert row.decided_by_name == "规范姓名"
    assert row.decided_by_uid == decider.uid      # 规范 uid 快照
    ctx = row.context_dict()
    assert ctx["origin"] == "cron"                # 既有 key 保留
    assert ctx["nested"] == {"n": 1}
    assert ctx["decided_identity"]["outcome"] == "resolved"
    assert ctx["decided_identity"]["canonical_uid"] == decider.uid
    assert ctx["decided_identity"]["via"] == "binding+link"


def test_second_resolve_does_not_overwrite_the_snapshot(tmp_path, ledger):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    first = asyncio.run(
        engine.resolve(
            approval_id, "approve", decided_by=OPEN_ID, decided_by_name="甲",
            decided_by_uid=ledger["canonical"].uid,
        )
    )
    assert first is True
    # 第二次（重复 / 并发）决策：返回 False 且不覆盖已落双键 / 证据
    second = asyncio.run(
        engine.resolve(
            approval_id, "reject", decided_by=OPEN_ID_2, decided_by_name="乙",
            decided_by_uid=identity.mint_uid(),
            decided_identity={"outcome": "resolved"},
        )
    )
    assert second is False
    row = engine.get(approval_id)
    assert row.status == "approved"
    assert row.decision == "approve"
    assert row.decided_by == OPEN_ID
    assert row.decided_by_name == "甲"
    assert row.decided_by_uid == ledger["canonical"].uid
    assert row.context_dict() == {}


def test_resolve_reject_without_identity_keeps_uid_empty(tmp_path):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    asyncio.run(engine.resolve(approval_id, "reject", decided_by="audit:test"))
    row = engine.get(approval_id)
    assert row.status == "rejected"
    assert row.decided_by_uid == ""
    assert row.decided_by == "audit:test"
    assert row.context_dict() == {}


def test_broken_context_json_is_replaced_by_a_fresh_object(tmp_path):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    conn = sqlite3.connect(str(tmp_path / "flow.db"))
    try:
        conn.execute(
            "UPDATE approval_requests SET context = 'not-json' WHERE id = ?",
            (approval_id,),
        )
        conn.commit()
    finally:
        conn.close()
    asyncio.run(
        engine.resolve(
            approval_id, "approve", decided_by=OPEN_ID,
            decided_by_uid="AAAA", decided_identity={"outcome": "resolved"},
        )
    )
    assert engine.get(approval_id).context_dict() == {
        "decided_identity": {"outcome": "resolved"}
    }


def test_resolve_validates_decision_value(tmp_path):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    with pytest.raises(ValueError):
        asyncio.run(engine.resolve(approval_id, "maybe", decided_by=OPEN_ID))


# ══════════════════════════════════════════════════════════════════
#  2 · 老库自愈
# ══════════════════════════════════════════════════════════════════


def test_engine_schema_adds_decided_by_uid_on_old_dbs(tmp_path):
    """老审批库（无 decided_by_uid 列）⇒ ``_ensure_schema_on`` 幂等补列；老行空串."""
    from shepherd.approval.engine import _ensure_schema_on

    path = str(tmp_path / "old-flow.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(
            """
            CREATE TABLE approval_requests (
                id TEXT PRIMARY KEY, action TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
                risk_level TEXT NOT NULL DEFAULT 'P1', requester TEXT NOT NULL DEFAULT '',
                chat_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
                decision TEXT NOT NULL DEFAULT '', decided_by TEXT NOT NULL DEFAULT '',
                decided_by_name TEXT NOT NULL DEFAULT '', context TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                resolved_at TEXT
            );
            INSERT INTO approval_requests (id, action, status) VALUES ('apr-old', 'x', 'pending');
            """
        )
        conn.commit()
        assert "decided_by_uid" not in {
            row[1] for row in conn.execute("PRAGMA table_info(approval_requests)")
        }
        _ensure_schema_on(conn)
        _ensure_schema_on(conn)  # 幂等：第二次不炸
        row = conn.execute(
            "SELECT decided_by_uid, status FROM approval_requests WHERE id = 'apr-old'"
        ).fetchone()
    finally:
        conn.close()
    assert row["decided_by_uid"] == ""
    assert row["status"] == "pending"


# ══════════════════════════════════════════════════════════════════
#  3 · 接线：回调路径
# ══════════════════════════════════════════════════════════════════


def _extract_functions(names) -> dict:
    fns = [
        n for n in TREE.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    mod = ast.Module(body=fns, type_ignores=[])
    ns = {
        "json": json,
        "print": print,
        "time": time,
        "resolve_display_name": people_lookup.display_name,
        "decided_by_display": people_lookup.decided_by_display,
        "_sender_name_cache": {},
    }
    exec(compile(mod, f"<rf:{names}>", "exec"), ns)
    return ns


def _callback(approval_id: str):
    from shepherd.approval.adapters import FeishuApprovalAdapter

    return FeishuApprovalAdapter().parse_callback(
        {
            "event": {
                "action": {"value": {"shepherd_action": "approve", "approval_id": approval_id}},
                "operator": {"open_id": OPEN_ID},
            }
        }
    )


def test_run_feishu_callback_writes_canonical_uid_and_evidence(tmp_path, ledger):
    ns = _extract_functions(
        ["_remember_sender_name", "_display_name", "_resolve_approval_and_notify"]
    )
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    ns["approval_engine"] = engine

    asyncio.run(ns["_resolve_approval_and_notify"](_callback(approval_id)))

    row = engine.get(approval_id)
    assert row.status == "approved"
    assert row.decided_by == OPEN_ID                      # 机器键原样
    assert row.decided_by_uid == ledger["canonical"].uid  # 跟随链接后的规范 uid
    evidence = row.context_dict()["decided_identity"]
    assert evidence["outcome"] == "resolved"
    assert evidence["via"] == "binding+link"
    assert evidence["canonical_uid"] == ledger["canonical"].uid
    assert evidence["chat_uid"] == ledger["alias"].uid
    # 展示名快照跟随链接（聊天侧 uid 没 display_name → canonical 的名字）
    assert row.decided_by_name == "规范姓名"


def test_run_feishu_callback_without_ledger_still_resolves_with_empty_uid(
    tmp_path, monkeypatch
):
    """账本缺席 ⇒ 决策照常落库，``decided_by_uid=''`` + 证据 outcome=unavailable."""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing.db"))
    ns = _extract_functions(
        ["_remember_sender_name", "_display_name", "_resolve_approval_and_notify"]
    )
    ns["_remember_sender_name"](OPEN_ID, "张三")
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    ns["approval_engine"] = engine

    asyncio.run(ns["_resolve_approval_and_notify"](_callback(approval_id)))

    row = engine.get(approval_id)
    assert row.status == "approved"
    assert row.decided_by_uid == ""
    assert row.decided_by_name == "张三"
    assert row.context_dict()["decided_identity"]["outcome"] == "unavailable"


# ══════════════════════════════════════════════════════════════════
#  4 · 展示名跟随链接 + 5 · HTTP 投影不变
# ══════════════════════════════════════════════════════════════════


def test_people_lookup_follows_link_for_display_name(ledger):
    assert people_lookup._ledger_name(OPEN_ID) == "规范姓名"
    assert people_lookup._ledger_name(OPEN_ID_2) == "规范姓名"
    assert people_lookup._ledger_name("ou_UNKNOWN_000000000000000") == ""


def test_project_action_view_shape_unchanged(tmp_path, ledger):
    """HTTP 契约不变：投影**不**暴露 ``decided_by_uid`` / ``decided_identity``."""
    conn = sqlite3.connect(str(tmp_path / "flow.db"))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE approval_requests ("
            " id TEXT PRIMARY KEY, action TEXT, target TEXT, requester TEXT,"
            " status TEXT, decision TEXT, decided_by TEXT, decided_by_name TEXT,"
            " decided_by_uid TEXT, context TEXT, created_at TEXT, resolved_at TEXT)"
        )
        conn.execute(
            "INSERT INTO approval_requests VALUES"
            " ('apr-1', 'project.create', 't', 'u', 'approved', 'approve', ?, '甲',"
            "  ?, '{}', '2026-12-01', '2026-12-01')",
            (OPEN_ID, ledger["canonical"].uid),
        )
        row = conn.execute(
            "SELECT * FROM approval_requests WHERE id = 'apr-1'"
        ).fetchone()
        view = project_actions._view(row, {}, 0)
    finally:
        conn.close()
    assert "decided_by_uid" not in view
    assert "decided_identity" not in view
    assert view["decided_by"] == OPEN_ID
    assert view["decided_by_name"] == "甲"
