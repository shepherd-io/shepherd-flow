"""审批人身份 · ``decided_by_name`` 快照 + 解析链 + 落库（#25b / 043）.

被测的三层 · What is under test
------------------------------
1. **持久化**：``approval_requests.decided_by_name`` 是**名字快照**，
   与机器键 ``decided_by`` 并列；``resolve(decided_by_name=…)`` 一次写入，
   ``decided_by`` **原值不改写**（审计按它精确回查）。
2. **解析链**（``gateway/people_lookup.py::display_name``）：
   进程缓存 → ``chat_members_cache`` 主键读 → ``resolve_person``（只认
   ``matched_by == "open_id"``）→ **掩码**（``ou_04b4…d07``）。
   🔴 末级是掩码，**绝不回退完整 36 位 open_id**。
3. **接线**（``run_feishu.py``）：后台线程 ``_resolve_approval_and_notify``
   用**深链**解析并落快照；卡片回调的同步路径用**浅链**（``deep=False``，
   不扫 ``messages``）。

为什么分深/浅 · Why two chains
    ``resolve_person`` 会扫 ``messages``（无界增长的表）。卡片回调在 ws 事件循环
    里必须立刻返回，所以同步路径只允许「进程缓存 + 成员缓存主键读」（O(1)）。

隔离 · Isolation
    两个库都用 tmp：``SHEPHERD_RUNTIME_DB_PATH``（人员库）/ 显式 ``db_path``
    （审批库）。**不读**真实 ``~/.shepherd/data``。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import time
from pathlib import Path

import pytest

from shepherd import identity_store
from shepherd.approval.adapters import FeishuApprovalAdapter
from shepherd.approval.engine import ApprovalEngine
from shepherd.gateway import people_lookup

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 长机器键（open_id 形态、> 12 字符 ⇒ 必然被掩码）。文案里说「36 位 open_id」
#: 指的是真实飞书的形状；这里刻意用**带下划线**的假值，避免看起来像真身份。
OPEN_ID = "ou_TEST_OPEN_ID_0000000000"
CHAT_ID = "oc_identity_chat"


# ══════════════════════════════════════════════════════════════════
#  run_feishu 函数提取（该模块 import 期会起网关依赖，只能按 AST 取本体）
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
        # 解析链真源（不是 stub）：缓存 → 成员缓存 → people_lookup → 掩码
        "resolve_display_name": people_lookup.display_name,
        "decided_by_display": people_lookup.decided_by_display,
        # 进程内名字缓存（_remember_sender_name / _display_name / 后台解析共用一份）
        "_sender_name_cache": {},
    }
    exec(compile(mod, f"<rf:{names}>", "exec"), ns)
    return ns


_NS = _extract_functions(
    ["_remember_sender_name", "_display_name", "_resolve_approval_and_notify"]
)
_display_name = _NS["_display_name"]
_remember_sender_name = _NS["_remember_sender_name"]
_resolve_approval_and_notify = _NS["_resolve_approval_and_notify"]
_NAME_CACHE = _NS["_sender_name_cache"]


# ══════════════════════════════════════════════════════════════════
#  夹具：两个库
# ══════════════════════════════════════════════════════════════════


def _make_runtime_db(path: str, *, member_name: str = "", message_name: str = "") -> None:
    """造一张最小形态的 runtime.db（成员缓存 + 历史消息）。"""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE chat_members_cache (
                chat_id TEXT NOT NULL, open_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                PRIMARY KEY (chat_id, open_id)
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, chat_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE messages (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL DEFAULT '',
                sender_id TEXT, sender_uid TEXT, sender_name TEXT
            );
            """
        )
        if member_name:
            conn.execute(
                "INSERT INTO chat_members_cache (chat_id, open_id, name) VALUES (?, ?, ?)",
                (CHAT_ID, OPEN_ID, member_name),
            )
        if message_name:
            conn.execute("INSERT INTO sessions (id, chat_id) VALUES ('s-1', ?)", (CHAT_ID,))
            conn.execute(
                "INSERT INTO messages (id, session_id, sender_id, sender_uid, sender_name) "
                "VALUES ('m-1', 's-1', ?, '', ?)",
                (OPEN_ID, message_name),
            )
        conn.commit()
    finally:
        conn.close()


