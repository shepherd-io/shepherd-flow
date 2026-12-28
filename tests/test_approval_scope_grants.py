"""审批作用域 · 引擎 + 自防护接线（0.8.0 · #213 · M2）· §10.2 #1–#11 + wiring.

设计文档 · Design: docs/design/approval-scope.md §3.4 / §6.2 / §6.5 / §7 / §10.2.

覆盖 · Coverage (设计 §10.2 1–11 + M2 接线):

  1. 伪造 scope（不可记忆的卡点 ``approve_always`` ⇒ ``once`` + ``grant_refused:ineligible``）
  2. 跨 profile（A 的 always grant 对 B 不命中；自防护侧仍发卡）
  3. 写不进门（write 形态 ``eligible=false``；即使库里有同键 grant 也不走 grant 路径）
  4. 扫描不完整 / 5. 无证据 unknown ⇒ ``eligible=false`` ⇒ ``once``
  6. 过期 / 撤销即失效（lookup miss ⇒ 重新发卡）
  7. 冒名复用（covered 行 ``decided_by='grant:<id>'`` + ``scope`` 一致 + ``use_count`` 只 +1）
  8. 重放（同一 approval_id 第二次 resolve False、不重复建 grant）
  9. 并发（两线程一个 always 一个 reject ⇒ 只有一个成功、状态一致）
 10. upsert 幂等（同 (profile, pattern_key) 两次授予 ⇒ 1 行、刷新）
 11. session 衰减（换 session_id / 清进程内表 ⇒ 旧 session grant 不命中；always 仍命中）

  另：``granted_by_uid`` 快照（显式 / 空串不阻断 / resolve_decider 跟随链接）、事务回滚、
  ``set_session_id`` 接线（core/loop.py 两处 + cron/executor.py）、flow/db 必需对象。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

import pytest

from shepherd import identity_store
from shepherd.approval import grants
from shepherd.approval.engine import ApprovalEngine
from shepherd.approval.pattern import derive_scope_hint
from shepherd.cron import executor as cron_executor
from shepherd.flow import db as flow_db
from shepherd.paths import get_framework_root
from shepherd.security import self_guard as sg

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")
LOOP_PY = Path(__file__).resolve().parents[1] / "src/shepherd/core/loop.py"

PROFILE = "muyangren"
OTHER_PROFILE = "profile-b"
KEY = "self_modify|python3|c|~/.shepherd/data|select"
HUMAN = "ou_TEST_HUMAN_0001"
HUMAN_NAME = "张三"
SESSION = "ses-scope-1"


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    """隔离 HOME / SHEPHERD_HOME / 保护目录 / 审计库 / flow.db / 身份账本."""
    home = tmp_path / "home"
    data = home / ".shepherd" / "data"
    data.mkdir(parents=True)
    shome = tmp_path / "shome"
    prof = shome / "profiles" / PROFILE
    prof.mkdir(parents=True)
    (prof / "profile.yaml").write_text("role: platform-admin\n", encoding="utf-8")
    flow_db_path = tmp_path / "flow.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHEPHERD_HOME", str(shome))
    monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_db_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS", f"{data}:{FRAMEWORK_SRC}"
    )
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.delenv("SHEPHERD_LANGUAGE", raising=False)

    saved = (sg._engine, sg._adapter)
    grants.clear_session_grants()
    sg.set_session("oc_scope", PROFILE)
    sg.set_session_id(SESSION)
    yield {
        "home": home,
        "data": data,
        "shome": shome,
        "tmp": tmp_path,
        "flow_db": str(flow_db_path),
        "audit_db": str(tmp_path / "audit-test" / "audit.db"),
    }
    sg._engine, sg._adapter = saved
    sg.set_session("", "")
    sg.set_session_id("")
    grants.clear_session_grants()


class _CardRecorder:
    """假适配器：记下发过的卡并立即拒绝（不让人等 600s）."""

    def __init__(self, engine: ApprovalEngine) -> None:
        self.engine = engine
        self.cards: list = []

    async def send_approval_request(self, chat_id: str, req) -> bool:
        self.cards.append(req)
        await self.engine.resolve(req.id, "reject", decided_by=HUMAN)
        return True

    async def send_approval_resolved(self, chat_id: str, req) -> None:
        return None


@pytest.fixture
def engine(_env):
    eng = ApprovalEngine(db_path=_env["flow_db"])
    return eng


@pytest.fixture
def wired(engine):
    """把真引擎 + 记录型适配器注入 self_guard（用例后由 ``_env`` 还原）."""
    adapter = _CardRecorder(engine)
    sg.set_approval_deps(engine, adapter)
    return engine, adapter


# ── helpers ─────────────────────────────────────────────────────────────────


def _scope_ctx(
    *,
    profile: str = PROFILE,
    session_id: str = SESSION,
    pattern_key: str = KEY,
    eligible: bool = True,
    **extra,
) -> dict:
    if not eligible:
        return {"eligible": False}
    ctx = {
        "eligible": True,
        "pattern_key": pattern_key,
        "pattern_label": "python3 c · ~/.shepherd/data · SELECT",
        "category": "self_modify",
        "verb": "python3",
        "form": "c",
        "target": "~/.shepherd/data",
        "evidence": "select",
        "session_id": session_id,
        "profile": profile,
    }
    ctx.update(extra)
    return ctx


def _open_pending(
    engine: ApprovalEngine,
    context: dict | None = None,
    *,
    target: str = "terminal: demo",
    requester: str = f"agent:{PROFILE}",
):
    return asyncio.run(
        engine.open_request(
            "code.modify",
            target,
            risk_level="P0",
            requester=requester,
            chat_id="oc_chat",
            context=context if context is not None else {"scope": _scope_ctx()},
            timeout=0,
        )
    )


def _grants_rows(flow_db_path: str) -> list[dict]:
    conn = sqlite3.connect(flow_db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM approval_grants ORDER BY granted_at")]
    finally:
        conn.close()


def _audit_rows(audit_db: str) -> list[dict]:
    if not os.path.exists(audit_db):
        return []
    conn = sqlite3.connect(audit_db)
    conn.row_factory = sqlite3.Row
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'self_guard_events'"
        ).fetchone()
        if not exists:
            return []
        return [dict(r) for r in conn.execute("SELECT * FROM self_guard_events ORDER BY id")]
    finally:
        conn.close()


def _eligible_command(data) -> str:
    """M1 §4.3 样例 1：走到审批且可记忆的只读查询."""
    return (
        f"cd {data} && python3 -c \"import sqlite3; "
        "c=sqlite3.connect('runtime.db'); "
        "print(c.execute('SELECT * FROM sessions').fetchall())\""
    )


def _make_ledger(path: str) -> dict:
    """身份账本：alias（绑定 HUMAN）→ active link → canonical（带 display_name）."""
    import uuid

    store = identity_store.IdentityStore(path)
    try:
        canonical = store.create_identity("human", handle="canonical-person", display_name="规范姓名")
        alias = store.create_identity("human", handle="chat-person", display_name="")
        store.bind("feishu", "open_id", HUMAN, alias.uid)
    finally:
        store.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES (?, ?, ?, 'active', 'u-admin', 'p-admin', 'test', '2026-12-01', '2026-12-01')",
            (f"lnk-{uuid.uuid4().hex[:8]}", alias.uid, canonical.uid),
        )
        conn.commit()
    finally:
        conn.close()
    return {"canonical": canonical, "alias": alias}


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #1 · 伪造 scope
# ════════════════════════════════════════════════════════════════════════


def test_forged_always_on_ineligible_card_is_once_with_refusal_audit(_env, engine):
    """#1：不可记忆的卡被塞 ``approve_always`` ⇒ 照批但 ``scope='once'``、无 grant、审计."""
    req = _open_pending(engine, {"scope": {"eligible": False}})
    ok = asyncio.run(
        engine.resolve(
            req.id, "approve",
            decided_by=HUMAN, decided_by_name=HUMAN_NAME, decided_by_uid="u-1",
            scope="always",
        )
    )
    assert ok is True
    fresh = engine.get(req.id)
    assert fresh.status == "approved"
    assert fresh.scope == "once"
    assert _grants_rows(_env["flow_db"]) == []
    refusals = [r for r in _audit_rows(_env["audit_db"]) if r["matched"] == "grant_refused:ineligible"]
    assert len(refusals) == 1
    assert refusals[0]["decision"] == "allow"
    assert refusals[0]["tool_name"] == "approval.grants"


