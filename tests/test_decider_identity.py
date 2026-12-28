"""审批人规范身份解析器（#405 · M1）：``resolve_decider`` + 身份链接只读面.

被测的两层 · What is under test
------------------------------
1. **身份链接只读面**（``identity_store.active_link_of`` / ``canonical_human_uid``）：
   ``identity_links`` 表纯加表 + 部分唯一索引（一个 alias 至多一条 active），
   只读打开（绝不建库），缺表 / 失效 / 成链 / 非人类目标一律 **fail closed**。
2. **解析器**（``approval.decider_identity.resolve_decider``）：outcome 闭集
   ``resolved | unresolved | ambiguous | invalid | machine_key | unavailable``；
   精确三元组 ``(channel, claim, external_id)`` 查绑定，**不跨 channel 扫**；
   *没有 active 链接时保留聊天 uid*（= 今天的语义）；只读（不建号、不写库）。

真源：``docs/design/approval-identity.md`` §3.4 / §四.1 / §5.2。

隔离 · Isolation
    身份账本用 ``tmp_path``；``SHEPHERD_IDENTITY_DB`` 显式指向 tmp。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shepherd import identity, identity_store
from shepherd.approval.decider_identity import OUTCOMES, resolve_decider

OPEN_ID = "ou_TEST_DECIDER_ID_00000000"
OPEN_ID_2 = "ou_TEST_DECIDER_ID_22222222"


# ══════════════════════════════════════════════════════════════════
#  夹具：一个 tmp 身份账本（IDP canonical + 聊天 alias + 绑定）
# ══════════════════════════════════════════════════════════════════


def _make_ledger(path: str, *, link: bool = True) -> dict:
    """造账本：canonical（IdP 人类，有 display_name）+ alias（聊天 uid，无名字）+ 绑定."""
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
    if link:
        _add_link(path, "lnk-0001", alias.uid, canonical.uid)
    return {"canonical": canonical, "alias": alias, "path": path}


def _add_link(path: str, link_id: str, alias_uid: str, canonical_uid: str, *,
              status: str = "active") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'u-admin', 'p-admin', 'test', '2026-12-01',"
            " '2026-12-01')",
            (link_id, alias_uid, canonical_uid, status),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    path = str(tmp_path / "identity.db")
    info = _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    return info


# ══════════════════════════════════════════════════════════════════
#  1 · 身份链接只读面
# ══════════════════════════════════════════════════════════════════


def test_identity_links_table_is_created_by_ensure_schema(ledger):
    conn = sqlite3.connect(ledger["path"])
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
            )
        }
        cols = {row[1] for row in conn.execute("PRAGMA table_info(identity_links)")}
    finally:
        conn.close()
    assert "identity_links" in names
    assert "idx_identity_link_active_alias" in names
    assert "idx_identity_link_canonical" in names
    assert {"link_id", "alias_uid", "canonical_uid", "status", "created_by",
            "operator_profile", "reason", "created_at", "updated_at",
            "revoked_at", "revoked_by", "revoked_reason"} <= cols


def test_active_link_of_returns_the_link_and_never_creates_a_ledger(
    tmp_path, ledger, monkeypatch
):
    link = identity_store.active_link_of(ledger["alias"].uid)
    assert link is not None
    assert link.alias_uid == ledger["alias"].uid
    assert link.canonical_uid == ledger["canonical"].uid
    assert link.status == "active"
    # canonical 自己不是 alias ⇒ 无链接
    assert identity_store.active_link_of(ledger["canonical"].uid) is None

    # 缺账本 ⇒ 不建库、返回 None
    missing = str(tmp_path / "nope.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", missing)
    assert identity_store.active_link_of(ledger["alias"].uid) is None
    assert not Path(missing).exists()


def test_ledger_without_identity_links_table_reads_as_no_link(tmp_path, monkeypatch):
    """老库（无 ``identity_links`` 表）⇒ 视作无链接，绝不报错 / 绝不建表."""
    path = str(tmp_path / "old-identity.db")
    info = _make_ledger(path, link=False)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE identity_links")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)

    assert identity_store.active_link_of(info["alias"].uid) is None
    lookup = identity_store.canonical_human_uid(info["alias"].uid)
    assert lookup.outcome == "self"
    assert lookup.uid == info["alias"].uid
    assert lookup.via == "self"
    # 只读路径没有把表建回来
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_links'"
        ).fetchone()
    finally:
        conn.close()
    assert row is None


def test_canonical_human_uid_outcomes(ledger):
    # ① 无链接 ⇒ self（保留聊天 uid）
    self_lookup = identity_store.canonical_human_uid(ledger["canonical"].uid)
    assert (self_lookup.outcome, self_lookup.via) == ("self", "self")
    assert self_lookup.uid == ledger["canonical"].uid

    # ② active 链接 ⇒ linked → canonical
    linked = identity_store.canonical_human_uid(ledger["alias"].uid)
    assert (linked.outcome, linked.via) == ("linked", "link")
    assert linked.uid == ledger["canonical"].uid
    assert linked.link_id == "lnk-0001"

    # ③ 撤销链接 ⇒ 回到 self
    conn = sqlite3.connect(ledger["path"])
    try:
        conn.execute(
            "UPDATE identity_links SET status = 'revoked', revoked_at = '2026-12-02'"
            " WHERE link_id = 'lnk-0001'"
        )
        conn.commit()
    finally:
        conn.close()
    revoked = identity_store.canonical_human_uid(ledger["alias"].uid)
    assert (revoked.outcome, revoked.via) == ("self", "self")
    assert revoked.uid == ledger["alias"].uid


def test_canonical_human_uid_fails_closed_on_broken_links(tmp_path, monkeypatch):
    path = str(tmp_path / "broken.db")
    info = _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    alias_uid = info["alias"].uid
    canonical_uid = info["canonical"].uid

    # 链接成链（alias → canonical，而 canonical 又指向别处）⇒ invalid，**不回退 alias**
    store = identity_store.IdentityStore(path)
    try:
        third = store.create_identity("human", handle="third-person", display_name="第三人")
    finally:
        store.close()
    _add_link(path, "lnk-0002", canonical_uid, third.uid)
    chain = identity_store.canonical_human_uid(alias_uid)
    assert chain.outcome == "invalid"
    assert chain.detail == "link_chain"
    assert chain.uid == ""

    # 目标不存在 ⇒ invalid
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM identity_links WHERE link_id = 'lnk-0002'")
        conn.execute(
            "UPDATE identity_links SET canonical_uid = 'ZZZZZZZZZZZZZZZZ'"
            " WHERE link_id = 'lnk-0001'"
        )
        conn.commit()
    finally:
        conn.close()
    missing = identity_store.canonical_human_uid(alias_uid)
    assert missing.outcome == "invalid"
    assert missing.detail == "canonical_identity_missing"


def test_canonical_human_uid_invalid_for_inactive_or_non_human_canonical(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "state.db")
    info = _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    store = identity_store.IdentityStore(path)
    try:
        bot = store.create_identity("agent", handle="a-bot", display_name="机器人")
    finally:
        store.close()
    # 链接指向 agent（非人类）⇒ invalid
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE identity_links SET canonical_uid = ? WHERE link_id = 'lnk-0001'",
            (bot.uid,),
        )
        conn.commit()
    finally:
        conn.close()
    non_human = identity_store.canonical_human_uid(info["alias"].uid)
    assert non_human.outcome == "invalid"
    assert non_human.detail == "canonical_not_human"


def test_canonical_human_uid_unavailable_when_ledger_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "nope.db"))
    lookup = identity_store.canonical_human_uid(identity.mint_uid())
    assert lookup.outcome == "unavailable"
    assert lookup.uid == ""


def test_only_one_active_link_per_alias(tmp_path, monkeypatch):
    """部分唯一索引：同一 alias 第二条 active 链接被拒（撤销后可再链）."""
    path = str(tmp_path / "uniq.db")
    info = _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    with pytest.raises(sqlite3.IntegrityError):
        _add_link(path, "lnk-dup", info["alias"].uid, info["canonical"].uid)
    # 撤销后可再链新 canonical
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE identity_links SET status='revoked' WHERE link_id='lnk-0001'")
        conn.commit()
    finally:
        conn.close()
    _add_link(path, "lnk-0003", info["alias"].uid, info["canonical"].uid)
    link = identity_store.active_link_of(info["alias"].uid)
    assert link is not None and link.link_id == "lnk-0003"


# ══════════════════════════════════════════════════════════════════
#  2 · resolve_decider · outcome 全表
# ══════════════════════════════════════════════════════════════════


def test_resolve_decider_binding_then_link(ledger):
    alias_decider = resolve_decider(OPEN_ID, channel="feishu")
    assert alias_decider.outcome == "resolved"
    assert alias_decider.via == "binding+link"
    assert alias_decider.uid == ledger["canonical"].uid
    assert alias_decider.chat_uid == ledger["alias"].uid
    assert alias_decider.link_id == "lnk-0001"
    assert alias_decider.claims == (("feishu", "open_id", OPEN_ID),)

    # 绑定直接挂 canonical（无链接）⇒ via=binding，uid=聊天 uid
    canon_decider = resolve_decider(OPEN_ID_2, channel="feishu")
    assert (canon_decider.outcome, canon_decider.via) == ("resolved", "binding")
    assert canon_decider.uid == ledger["canonical"].uid


def test_resolve_decider_unresolved_for_unknown_channel_key(ledger):
    result = resolve_decider("ou_UNBOUND_0000000000000000", channel="feishu")
    assert result.outcome == "unresolved"
    assert result.detail == "no_binding"
    assert result.uid == ""
    assert result.chat_uid == ""


def test_resolve_decider_never_scans_across_channels(ledger):
    """精确三元组：open_id 只查 ``feishu/open_id``，不会跨 claim / channel 扫到."""
    result = resolve_decider(
        OPEN_ID, channel="feishu", claims=(("feishu", "union_id", OPEN_ID),)
    )
    assert result.outcome == "resolved"  # 默认 open_id 三元组命中
    assert result.claims == (
        ("feishu", "union_id", OPEN_ID),
        ("feishu", "open_id", OPEN_ID),
    )
    other = resolve_decider(OPEN_ID, channel="flute")
    assert other.outcome == "unresolved"


def test_resolve_decider_ambiguous_when_claims_disagree(tmp_path, monkeypatch):
    path = str(tmp_path / "ambig.db")
    store = identity_store.IdentityStore(path)
    try:
        a = store.create_identity("human", handle="amb-a", display_name="甲")
        b = store.create_identity("human", handle="amb-b", display_name="乙")
        store.bind("feishu", "open_id", OPEN_ID, a.uid)
        store.bind("feishu", "union_id", OPEN_ID, b.uid)
    finally:
        store.close()
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    result = resolve_decider(
        OPEN_ID, channel="feishu", claims=(("feishu", "union_id", OPEN_ID),)
    )
    assert result.outcome == "ambiguous"
    assert result.uid == ""
    assert set(result.candidates) == {a.uid, b.uid}


def test_resolve_decider_machine_keys_have_no_attribution(ledger):
    for raw in ("", "audit:x", "system:cron", "agent:planner"):
        result = resolve_decider(raw, channel="feishu")
        assert result.outcome == "machine_key"
        assert result.uid == ""
    assert set(OUTCOMES) >= {
        "resolved", "unresolved", "ambiguous", "invalid", "machine_key", "unavailable"
    }


def test_resolve_decider_credential_uid_and_human_prefix(ledger):
    by_uid = resolve_decider(ledger["canonical"].uid, channel="feishu")
    assert (by_uid.outcome, by_uid.via) == ("resolved", "credential")
    assert by_uid.uid == ledger["canonical"].uid

    # 凭据 uid 是 alias ⇒ 也跟链接（canonical 快照才是归属口径）
    alias_uid = resolve_decider(ledger["alias"].uid, channel="feishu")
    assert alias_uid.outcome == "resolved"
    assert alias_uid.via == "credential"
    assert alias_uid.uid == ledger["canonical"].uid
    assert alias_uid.link_id == "lnk-0001"

    prefixed = resolve_decider(f"human:{OPEN_ID}", channel="feishu")
    assert prefixed.outcome == "resolved"
    assert prefixed.uid == ledger["canonical"].uid

    # 无效 uid（不存在）⇒ invalid，不猜
    ghost = resolve_decider(identity.mint_uid(), channel="feishu")
    assert ghost.outcome == "invalid"
    assert ghost.detail == "identity_missing"


def test_resolve_decider_invalid_or_unresolved_for_inactive_bindings(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "inactive.db")
    store = identity_store.IdentityStore(path)
    try:
        victim = store.create_identity("human", handle="inactive-person", display_name="离职")
        store.bind("feishu", "open_id", OPEN_ID, victim.uid)
        conn = sqlite3.connect(path)
        try:
            conn.execute("UPDATE identities SET status='disabled' WHERE uid = ?", (victim.uid,))
            conn.commit()
        finally:
            conn.close()
    finally:
        store.close()
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    result = resolve_decider(OPEN_ID, channel="feishu")
    assert result.outcome == "invalid"
    assert result.uid == ""
    assert result.detail == "not_active"


def test_resolve_decider_unavailable_without_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing.db"))
    result = resolve_decider(OPEN_ID, channel="feishu")
    assert result.outcome == "unavailable"
    assert result.uid == ""
    assert not (tmp_path / "missing.db").exists()


def test_resolve_decider_is_read_only(tmp_path, monkeypatch):
    """解析绝不建库 / 不写库（只读断言）：文件 mtime + 内容哈希不变."""
    path = str(tmp_path / "ro.db")
    info = _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    before = Path(path).read_bytes()
    resolve_decider(OPEN_ID, channel="feishu")
    resolve_decider("ou_UNKNOWN_0000000000000000", channel="feishu")
    resolve_decider(info["canonical"].uid, channel="feishu")
    assert Path(path).read_bytes() == before


def test_evidence_shape_is_json_serialisable(ledger):
    ev = resolve_decider(OPEN_ID, channel="feishu").as_evidence()
    assert ev["outcome"] == "resolved"
    assert ev["canonical_uid"] == ledger["canonical"].uid
    assert ev["chat_uid"] == ledger["alias"].uid
    assert ev["claims"] == [["feishu", "open_id", OPEN_ID]]
    assert json.loads(json.dumps(ev)) == ev