def _make_identity_db(path: str, *, display_name: str = "账本姓名") -> str:
    """造一个最小身份账本：account_bindings(feishu/open_id) → identities.display_name."""
    store = identity_store.IdentityStore(path)
    try:
        ident = store.create_identity(
            "human", handle="ledger-user", display_name=display_name
        )
        store.bind("feishu", "open_id", OPEN_ID, ident.uid)
    finally:
        store.close()
    return path


@pytest.fixture()
def empty_runtime(tmp_path, monkeypatch):
    """人员库里**没有**这个人 ⇒ 链路只能走到掩码."""
    path = str(tmp_path / "runtime-empty.db")
    _make_runtime_db(path)
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing-identity.db"))
    _NAME_CACHE.clear()
    yield path
    _NAME_CACHE.clear()


@pytest.fixture()
def member_runtime(tmp_path, monkeypatch):
    """``chat_members_cache`` 里有这个人（群成员缓存）；身份账本缺席."""
    path = str(tmp_path / "runtime-member.db")
    _make_runtime_db(path, member_name="李四")
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing-identity.db"))
    _NAME_CACHE.clear()
    yield path
    _NAME_CACHE.clear()


@pytest.fixture()
def messages_only_runtime(tmp_path, monkeypatch):
    """只有**历史消息**里有名字（成员缓存没有）⇒ 只有深链能拿到."""
    path = str(tmp_path / "runtime-messages.db")
    _make_runtime_db(path, message_name="王五")
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing-identity.db"))
    _NAME_CACHE.clear()
    yield path
    _NAME_CACHE.clear()


@pytest.fixture()
def ledger_runtime(tmp_path, monkeypatch):
    """身份账本里有这个人（Feishu 成员缓存 / 历史消息都没有）."""
    path = str(tmp_path / "runtime-empty-ledger.db")
    _make_runtime_db(path)
    ledger = _make_identity_db(str(tmp_path / "identity.db"))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ledger)
    _NAME_CACHE.clear()
    yield ledger
    _NAME_CACHE.clear()


@pytest.fixture()
def engine(tmp_path, empty_runtime) -> ApprovalEngine:
    """审批库（tmp）：先落一条 pending，再交给后台解析。"""
    return ApprovalEngine(str(tmp_path / "flow.db"))


def _pending(engine: ApprovalEngine, chat_id: str = CHAT_ID) -> str:
    req = asyncio.run(
        engine.open_request(
            "code.modify", "tool: 改配置", risk_level="P1", chat_id=chat_id, timeout=0
        )
    )
    return req.id


def _callback(approval_id: str):
    """真适配器的 parse_callback（卡片回调 → 决策），不手搓结构。"""
    return FeishuApprovalAdapter().parse_callback(
        {
            "event": {
                "action": {"value": {"shepherd_action": "approve", "approval_id": approval_id}},
                "operator": {"open_id": OPEN_ID},
            }
        }
    )


def _resolve_in_background(engine: ApprovalEngine, approval_id: str) -> None:
    """跑后台线程那一步（``_resolve_approval_and_notify`` 本体）。"""
    _resolve_approval_and_notify.__globals__["approval_engine"] = engine
    asyncio.run(_resolve_approval_and_notify(_callback(approval_id)))


# ══════════════════════════════════════════════════════════════════
#  D1 · 缓存命中 ⇒ 名字，且落库 decided_by_name
# ══════════════════════════════════════════════════════════════════


def test_cache_hit_resolves_name_and_persists_the_snapshot(engine):
    approval_id = _pending(engine)
    _remember_sender_name(OPEN_ID, "张三")

    _resolve_in_background(engine, approval_id)

    row = engine.get(approval_id)
    assert row.status == "approved"
    assert row.decided_by_name == "张三"      # 快照落库
    assert row.decided_by == OPEN_ID          # 机器键原样（审计精确回查）


# ══════════════════════════════════════════════════════════════════
#  D2 · 缓存未命中，但 chat_members_cache 有该 open_id ⇒ 名字
# ══════════════════════════════════════════════════════════════════