def test_forged_session_on_card_without_session_id_is_once_with_refusal(_env, engine):
    """``approve_session`` 但 session id 为空 ⇒ 本次照批、``scope='once'``、``no_session`` 审计."""
    req = _open_pending(engine, {"scope": _scope_ctx(session_id="")})
    ok = asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="session"))
    assert ok is True
    assert engine.get(req.id).scope == "once"
    assert grants.session_grant_count()["patterns"] == 0
    assert any(
        r["matched"] == "grant_refused:no_session" for r in _audit_rows(_env["audit_db"])
    )


def test_unknown_profile_is_refused_even_if_context_claims_eligible(_env, engine):
    """context 说 eligible 但 profile 解析不出来 ⇒ ``unknown_profile`` 拒绝授予."""
    req = _open_pending(
        engine,
        {"scope": _scope_ctx(profile="", session_id=SESSION)},
        requester="user:someone",
    )
    ok = asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="always"))
    assert ok is True
    assert engine.get(req.id).scope == "once"
    assert _grants_rows(_env["flow_db"]) == []
    assert any(
        r["matched"] == "grant_refused:unknown_profile" for r in _audit_rows(_env["audit_db"])
    )


def test_resolve_rejects_unknown_scope_value(engine):
    """``scope`` 必须是闭集 once / session / always（非法取值 ``ValueError``）."""
    req = _open_pending(engine)
    for bad in ("forever", "", "Always", None):
        with pytest.raises(ValueError):
            asyncio.run(engine.resolve(req.id, "approve", scope=bad))
    assert engine.get(req.id).status == "pending"


