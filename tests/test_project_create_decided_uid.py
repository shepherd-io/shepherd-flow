"""审批驱动的写入写**规范人类 uid**（#405 · M2）：project_create / cron renew / archive.

被测的三处写路径 + 一个解析器 · What is under test
--------------------------------------------------
1. **``decider_identity.resolve_approval_actor(req)``**：``req.decided_by_uid`` 非空
   ⇒ 复核它（仍是 active human；跟随 active 链接）；否则按 ``decided_by`` 现解析；
   失败 ⇒ 稳定失败码（``approver_identity_*``），不猜。
2. **``tools/project_tool.py::_create_now``**：``created_by`` + ``owner`` 写 canonical
   uid；解析失败 / 歧义 / 无效 / 账本不可读 ⇒ ``create_failed`` 稳定码 + **零写入**
   （不建项目 / 不写成员 / 不挂路径）；老行（``decided_by_uid=''``）fallback 与今天
   兼容（无链接 ⇒ 聊天 uid；有链接 ⇒ canonical）。
3. **``tools/cron_tool.py::_renew``**：``cron_grants.approved_by`` 写 canonical uid
   （审计 ``changed_by='human:<uid>'``）；解析不到 ⇒ fail closed（grant 落 timeout，
   不落地续期，稳定错误码）。
4. **``tools/issue_archive.py``**：回执 ``approved_by`` 写 canonical uid；解析不到
   ⇒ 留空（不回显原始渠道键）。**仅回执**，不写归属列。

真源：``docs/design/approval-identity.md`` §6.1 / §6.2 / §5.3。

隔离 · Isolation
    审批库 / flow 库 / runtime 库 / 身份账本全部在 ``tmp_path``。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from shepherd import identity_store
from shepherd.approval import decider_identity as di
from shepherd.approval.decider_identity import resolve_approval_actor
from shepherd.approval.engine import ApprovalEngine
from shepherd.cron import scheduler as S
from shepherd.flow import db as flow_db
from shepherd.tools import cron_tool as C
from shepherd.tools import project_tool as pt
from shepherd.tools import story_archive as sa

CANON = "2000000000000001"
ALIAS = "1000000000000001"
OTHER = "3000000000000001"

OPEN_ID_ALIAS = "ou_TEST_M2_ALIAS_00000000"
OPEN_ID_CANON = "ou_TEST_M2_CANON_00000000"
OPEN_ID_OTHER = "ou_TEST_M2_OTHER_00000000"
OPEN_ID_UNBOUND = "ou_TEST_M2_UNBOUND_000000"


# ══════════════════════════════════════════════════════════════════
#  夹具：身份账本 / flow 库
# ══════════════════════════════════════════════════════════════════


def _add_link(
    path: str, link_id: str, alias_uid: str, canonical_uid: str, *, status: str = "active"
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'u-admin', 'p-admin', 'test', '2026-12-01', '2026-12-01')",
            (link_id, alias_uid, canonical_uid, status),
        )
        conn.commit()
    finally:
        conn.close()


def _make_ledger(
    path: str, *, link: bool = True, canonical_status: str = "active"
) -> None:
    """账本：canonical（IdP 人类）+ alias（聊天侧人类）+ 第三人 + 绑定（+ active 链接）."""
    store = identity_store.IdentityStore(path)
    try:
        store.create_identity(
            "human", uid=CANON, handle="m2-canon", display_name="规范姓名",
            status=canonical_status,
        )
        store.create_identity("human", uid=ALIAS, handle="m2-alias", display_name="")
        store.create_identity("human", uid=OTHER, handle="m2-other", display_name="另一人")
        store.bind("feishu", "open_id", OPEN_ID_ALIAS, ALIAS)
        store.bind("feishu", "open_id", OPEN_ID_CANON, CANON)
        store.bind("feishu", "open_id", OPEN_ID_OTHER, OTHER)
    finally:
        store.close()
    if link:
        _add_link(path, "lnk-0001", ALIAS, CANON)


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    path = str(tmp_path / "identity.db")
    _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    return path


@pytest.fixture()
def flow(tmp_path, monkeypatch):
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    monkeypatch.setattr(pt, "_caller", lambda: "")
    return SimpleNamespace(db_path=db_path)


def _approved_req(tmp_path, *, decided_by: str, decided_by_uid: str = ""):
    """一条真的已批准审批行（engine 落库后读回 · 不靠直接构造的形状猜）."""
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    req = asyncio.run(
        engine.open_request(
            "project.create", "project: demo", risk_level="P0", chat_id="oc_1", timeout=0
        )
    )
    asyncio.run(
        engine.resolve(
            req.id, "approve", decided_by=decided_by, decided_by_uid=decided_by_uid
        )
    )
    stored = engine.get(req.id)
    assert stored.approved() is True
    return stored


def _create(
    req,
    *,
    name: str = "demo",
    paths: list[str] | None = None,
    project_key: str = "DEMO",
    workspace_mode: str = "integrated",
) -> dict:
    return json.loads(
        pt._create_now(
            req, name, "desc", list(paths or []), project_key, workspace_mode
        )
    )


def _db_counts(db_path: str) -> dict[str, int]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("projects", "project_members", "project_paths")
        }
    finally:
        conn.close()


def _owner_row(db_path: str, project_id: str) -> tuple[str, str]:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT uid, role FROM project_members"
            " WHERE project_id = ? AND revoked_at_ms IS NULL AND role = 'owner'",
            (project_id,),
        ).fetchone()
    finally:
        conn.close()
    return (str(row[0]), str(row[1])) if row else ("", "")


# ══════════════════════════════════════════════════════════════════
#  1 · resolve_approval_actor（优先 decided_by_uid 复核；否则现解析）
# ══════════════════════════════════════════════════════════════════


def test_resolve_approval_actor_prefers_decided_by_uid(ledger):
    """``decided_by_uid`` 非空 ⇒ 用它（不回头看 ``decided_by`` 的绑定）."""
    req = SimpleNamespace(decided_by=OPEN_ID_ALIAS, decided_by_uid=OTHER)
    actor = resolve_approval_actor(req)
    assert actor.ok is True
    assert actor.uid == OTHER
    assert actor.source == "decided_by_uid"


def test_resolve_approval_actor_rechecks_snapshot_and_follows_link(ledger):
    """快照指到 alias ⇒ 复核时仍跟随 active 链接到 canonical."""
    req = SimpleNamespace(decided_by=OPEN_ID_CANON, decided_by_uid=ALIAS)
    actor = resolve_approval_actor(req)
    assert actor.ok is True
    assert actor.uid == CANON
    assert actor.link_id == "lnk-0001"
    assert actor.source == "decided_by_uid"


def test_resolve_approval_actor_falls_back_to_raw_key_for_old_rows(ledger):
    req = SimpleNamespace(decided_by=OPEN_ID_ALIAS, decided_by_uid="")
    actor = resolve_approval_actor(req)
    assert actor.ok is True
    assert actor.uid == CANON            # 有 active 链接 ⇒ canonical
    assert actor.via == "binding+link"
    assert actor.source == "decided_by"

    plain = resolve_approval_actor(
        SimpleNamespace(decided_by=OPEN_ID_OTHER, decided_by_uid="")
    )
    assert plain.ok is True
    assert plain.uid == OTHER            # 无链接 ⇒ 保留聊天 uid（= 今天语义）
    assert plain.via == "binding"


def test_resolve_approval_actor_machine_key_has_stable_code(ledger):
    actor = resolve_approval_actor(SimpleNamespace(decided_by="system:cron", decided_by_uid=""))
    assert actor.ok is False
    assert actor.uid == ""
    assert actor.outcome == "machine_key"
    assert actor.code == "approver_identity_unresolved"


# ══════════════════════════════════════════════════════════════════
#  2 · project_create：created_by + owner = canonical uid
# ══════════════════════════════════════════════════════════════════


def test_project_create_uses_canonical_uid_from_decided_by_uid(tmp_path, ledger, flow):
    req = _approved_req(tmp_path, decided_by=OPEN_ID_ALIAS, decided_by_uid=CANON)
    result = _create(req, name="canon-demo", paths=[str(tmp_path / "ws-canon")])

    assert result["status"] == "created", result
    assert result["created_by"] == CANON
    assert result["approved_by"] == CANON
    conn = sqlite3.connect(flow.db_path)
    try:
        created_by = conn.execute(
            "SELECT created_by FROM projects WHERE name = ?", ("canon-demo",)
        ).fetchone()[0]
    finally:
        conn.close()
    assert created_by == CANON
    assert _owner_row(flow.db_path, result["id"]) == (CANON, "owner")


def test_project_create_follows_active_link_from_legacy_row(tmp_path, ledger, flow):
    """老行（``decided_by_uid=''``）：``decided_by`` 是 alias 绑定的 open_id ⇒ canonical."""
    req = _approved_req(tmp_path, decided_by=OPEN_ID_ALIAS, decided_by_uid="")
    result = _create(req, name="legacy-linked", paths=[str(tmp_path / "ws-linked")])

    assert result["status"] == "created", result
    assert result["created_by"] == CANON
    assert _owner_row(flow.db_path, result["id"]) == (CANON, "owner")


def test_project_create_without_link_keeps_chat_uid(tmp_path, ledger, flow):
    """无 active 链接 ⇒ 聊天 uid（与今天逐字一致）."""
    req = _approved_req(tmp_path, decided_by=OPEN_ID_OTHER, decided_by_uid="")
    result = _create(req, name="no-link", paths=[str(tmp_path / "ws-nolink")])

    assert result["status"] == "created", result
    assert result["created_by"] == OTHER
    assert _owner_row(flow.db_path, result["id"]) == (OTHER, "owner")


def test_project_create_decided_by_uid_wins_over_raw_binding(tmp_path, ledger, flow):
    """``decided_by_uid`` 优先于 ``decided_by`` 的绑定解析."""
    req = _approved_req(tmp_path, decided_by=OPEN_ID_ALIAS, decided_by_uid=OTHER)
    result = _create(req, name="snapshot-wins", paths=[str(tmp_path / "ws-snapshot")])

    assert result["status"] == "created", result
    assert result["created_by"] == OTHER
    assert result["created_by"] != CANON


def test_project_create_repeat_does_not_create_a_second_project(tmp_path, ledger, flow):
    req = _approved_req(tmp_path, decided_by=OPEN_ID_ALIAS, decided_by_uid=CANON)
    first = _create(req, name="repeat-demo", paths=[str(tmp_path / "ws-repeat")])
    second = _create(req, name="repeat-demo", paths=[str(tmp_path / "ws-repeat")])

    assert first["status"] == "created", first
    assert second["status"] == "create_failed", second
    conn = sqlite3.connect(flow.db_path)
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM projects WHERE name = ?", ("repeat-demo",)
        ).fetchone()[0]
    finally:
        conn.close()
    assert rows == 1


# ── fail closed：稳定码 + 零写入 ─────────────────────────────────────

FAIL_CLOSED_CASES = [
    ("unresolved", "approver_identity_unresolved"),
    ("invalid", "approver_identity_invalid"),
    ("unavailable", "approver_identity_unavailable"),
]


@pytest.mark.parametrize("scenario, expected_code", FAIL_CLOSED_CASES)
def test_project_create_fail_closed_writes_nothing(
    tmp_path, monkeypatch, flow, scenario, expected_code
):
    ledger_path = str(tmp_path / "identity.db")
    if scenario == "invalid":
        # 链接目标停用 ⇒ canonical_human_uid(alias) ⇒ invalid（fail closed，不回退 alias）
        _make_ledger(ledger_path, canonical_status="disabled")
        monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ledger_path)
        decided_by = OPEN_ID_ALIAS
    elif scenario == "unavailable":
        monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing-ledger.db"))
        decided_by = OPEN_ID_ALIAS
    else:
        _make_ledger(ledger_path)
        monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ledger_path)
        decided_by = OPEN_ID_UNBOUND
        assert decided_by not in {OPEN_ID_ALIAS, OPEN_ID_CANON, OPEN_ID_OTHER}
    req = _approved_req(tmp_path, decided_by=decided_by, decided_by_uid="")

    result = _create(
        req, name="must-not-exist", paths=[str(tmp_path / "ws-must-not-exist")]
    )

    assert result["status"] == "create_failed", result
    assert result["code"] == expected_code
    assert _db_counts(flow.db_path) == {
        "projects": 0,
        "project_members": 0,
        "project_paths": 0,
    }


def test_project_create_ambiguous_writes_nothing(tmp_path, ledger, flow, monkeypatch):
    """多候选 ⇒ ambiguous ⇒ 稳定码 + 零写入（不猜「更强的那个」）."""
    ambiguous = di.DeciderIdentity(
        raw="ou_TEST_M2_AMBIGUOUS_0000",
        channel="feishu",
        uid="",
        chat_uid="",
        via="",
        outcome="ambiguous",
        candidates=(CANON, OTHER),
        detail="multiple_binding_uids",
    )
    monkeypatch.setattr(di, "resolve_decider", lambda *a, **k: ambiguous)
    req = _approved_req(
        tmp_path, decided_by="ou_TEST_M2_AMBIGUOUS_0000", decided_by_uid=""
    )

    result = _create(
        req, name="must-not-exist-ambig", paths=[str(tmp_path / "ws-ambig")]
    )

    assert result["status"] == "create_failed", result
    assert result["code"] == "approver_identity_ambiguous"
    assert _db_counts(flow.db_path) == {
        "projects": 0,
        "project_members": 0,
        "project_paths": 0,
    }


def test_project_create_invalid_decided_by_uid_writes_nothing(tmp_path, ledger, flow):
    req = _approved_req(
        tmp_path, decided_by=OPEN_ID_ALIAS, decided_by_uid="not-a-valid-uid"
    )
    result = _create(
        req, name="must-not-exist-baduid", paths=[str(tmp_path / "ws-baduid")]
    )

    assert result["status"] == "create_failed", result
    assert result["code"] == "approver_identity_invalid"
    assert _db_counts(flow.db_path) == {
        "projects": 0,
        "project_members": 0,
        "project_paths": 0,
    }


# ══════════════════════════════════════════════════════════════════
#  3 · cron renew：approved_by / changed_by 写 canonical uid
# ══════════════════════════════════════════════════════════════════

CALLER = "test-owner"
RENEW_CONTRACT = "* * * * *"


class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


@pytest.fixture()
def cron_env(tmp_path, monkeypatch, ledger):
    import yaml

    runtime = tmp_path / "runtime.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    pdir = tmp_path / "profiles" / CALLER
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump({"deployment": {"home_channel": {"feishu_chat_id": "oc_owner"}}}),
        encoding="utf-8",
    )
    (pdir / "profile.env").write_text("FAKE_API_KEY=k\n", encoding="utf-8")
    S.ensure_schema()
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    adapter = FakeAdapter()
    monkeypatch.setattr(C, "_engine", engine)
    monkeypatch.setattr(C, "_adapter", adapter)
    monkeypatch.setattr(C, "_chat_id", "oc_owner")
    monkeypatch.setattr(C, "_agent_profile", CALLER)
    return SimpleNamespace(engine=engine, adapter=adapter, runtime=str(runtime))


async def _cron_call(**kwargs) -> dict:
    return json.loads(await C.handler(**kwargs))


async def _wait_card(adapter) -> str:
    for _ in range(200):
        if adapter.sent:
            return adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


async def _create_job(max_runs: int = 5) -> str:
    out = await _cron_call(
        action="create", name="mine", schedule=RENEW_CONTRACT, job_type="script",
        command="echo hi", max_runs=max_runs,
    )
    assert out["status"] == "created", out
    return out["job"]["job_id"]


async def _renew_and_decide(cron_env, job_id: str, *, decided_by: str) -> dict:
    task = asyncio.create_task(
        C.handler(
            action="renew", job_id=job_id, kind="extend", add_runs=2, reason="续期"
        )
    )
    try:
        approval_id = await _wait_card(cron_env.adapter)
        cron_env.adapter.sent.clear()
        await cron_env.engine.resolve(approval_id, "approve", decided_by=decided_by)
        out = json.loads(await asyncio.wait_for(task, 10))
        out["approval_id"] = approval_id
        return out
    finally:
        if not task.done():
            task.cancel()


def _grant_row(runtime_path: str, job_id: str) -> dict:
    conn = sqlite3.connect(runtime_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM cron_grants WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else {}


def _audit_changed_by(runtime_path: str, job_id: str, field: str) -> list[str]:
    conn = sqlite3.connect(runtime_path)
    try:
        rows = conn.execute(
            "SELECT changed_by FROM cron_job_audit WHERE job_id = ? AND field = ?"
            " ORDER BY id",
            (job_id, field),
        ).fetchall()
    finally:
        conn.close()
    return [str(row[0]) for row in rows]


async def test_cron_renew_writes_canonical_approved_by_and_audit(cron_env):
    """续期批准人（open_id → 绑定 alias → active 链接）⇒ canonical uid 落 approved_by."""
    job_id = await _create_job(max_runs=5)
    out = await _renew_and_decide(cron_env, job_id, decided_by=OPEN_ID_ALIAS)

    assert out["status"] == "renewed", out
    grant = _grant_row(cron_env.runtime, job_id)
    assert grant["status"] == "active"
    assert grant["approved_by"] == CANON
    # 审计 changed_by 写 human:<canonical>（不是原始 open_id）
    assert _audit_changed_by(cron_env.runtime, job_id, "max_runs")[-1] == f"human:{CANON}"


async def test_cron_renew_without_link_keeps_chat_uid(cron_env):
    """无链接 ⇒ approved_by = 聊天 uid（= 今天语义，只是键规范化成 uid）."""
    job_id = await _create_job(max_runs=5)
    out = await _renew_and_decide(cron_env, job_id, decided_by=OPEN_ID_OTHER)

    assert out["status"] == "renewed", out
    grant = _grant_row(cron_env.runtime, job_id)
    assert grant["approved_by"] == OTHER
    assert _audit_changed_by(cron_env.runtime, job_id, "max_runs")[-1] == f"human:{OTHER}"


async def test_cron_renew_fails_closed_when_approver_identity_unresolved(cron_env):
    """解析不到审批人 ⇒ 不落地续期（grant 落 timeout，max_runs 不变）."""
    job_id = await _create_job(max_runs=5)
    out = await _renew_and_decide(cron_env, job_id, decided_by=OPEN_ID_UNBOUND)

    assert out["status"] == "rejected", out
    assert out["error"] == "approver_identity_unresolved"
    grant = _grant_row(cron_env.runtime, job_id)
    assert grant["status"] == "timeout"
    assert grant["approved_by"] != OPEN_ID_UNBOUND      # 绝不写原始渠道键
    job = S.get_job(job_id) or {}
    assert job["max_runs"] == 5                          # 额度没动
    assert _audit_changed_by(cron_env.runtime, job_id, "max_runs") == []


async def test_cron_renew_fails_closed_when_ledger_unavailable(cron_env, monkeypatch):
    job_id = await _create_job(max_runs=5)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(cron_env.runtime) + ".absent")
    out = await _renew_and_decide(cron_env, job_id, decided_by=OPEN_ID_ALIAS)

    assert out["status"] == "rejected", out
    assert out["error"] == "approver_identity_unavailable"
    assert _grant_row(cron_env.runtime, job_id)["status"] == "timeout"
    assert (S.get_job(job_id) or {}).get("max_runs") == 5


# ══════════════════════════════════════════════════════════════════
#  4 · issue_archive：回执 approved_by 写 canonical uid
# ══════════════════════════════════════════════════════════════════


@pytest.fixture()
def archive_env(tmp_path, monkeypatch, ledger):
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    monkeypatch.setattr(sa, "_get_fn", lambda: None)
    monkeypatch.setattr(sa, "_unbind_fn", lambda: None)
    monkeypatch.setattr(sa, "_bind_fn", lambda sid: None)
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    adapter = FakeAdapter()
    monkeypatch.setattr(sa, "_engine", engine)
    monkeypatch.setattr(sa, "_adapter", adapter)
    monkeypatch.setattr(sa, "_chat_id", "oc_1")
    monkeypatch.setattr(sa, "_agent_profile", "agent-a")
    sa.set_locale("zh")
    return SimpleNamespace(engine=engine, adapter=adapter, db_path=db_path)


def _mk_story(story_id: str) -> None:
    conn = sqlite3.connect(flow_db.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO issues (id, title, status, created_at)"
            " VALUES (?, ?, 'open', datetime('now', 'localtime', '-120 minutes'))",
            (story_id, f"Story {story_id}"),
        )
        conn.commit()
    finally:
        conn.close()


async def _archive_and_decide(archive_env, story_id: str, *, decided_by: str) -> tuple[dict, str]:
    task = asyncio.create_task(sa.handler(story_id=story_id, action="archive"))
    try:
        for _ in range(200):
            if archive_env.adapter.sent:
                break
            await asyncio.sleep(0.01)
        req = archive_env.adapter.sent[-1][1]
        archive_env.adapter.sent.clear()
        await archive_env.engine.resolve(req.id, "approve", decided_by=decided_by)
        out = json.loads(await asyncio.wait_for(task, 10))
        out["approval_id"] = req.id
        return out, req.id
    finally:
        if not task.done():
            task.cancel()


async def test_archive_receipt_approved_by_is_canonical_uid(archive_env):
    _mk_story("story-arch-canon")
    out, _ = await _archive_and_decide(
        archive_env, "story-arch-canon", decided_by=OPEN_ID_ALIAS
    )
    assert out["status"] == "archived", out
    assert out["approved_by"] == CANON
    assert flow_db.get_story("story-arch-canon").status == "archived"


async def test_archive_receipt_approved_by_blank_when_identity_unresolved(archive_env):
    """解析不到 ⇒ 回执 ``approved_by`` 留空（不回显原始渠道键）；归档照常."""
    _mk_story("story-arch-unresolved")
    out, _ = await _archive_and_decide(
        archive_env, "story-arch-unresolved", decided_by=OPEN_ID_UNBOUND
    )
    assert out["status"] == "archived", out
    assert out["approved_by"] == ""
    assert flow_db.get_story("story-arch-unresolved").status == "archived"