def test_member_cache_supplies_the_name_when_process_cache_misses(
    tmp_path, member_runtime
):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    assert _NAME_CACHE == {}                  # 前提：进程缓存是空的

    _resolve_in_background(engine, approval_id)

    row = engine.get(approval_id)
    assert row.decided_by_name == "李四"
    assert row.decided_by == OPEN_ID
    # 解析到的名字回填进程缓存 ⇒ 卡片回执（浅链）与快照是同一个名字
    assert _NAME_CACHE[OPEN_ID] == "李四"


# ══════════════════════════════════════════════════════════════════
#  D2-bis · 身份账本命中（Feishu 缓存/消息都 miss，浅链也能拿到名字）
# ══════════════════════════════════════════════════════════════════


def test_identity_ledger_supplies_name_when_feishu_sources_miss(
    tmp_path, ledger_runtime
):
    """账本命中 ⇒ 名字来自 ``identities.display_name``（浅链也命中，不落掩码）."""
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    assert _NAME_CACHE == {}

    # 卡片回调同步路径（deep=False）也认账本 ⇒ 回执同名字
    assert _display_name(OPEN_ID, CHAT_ID, deep=False) == "账本姓名"
    _NAME_CACHE.clear()

    _resolve_in_background(engine, approval_id)

    row = engine.get(approval_id)
    assert row.decided_by_name == "账本姓名"
    assert row.decided_by == OPEN_ID
    assert _NAME_CACHE[OPEN_ID] == "账本姓名"


def test_snapshot_writer_covers_shallow_miss_with_deep_name(
    tmp_path, messages_only_runtime
):
    """浅查询 miss（回执只能打掩码）⇒ 后台深链仍解析到名字并写进快照."""
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)

    shallow = _display_name(OPEN_ID, CHAT_ID, deep=False)
    assert shallow == people_lookup.mask_person_id(OPEN_ID)

    _resolve_in_background(engine, approval_id)

    row = engine.get(approval_id)
    assert row.decided_by_name == "王五", "浅查询 miss 不得把快照写成空/掩码"
    assert row.decided_by == OPEN_ID


# ══════════════════════════════════════════════════════════════════
#  D3 · 两处都没有 ⇒ 掩码（长度 < 20，且不是完整 open_id）
# ══════════════════════════════════════════════════════════════════


def test_unknown_person_falls_back_to_a_mask_not_the_raw_open_id(engine):
    approval_id = _pending(engine)

    _resolve_in_background(engine, approval_id)

    row = engine.get(approval_id)
    # 快照只存真名字：解析不到就留空，绝不把掩码固化成「名字」
    assert row.decided_by_name == ""
    # 展示层再按机器键兜底掩码
    shown = people_lookup.decided_by_display(
        row.decided_by, row.decided_by_name, chat_id=row.chat_id
    )
    assert shown, "渲染侧不许是空串（空串 = 卡片上没有名字可显示）"
    assert shown != OPEN_ID, "🔴 绝不回退完整 36 位 open_id"
    assert len(shown) < 20
    assert shown == OPEN_ID[:6] + "…" + OPEN_ID[-4:]
    assert "…" in shown
    # 审计列仍是完整机器键 —— 掩码只发生在展示层
    assert row.decided_by == OPEN_ID


def test_mask_shape_is_head6_ellipsis_tail4(empty_runtime):
    assert people_lookup.mask_person_id(OPEN_ID) == OPEN_ID[:6] + "…" + OPEN_ID[-4:]
    # 短键原样：``u_1`` 这种本来就一眼能读，打码只会让人猜不出是谁
    assert people_lookup.mask_person_id("u_1") == "u_1"
    assert people_lookup.mask_person_id("") == ""


# ══════════════════════════════════════════════════════════════════
#  D4 · 老行 decided_by_name='' ⇒ 渲染时实时解析，不显示空
# ══════════════════════════════════════════════════════════════════


def test_legacy_row_with_empty_snapshot_resolves_at_display_time(tmp_path, member_runtime):
    engine = ApprovalEngine(str(tmp_path / "flow.db"))
    approval_id = _pending(engine)
    # 老行形态：本列存在之前就决策过的记录（decided_by 有值、快照空串）
    conn = sqlite3.connect(str(tmp_path / "flow.db"))
    try:
        conn.execute(
            "UPDATE approval_requests SET status='approved', decision='approve', "
            "decided_by=?, decided_by_name='' WHERE id=?",
            (OPEN_ID, approval_id),
        )
        conn.commit()
    finally:
        conn.close()

    row = engine.get(approval_id)
    assert row.decided_by_name == ""          # 读侧如实返回空串，不伪造

    shown = people_lookup.decided_by_display(
        row.decided_by, row.decided_by_name, chat_id=row.chat_id, cache={}
    )
    assert shown == "李四"                    # 实时解析：不显示空
    # 快照优先：有名字时不再看机器键（改名后旧卡不回改）
    assert people_lookup.decided_by_display(row.decided_by, "张三", chat_id=row.chat_id) == "张三"