def test_reject_with_scope_never_builds_a_grant(_env, engine):
    """reject 即便带 scope ⇒ 无 grant、scope 落 once、无 refusal 审计（没打算授予）."""
    req = _open_pending(engine)
    ok = asyncio.run(engine.resolve(req.id, "reject", decided_by=HUMAN, scope="always"))
    assert ok is False
    fresh = engine.get(req.id)
    assert fresh.status == "rejected" and fresh.scope == "once"
    assert _grants_rows(_env["flow_db"]) == []
    assert _audit_rows(_env["audit_db"]) == []


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #2 · 跨 profile
# ════════════════════════════════════════════════════════════════════════


def test_always_grant_does_not_cross_profile(_env, engine):
    """#2：A 的 always grant 对 B 的同 pattern_key 不命中（必须仍发卡）."""
    req_a = _open_pending(engine, {"scope": _scope_ctx(profile=PROFILE)})
    assert asyncio.run(
        engine.resolve(req_a.id, "approve", decided_by=HUMAN, decided_by_name=HUMAN_NAME, scope="always")
    )
    assert grants.lookup(PROFILE, KEY) is not None
    assert grants.lookup(OTHER_PROFILE, KEY) is None

    # B 的同模式请求仍然发卡（不是被 A 的 grant 覆盖）
    req_b = _open_pending(engine, {"scope": _scope_ctx(profile=OTHER_PROFILE)})
    assert engine.get(req_b.id).status == "pending"
    # B 自己授予 ⇒ 两行（各自 profile 一行）
    assert asyncio.run(
        engine.resolve(req_b.id, "approve", decided_by=HUMAN, scope="always")
    )
    rows = _grants_rows(_env["flow_db"])
    assert {(r["profile_id"], r["pattern_key"]) for r in rows} == {
        (PROFILE, KEY),
        (OTHER_PROFILE, KEY),
    }


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #3 / #4 / #5 · 写不进门 / 扫描不完整 / 无证据
# ════════════════════════════════════════════════════════════════════════


def test_write_commands_are_ineligible_even_with_same_key_grant_row(_env, engine, wired):
    """#3：写形态 ``eligible=false``；库里塞了同键 grant 也因 lookup 侧门不生效."""
    data = _env["data"]
    write_cmds = (
        f"cp -p {data}/flow.db {data}/backups/x",
        f"sqlite3 {data}/runtime.db 'UPDATE sessions SET title = \"x\"'",
        f"echo hi > {data}/x",
        f"chmod 600 {data}/x",
    )
    for cmd in write_cmds:
        r = sg.check_command(cmd)
        assert derive_scope_hint("terminal", cmd, r) is None, cmd

    # 塞一条「看起来能盖住」的 always grant：写命令仍然不经过 grant 路径
    grants.add_always(
        PROFILE, KEY, pattern_label="seeded", granted_by=HUMAN, granted_by_name=HUMAN_NAME,
    )
    _, adapter = wired
    cmd = write_cmds[0]  # cp：走到审批但不可记忆
    guard = sg.check_command(cmd)
    assert guard.blocked and guard.decision == "approval"
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1, "写形态不可能被 grant 覆盖"
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 0
    conn = sqlite3.connect(_env["flow_db"])
    try:
        decided = [r[0] for r in conn.execute("SELECT decided_by FROM approval_requests")]
    finally:
        conn.close()
    assert all(not str(d).startswith("grant:") for d in decided)


def test_scan_incomplete_and_evidence_none_are_ineligible(_env):
    """#4 / #5：扫描不完整（脚本读不到）与无证据 unknown ⇒ 不可记忆（``eligible=false``）."""
    data = _env["data"]
    scan_incomplete = f"bash {_env['tmp']}/missing.sh {data}/x"
    no_evidence = f"cd {data} && python3 -c \"print(open('x').read())\""
    for cmd in (scan_incomplete, no_evidence):
        r = sg.check_command(cmd)
        assert r.blocked and r.decision == "approval", cmd
        assert derive_scope_hint("terminal", cmd, r) is None, cmd


def test_forged_always_on_scan_incomplete_card_is_once(_env, engine):
    """#4 的落库面：这类卡即便回调说 always ⇒ ``once`` + ``grant_refused:ineligible``."""
    req = _open_pending(engine, {"scope": {"eligible": False}})
    assert asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="always"))
    assert engine.get(req.id).scope == "once"
    assert _grants_rows(_env["flow_db"]) == []
    assert any(
        r["matched"] == "grant_refused:ineligible" for r in _audit_rows(_env["audit_db"])
    )


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #6 · 过期 / 撤销即失效
# ════════════════════════════════════════════════════════════════════════


def test_expired_grant_is_a_miss_and_card_is_sent_again(_env, engine, wired):
    """#6：``expires_at`` 改到过去 ⇒ lookup miss ⇒ 自防护重新发卡."""
    g = grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    assert grants.lookup(PROFILE, KEY, SESSION).grant_id == g.grant_id

    conn = sqlite3.connect(_env["flow_db"])
    try:
        conn.execute(
            "UPDATE approval_grants SET expires_at = '2000-01-01 00:00:00' WHERE grant_id = ?",
            (g.grant_id,),
        )
        conn.commit()
    finally:
        conn.close()
    assert grants.lookup(PROFILE, KEY, SESSION) is None

    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1, "过期 grant 不能覆盖请求 —— 必须重新发卡"
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 0


def test_revoked_grant_is_a_miss_and_card_is_sent_again(_env, engine, wired):
    """#6：撤销后立刻失效（撤销提交之后开始的请求按新状态走）."""
    g = grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    assert grants.revoke(g.grant_id, by="cli:ubuntu", reason="手工撤销") is True
    assert grants.lookup(PROFILE, KEY, SESSION) is None

    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #7 · 冒名复用（covered 行的证据 + use_count 只 +1）
# ════════════════════════════════════════════════════════════════════════


def test_record_grant_covered_writes_row_and_bumps_use_count_once(_env, engine, wired):
    """#7：covered 行 ``decided_by='grant:<id>'``、``scope`` 与 grant 一致、``use_count`` +1."""
    g = grants.add_always(
        PROFILE, KEY, pattern_label="python3 c · data · SELECT",
        granted_by=HUMAN, granted_by_name=HUMAN_NAME, granted_by_uid="u-1",
        source_approval_id="apv-src00001",
    )
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert guard.blocked and guard.decision == "approval"

    ok = asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard))
    assert ok is True
    assert adapter.cards == [], "命中 grant ⇒ 不等待、不发卡"

    conn = sqlite3.connect(_env["flow_db"])
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM approval_requests")]
    finally:
        conn.close()
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "approved"
    assert row["decision"] == "approve"
    assert row["scope"] == "always"
    assert row["decided_by"] == f"grant:{g.grant_id}"
    assert row["decided_by_name"] == HUMAN_NAME
    ctx = engine.get(row["id"]).context_dict()
    assert ctx["grant"] == {
        "grant_id": g.grant_id,
        "pattern_key": KEY,
        "granted_at": g.granted_at,
        "source_approval_id": "apv-src00001",
    }
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 1
    assert grants.lookup(PROFILE, KEY, SESSION).use_count == 1

    audits = [
        a for a in _audit_rows(_env["audit_db"]) if a["matched"] == f"grant:{g.grant_id}"
    ]
    assert len(audits) == 1
    assert audits[0]["decision"] == "allow"
    assert audits[0]["tool_name"] == "terminal"
    assert audits[0]["reason"] == f"grant reused: {KEY}"