def test_legacy_row_without_any_name_renders_a_mask_not_empty(empty_runtime):
    shown = people_lookup.decided_by_display(OPEN_ID, "", chat_id=CHAT_ID)
    assert shown and shown != OPEN_ID and len(shown) < 20


def test_snapshot_writer_keeps_unknown_as_empty_not_mask(empty_runtime):
    """落快照时解析不到名字 ⇒ 空串，绝不把掩码固化成「名字」。

    空串让以后还能重试解析；存了掩码就永远不再尝试。
    """
    assert (
        people_lookup.decided_by_display(
            OPEN_ID, "", chat_id=CHAT_ID, mask_fallback=False
        )
        == ""
    )
    # 短键本来就人可读，不该被当成「解析不到」清空
    assert (
        people_lookup.decided_by_display("u_1", "", mask_fallback=False) == "u_1"
    )


# ══════════════════════════════════════════════════════════════════
#  D5 · decided_by 原值不被改写
# ══════════════════════════════════════════════════════════════════


def test_machine_key_column_is_never_rewritten(engine):
    approval_id = _pending(engine)
    _remember_sender_name(OPEN_ID, "张三")

    _resolve_in_background(engine, approval_id)

    conn = sqlite3.connect(str(engine._db_path))
    try:
        decided_by, decided_by_name = conn.execute(
            "SELECT decided_by, decided_by_name FROM approval_requests WHERE id=?",
            (approval_id,),
        ).fetchone()
    finally:
        conn.close()
    assert decided_by == OPEN_ID               # 库里直接读：仍是机器键
    assert decided_by_name == "张三"


def test_resolve_keeps_the_machine_key_even_when_name_is_missing(engine):
    """``resolve`` 不传 decided_by_name ⇒ 快照空串，机器键照写。"""
    approval_id = _pending(engine)
    ok = asyncio.run(engine.resolve(approval_id, "reject", decided_by=OPEN_ID))
    row = engine.get(approval_id)
    assert ok is False
    assert row.status == "rejected"
    assert row.decided_by == OPEN_ID
    assert row.decided_by_name == ""


# ══════════════════════════════════════════════════════════════════
#  深链 / 浅链：卡片回调的同步路径不扫 messages
# ══════════════════════════════════════════════════════════════════


def test_shallow_chain_skips_messages_scan(messages_only_runtime):
    """浅链（``deep=False``，卡片同步路径）不扫 messages ⇒ 只能给掩码。"""
    shallow = people_lookup.display_name(OPEN_ID, chat_id=CHAT_ID, deep=False)
    assert shallow == people_lookup.mask_person_id(OPEN_ID)
    # 深链（后台线程）能扫到历史消息里的名字
    assert people_lookup.display_name(OPEN_ID, chat_id=CHAT_ID, deep=True) == "王五"


def test_display_name_wrapper_is_the_same_chain(member_runtime):
    """``run_feishu._display_name`` 是解析链的薄封装（同一个真源）。"""
    assert _display_name(OPEN_ID, CHAT_ID) == "李四"
    # 浅链（卡片同步路径）也认成员缓存 —— 卡片和后台快照因此是同一个名字
    assert _display_name(OPEN_ID, CHAT_ID, deep=False) == "李四"
    assert _display_name("") == ""


def test_member_cache_is_chat_scoped(member_runtime):
    """成员缓存按群存：换个群、又没有历史消息 ⇒ 主键不命中 ⇒ 掩码。"""
    assert _display_name(OPEN_ID, CHAT_ID, deep=False) == "李四"
    _NAME_CACHE.clear()   # 进程缓存是跨群的「人名目录」，这里要验的是库的主键读
    assert _display_name(OPEN_ID, "oc_other") == people_lookup.mask_person_id(OPEN_ID)