def test_record_grant_covered_second_reuse_bumps_to_two(_env, engine):
    """第二次复用：另一条 approval 行 + ``use_count`` 2（每次复用各一行账）."""
    g = grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    first = engine.record_grant_covered("code.modify", "terminal: a", grant=g, requester=f"agent:{PROFILE}", context={})
    second = engine.record_grant_covered("code.modify", "terminal: b", grant=g, requester=f"agent:{PROFILE}", context={})
    assert first.id != second.id
    assert grants.lookup(PROFILE, KEY, SESSION).use_count == 2
    assert engine.get(first.id).decided_by == f"grant:{g.grant_id}"
    assert engine.get(second.id).scope == "always"


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #8 · 重放
# ════════════════════════════════════════════════════════════════════════


def test_resolve_replay_returns_false_and_never_duplicates_grant(_env, engine):
    """#8：同一 approval_id 第二次 resolve False；grant 不重复建、已落状态不被覆盖."""
    req = _open_pending(engine)
    assert asyncio.run(
        engine.resolve(req.id, "approve", decided_by=HUMAN, decided_by_name="甲", scope="always")
    )
    rows_after_first = _grants_rows(_env["flow_db"])
    assert len(rows_after_first) == 1

    replay = asyncio.run(
        engine.resolve(req.id, "approve", decided_by="ou_other", decided_by_name="乙", scope="always")
    )
    assert replay is False
    fresh = engine.get(req.id)
    assert fresh.status == "approved"
    assert fresh.decided_by == HUMAN
    assert fresh.decided_by_name == "甲"
    assert fresh.scope == "always"
    rows_after_replay = _grants_rows(_env["flow_db"])
    assert rows_after_replay == rows_after_first
    assert rows_after_replay[0]["granted_by"] == HUMAN
    assert rows_after_replay[0]["use_count"] == 0


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #9 · 并发
# ════════════════════════════════════════════════════════════════════════


def test_concurrent_resolve_only_one_wins_and_state_is_consistent(_env, engine):
    """#9：两个线程同时 resolve（一个 always、一个 reject）⇒ 只有一个成功."""
    req = _open_pending(engine)
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def _always():
        barrier.wait()
        try:
            results["always"] = asyncio.run(
                engine.resolve(req.id, "approve", decided_by=HUMAN, scope="always")
            )
        except Exception as exc:  # noqa: BLE001
            results["always"] = exc

    def _reject():
        barrier.wait()
        try:
            results["reject"] = asyncio.run(
                engine.resolve(req.id, "reject", decided_by="ou_rejecter", scope="once")
            )
        except Exception as exc:  # noqa: BLE001
            results["reject"] = exc

    threads = [threading.Thread(target=_always), threading.Thread(target=_reject)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not isinstance(results["always"], Exception), results["always"]
    assert not isinstance(results["reject"], Exception), results["reject"]
    fresh = engine.get(req.id)
    grants_rows = _grants_rows(_env["flow_db"])
    if fresh.status == "approved":
        assert results["always"] is True
        assert fresh.scope == "always"
        assert len(grants_rows) == 1
        assert grants_rows[0]["source_approval_id"] == req.id
    else:
        assert fresh.status == "rejected"
        assert fresh.decided_by == "ou_rejecter"
        assert results["always"] is False
        assert grants_rows == []
        assert fresh.scope == "once"


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #10 · upsert 幂等
# ════════════════════════════════════════════════════════════════════════


def test_repeated_always_grants_upsert_to_one_row(_env, engine):
    """#10：同一 ``(profile, pattern_key)`` 两张卡都点 always ⇒ 仍 1 行、刷新快照."""
    req1 = _open_pending(engine)
    assert asyncio.run(
        engine.resolve(req1.id, "approve", decided_by=HUMAN, decided_by_name="甲", scope="always")
    )
    req2 = _open_pending(engine)
    assert asyncio.run(
        engine.resolve(req2.id, "approve", decided_by="ou_second", decided_by_name="乙", scope="always")
    )
    rows = _grants_rows(_env["flow_db"])
    assert len(rows) == 1
    row = rows[0]
    assert row["granted_by"] == "ou_second"
    assert row["granted_by_name"] == "乙"
    assert row["source_approval_id"] == req2.id
    assert row["expires_at"] > row["granted_at"], "expires_at 必须跟着刷新"
    grant_id = row["grant_id"]
    parsed = tuple(
        datetime.strptime(row[k], "%Y-%m-%d %H:%M:%S")
        for k in ("granted_at", "expires_at")
    )
    assert (parsed[1] - parsed[0]).days == 30
    # 两张卡的审批行各自记了决策人（grant_id 稳定 ⇒ 同一行被刷新两次）
    assert engine.get(req1.id).decided_by == HUMAN
    assert engine.get(req2.id).decided_by == "ou_second"
    for rid in (req1.id, req2.id):
        assert engine.get(rid).scope == "always"
    assert grants.lookup(PROFILE, KEY, SESSION).grant_id == grant_id


# ════════════════════════════════════════════════════════════════════════
#  §10.2 #11 · session 衰减
# ════════════════════════════════════════════════════════════════════════


def test_session_grant_lives_in_session_and_decays_on_new_session_or_restart(_env, engine):
    """#11：本会话命中；换 session_id（/new）不命中；清进程内表（重启）不命中；always 仍命中."""
    # 先授予 session
    req = _open_pending(engine, {"scope": _scope_ctx(session_id="ses-A")})
    assert asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="session"))
    assert engine.get(req.id).scope == "session"
    assert _grants_rows(_env["flow_db"]) == [], "session grant 不落库"
    ses = grants.session_lookup(PROFILE, "ses-A", KEY)
    assert ses is not None and ses.scope == "session"
    assert grants.lookup(PROFILE, KEY, "ses-A").grant_id == ses.grant_id
    # 换会话（/new）⇒ 不命中
    assert grants.lookup(PROFILE, KEY, "ses-B") is None
    # 模拟进程重启（清进程内表）⇒ 全部不命中
    grants.clear_session_grants()
    assert grants.lookup(PROFILE, KEY, "ses-A") is None

    # always 不死：跨会话 / 重启后仍命中
    always = grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    assert grants.lookup(PROFILE, KEY, "ses-B").grant_id == always.grant_id
    grants.clear_session_grants()
    assert grants.lookup(PROFILE, KEY, "ses-A").grant_id == always.grant_id


def test_session_grant_reuse_writes_scope_session_row(_env, engine, wired):
    """session 命中 ⇒ covered 行 ``scope='session'``、进程内 use_count +1（不写库）."""
    grants.session_add(
        PROFILE, SESSION, KEY, pattern_label="python3 c · data · SELECT",
        granted_by=HUMAN, granted_by_name=HUMAN_NAME, source_approval_id="apv-src",
    )
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True
    assert adapter.cards == []
    conn = sqlite3.connect(_env["flow_db"])
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM approval_requests")]
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["scope"] == "session"
    assert rows[0]["decided_by"].startswith("grant:ags-")
    assert grants.session_lookup(PROFILE, SESSION, KEY).use_count == 1
    assert _grants_rows(_env["flow_db"]) == []


def test_self_guard_misses_session_grant_after_session_reset(_env, engine, wired):
    """自防护侧：换 session id（/new）⇒ 旧 session grant 不命中，重新发卡."""
    grants.session_add(PROFILE, SESSION, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    sg.set_session_id("ses-new")
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1


# ════════════════════════════════════════════════════════════════════════
#  granted_by_uid 快照（#405 resolve_decider）
# ════════════════════════════════════════════════════════════════════════


def test_granted_by_uid_uses_explicit_snapshot_when_given(_env, engine):
    req = _open_pending(engine)
    assert asyncio.run(
        engine.resolve(
            req.id, "approve", decided_by=HUMAN, decided_by_name=HUMAN_NAME,
            decided_by_uid="u-canonical-1", scope="always",
        )
    )
    assert _grants_rows(_env["flow_db"])[0]["granted_by_uid"] == "u-canonical-1"


def test_granted_by_uid_empty_when_unresolvable_and_does_not_block(_env, engine):
    """解析不到 ⇒ 如实记空串、**不阻止授予**（不猜 · 设计 §9.3）."""
    req = _open_pending(engine)
    ok = asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="always"))
    assert ok is True
    rows = _grants_rows(_env["flow_db"])
    assert len(rows) == 1
    assert rows[0]["granted_by_uid"] == ""
    assert rows[0]["granted_by"] == HUMAN


def test_granted_by_uid_follows_identity_link_via_resolve_decider(_env, engine):
    """调用方没传 uid 时走 #405 的 ``resolve_decider``（跟随 active 链接到规范 uid）."""
    info = _make_ledger(os.environ["SHEPHERD_IDENTITY_DB"])
    req = _open_pending(engine)
    assert asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="always"))
    row = _grants_rows(_env["flow_db"])[0]
    assert row["granted_by_uid"] == info["canonical"].uid
    assert row["granted_by_uid"] != info["alias"].uid


# ════════════════════════════════════════════════════════════════════════
#  事务：写 grant 失败 ⇒ 整笔回滚（审批保持 pending · 设计 §6.5 / §10.1）
# ════════════════════════════════════════════════════════════════════════


def test_grant_write_failure_rolls_back_approval_state(_env, engine, monkeypatch):
    req = _open_pending(engine)

    def _boom(**_kwargs):
        raise sqlite3.OperationalError("simulated grant write failure")

    monkeypatch.setattr(grants, "add_always", _boom)
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN, scope="always"))
    fresh = engine.get(req.id)
    assert fresh.status == "pending"
    assert fresh.decided_by == ""
    assert fresh.scope == "once"
    assert _grants_rows(_env["flow_db"]) == []


# ════════════════════════════════════════════════════════════════════════
#  self_guard 接线（§3.4 ③④⑤ / context.scope）
# ════════════════════════════════════════════════════════════════════════


def test_request_code_modify_approval_injects_scope_context_without_grant(_env, engine, wired):
    """③：没命中 grant ⇒ 照常发卡；``context.scope`` 注入（eligible + 键 + session/profile）."""
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert guard.blocked and guard.decision == "approval"
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1
    card = engine.get(adapter.cards[0].id)
    scope = card.context_dict()["scope"]
    assert scope["eligible"] is True
    assert scope["pattern_key"] == KEY
    assert scope["pattern_label"] == "python3 c · ~/.shepherd/data · SELECT"
    assert scope["verb"] == "python3"
    assert (scope["form"], scope["target"], scope["evidence"]) == (
        "c", "~/.shepherd/data", "select",
    )
    assert scope["session_id"] == SESSION
    assert scope["profile"] == PROFILE
    assert grants.lookup(PROFILE, KEY, SESSION) is None


def test_request_code_modify_approval_injects_ineligible_for_write_shape(_env, engine, wired):
    """③：不可记忆的审批（写形态）⇒ ``context.scope = {"eligible": False}``."""
    _, adapter = wired
    cmd = f"cp -p {_env['data']}/flow.db {_env['data']}/backups/x"
    guard = sg.check_command(cmd)
    assert guard.blocked and guard.decision == "approval"
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1
    card = engine.get(adapter.cards[0].id)
    assert card.context_dict()["scope"] == {"eligible": False}


def test_ineligible_command_never_uses_existing_grant_row(_env, engine, wired):
    """lookup 侧门：库里存在该 profile 的 grant，但这次命令不可记忆 ⇒ 不查/不命中."""
    g = grants.add_always(
        PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME,
    )
    _, adapter = wired
    cmd = f"cd {_env['data']} && python3 -c \"print(open('x').read())\""
    guard = sg.check_command(cmd)
    assert guard.blocked and guard.decision == "approval"
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1, "不可记忆的命令不能被 grant 覆盖"
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 0
    assert grants.lookup(PROFILE, KEY).grant_id == g.grant_id


def test_other_profile_grant_does_not_cover_self_guard_request(_env, engine, wired):
    """#2 的自防护面：别的 profile 的 always grant 不覆盖本 profile 的同键请求."""
    grants.add_always(OTHER_PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1


def test_always_grant_hit_skips_card_and_writes_audit(_env, engine, wired):
    """⑤：命中 always grant ⇒ 不等待不发卡、写 approval 行 + self_guard_events(allow)."""
    g = grants.add_always(
        PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME, granted_by_uid="u-1",
    )
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True
    assert adapter.cards == []
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 1
    audits = _audit_rows(_env["audit_db"])
    assert any(
        a["decision"] == "allow" and a["matched"] == f"grant:{g.grant_id}"
        and a["reason"].startswith("grant reused:")
        for a in audits
    )


def test_suppressed_scope_ignores_valid_grant(_env, engine, wired):
    """#14：``suppress_approval_requests()``（子智能体作用域）下有效 grant 仍被拒."""
    grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    token = sg.suppress_approval_requests()
    try:
        approved = asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard))
    finally:
        sg.restore_approval_requests(token)
    assert approved is False
    assert adapter.cards == []
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 0


def test_grant_lookup_failure_falls_back_to_card(_env, engine, wired, monkeypatch):
    """§10.1：读 authorization 失败 ⇒ 当「没有 grant」照常发卡（绝不放行）."""
    grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)

    def _broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("no such table: approval_grants")

    monkeypatch.setattr(grants, "lookup", _broken)
    _, adapter = wired
    cmd = _eligible_command(_env["data"])
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 1


def test_read_verdict_never_touches_grant_use_count(_env, engine):
    """#13：被证明只读（allow）的命令根本不经 grant 路径（不写行、use_count 不动）."""
    g = grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    cmd = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('file:{_env['data']}/flow.db?mode=ro',uri=True); "
        "print(c.execute('SELECT 1').fetchall())\""
    )
    r = sg.check_command(cmd)
    assert not r.blocked and r.decision == "allow"
    assert derive_scope_hint("terminal", cmd, r) is None
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 0
    assert grants.lookup(PROFILE, KEY).grant_id == g.grant_id


# ════════════════════════════════════════════════════════════════════════
#  接线：core/loop.py（两处）+ cron/executor.py + flow/db.py
# ════════════════════════════════════════════════════════════════════════


def test_loop_wires_session_id_at_both_run_entrypoints():
    """§3.2：``core/loop.py`` 两处 ``registry.set_session_id`` 旁都写 ``self_guard.set_session_id``."""
    source = LOOP_PY.read_text(encoding="utf-8")
    assert "from ..security.self_guard import set_session_id as _set_guard_session_id" in source
    assert source.count("_set_guard_session_id(session_id or \"\")") == 2
    assert source.count("registry.set_session_id(session_id)") == 2


def test_cron_noninteractive_scope_clears_and_restores_session_id():
    """§3.2 / §9.5：cron 非交互作用域显式清空 session id，退出成对还原."""
    sg.set_session_id("ses-outer")
    with cron_executor.noninteractive_execution_scope("cron-owner"):
        assert sg.session_id() == ""
        assert sg.approval_requests_suppressed() is True
    assert sg.session_id() == "ses-outer"


def test_flow_db_requires_grants_table_and_scope_column(_env):
    """四处同改之 flow/db 面：缺表判据 + 必需列 + 老库自愈."""
    assert "approval_grants" in flow_db.RUNTIME_REQUIRED_TABLES
    assert ("approval_requests", "scope") in flow_db.RUNTIME_REQUIRED_COLUMNS

    db_path = os.path.join(str(_env["tmp"]), "flow-selfheal.db")
    flow_db.ensure_schema(db_path)
    report = flow_db.missing_runtime_schema(db_path)
    assert report["missing_tables"] == []
    assert report["missing_columns"] == []

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE approval_grants")
        conn.execute("ALTER TABLE approval_requests DROP COLUMN scope")
        conn.commit()
    finally:
        conn.close()
    broken = flow_db.missing_runtime_schema(db_path)
    assert "approval_grants" in broken["missing_tables"]
    assert "approval_requests.scope" in broken["missing_columns"]

    flow_db.ensure_schema(db_path)
    healed = flow_db.missing_runtime_schema(db_path)
    assert healed["missing_tables"] == []
    assert healed["missing_columns"] == []
