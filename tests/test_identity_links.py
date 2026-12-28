"""显式身份链接（#405 · M3）：link / unlink / links 领域操作 + CLI + 审计。

真源：``docs/design/approval-identity.md`` §四（4.1–4.6）/ §九（``test_identity_links.py``）。

被测的三层 · What is under test
--------------------------------
1. ``identity_store`` 领域操作（``link_identity`` / ``unlink_identity`` / ``list_links``）：
   §4.2 全部前置校验、无链、alias 唯一 active、幂等、canonical 登录侧绑定资格、只追加行。
2. CLI ``shepherd identity link|links|unlink``：默认 dry-run（只读）、``--apply`` 才写、
   唯一入口 proven platform-admin（无 ``--by``）、退出码 0/1/2/3、``--json``。
3. 审计 ``identity.link_created`` / ``identity.link_revoked`` 写 flow ``domain_events``
   （``resource_type='identity'``、``actor_uid``=操作者规范 uid、payload 按 §4.6）；
   事件写失败 ⇒ 整笔回滚（**不留无痕链接**）。

隔离 · Isolation
----------------
身份账本与 flow.db 都在 ``tmp_path``；``SHEPHERD_IDENTITY_DB`` 与 ``flow_db.DB_PATH``
显式指向临时文件（绝不落进真实 ``~/.shepherd``）。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

import _flow_foundation_db as foundation
from shepherd import identity_store
from shepherd.approval import engine as approval_engine
from shepherd.flow import commands as flow_commands
from shepherd.flow import db as flow_db
from shepherd.identity_store import IdentityStore

# 16 位 Crockford uid（无 I / L / O / U）
ADMIN = "ADMN000000000001"
ADMIN2 = "ADMN000000000009"
ALIAS = "ABSA000000000002"
CANON = "CANB000000000003"
CANON2 = "CANC000000000004"
OTHER = "XTHR000000000005"
AGENT = "AGNT000000000006"
GONE = "GXNE000000000007"
NOBIND = "NXBN000000000008"

OPEN_ID = "ou_TEST_LINK_ALIAS_00000001"
SUB_CANON = "sub-canonical-000000000001"
SUB_CANON2 = "sub-canonical-000000000002"
SUB_ADMIN = "sub-admin-00000000000001"
SUB_OTHER = "sub-other-00000000000001"


# ══════════════════════════════════════════════════════════════════
#  夹具：tmp 身份账本 + tmp flow.db（真 schema，不手抄 DDL）
# ══════════════════════════════════════════════════════════════════


def _seed_ledger(path: str) -> None:
    store = IdentityStore(path)
    try:
        store.create_identity("human", uid=ALIAS, handle="chat-person", display_name="")
        store.bind("feishu", "open_id", OPEN_ID, ALIAS)
        store.create_identity("human", uid=CANON, handle="idp-person", display_name="规范姓名")
        store.bind("workbench:acme", "user_id", SUB_CANON, CANON, scope="tenant")
        store.create_identity("human", uid=CANON2, handle="idp-person-2", display_name="第二规范")
        store.bind("workbench:acme", "user_id", SUB_CANON2, CANON2, scope="tenant")
        store.create_identity("human", uid=ADMIN, handle="platform-admin")
        store.bind("workbench:acme", "user_id", SUB_ADMIN, ADMIN, scope="tenant")
        store.create_identity("human", uid=ADMIN2, handle="platform-admin-2")
        store.bind("workbench:acme", "user_id", "sub-admin2-000000000001", ADMIN2, scope="tenant")
        store.create_identity("human", uid=OTHER, handle="other-person")
        store.bind("feishu", "open_id", "ou_TEST_LINK_OTHER_00000001", OTHER)
        store.bind("workbench:acme", "user_id", SUB_OTHER, OTHER, scope="tenant")
        store.create_identity("human", uid=GONE, handle="disabled-person", status="disabled")
        store.bind("workbench:acme", "user_id", "sub-gone-00000000000001", GONE, scope="tenant")
        store.create_identity("agent", uid=AGENT, handle="an-agent")
        store.bind("workbench:acme", "user_id", "sub-agent-0000000000001", AGENT, scope="tenant")
    finally:
        store.close()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    identity_path = str(tmp_path / "identity.db")
    flow_path = str(tmp_path / "flow.db")

    conn = foundation.make_db(flow_path)
    conn.close()
    approval_engine.ensure_schema(flow_path)
    _seed_ledger(identity_path)

    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", identity_path)
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)
    return {"identity": identity_path, "flow": flow_path, "home": str(home)}


# ── helpers ───────────────────────────────────────────────────────────


def _run_cli(monkeypatch, *argv: str) -> int:
    import sys

    from shepherd import cli

    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _patch_operator(
    monkeypatch,
    *,
    uid: str = ADMIN,
    profile: str = "default",
    resolved: bool = True,
    admin: bool = True,
    proven: bool = True,
    role: str = "platform-admin",
) -> None:
    from shepherd.flow import subjects
    from shepherd.profile_cli import operator as operator_mod

    fake = operator_mod.Operator(
        kind="admin" if admin else "human",
        profile=profile,
        role=role,
        unit="shepherd-gateway.service" if proven else "",
        proven=proven,
        detail="test operator",
    )
    monkeypatch.setattr(operator_mod, "resolve_operator", lambda *a, **k: fake)
    monkeypatch.setattr(
        subjects,
        "resolve_identity",
        lambda identifier, *, conn=None: subjects.IdentityResolution(
            identifier=str(identifier),
            uid=uid if resolved else "",
            status=subjects.RESOLUTION_OK if resolved else subjects.RESOLUTION_UNKNOWN,
            via="test",
            detail="test",
        ),
    )


def _rows(path: str, sql: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _links(world) -> list[dict]:
    return _rows(
        world["identity"],
        "SELECT * FROM identity_links ORDER BY created_at, link_id",
    )


def _events(world, action: str | None = None) -> list[dict]:
    sql = "SELECT * FROM domain_events"
    params: tuple = ()
    if action:
        sql += " WHERE action = ?"
        params = (action,)
    sql += " ORDER BY id"
    return _rows(world["flow"], sql, params)


def _seed_affected(world, alias_uid: str = ALIAS) -> None:
    """造受影响的归属行：1 个项目 created_by=alias + owner 行 + 2 条审批行。"""
    conn = sqlite3.connect(world["flow"])
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key, created_by) VALUES (?, ?, ?, ?)",
            ("prj-link-1", "链接测试项目", "LNK", alias_uid),
        )
        conn.execute(
            "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms)"
            " VALUES ('prj-link-1', ?, 'owner', ?, 1)",
            (alias_uid, alias_uid),
        )
        for i, decided in enumerate((OPEN_ID, f"human:{OPEN_ID}"), start=1):
            conn.execute(
                "INSERT INTO approval_requests (id, action, target, status, decided_by)"
                " VALUES (?, 'project.create', 'p', 'approved', ?)",
                (f"apr-link-{i}", decided),
            )
        conn.commit()
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════
#  1 · 建表自愈
# ══════════════════════════════════════════════════════════════════


def test_identity_links_table_self_heals_on_old_ledger(world, monkeypatch, capsys):
    """老库没有 ``identity_links`` 表 ⇒ 写路径 ``_ensure_schema`` 自动建表后照常落库."""
    conn = sqlite3.connect(world["identity"])
    try:
        conn.execute("DROP TABLE identity_links")
        conn.commit()
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_links'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()

    # 只读面：缺表 ⇒ 视作无链接（绝不建表）
    assert identity_store.list_links() == []

    _patch_operator(monkeypatch)
    rc = _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "同一人：聊天侧 → IdP 登录侧", "--apply", "--json",
    )
    assert rc == 0, capsys.readouterr().err
    data = json.loads(capsys.readouterr().out)
    assert data["applied"] is True and data["changed"] is True
    rows = _links(world)
    assert len(rows) == 1
    assert rows[0]["alias_uid"] == ALIAS and rows[0]["canonical_uid"] == CANON
    assert rows[0]["status"] == "active"


# ══════════════════════════════════════════════════════════════════
#  2 · dry-run / apply
# ══════════════════════════════════════════════════════════════════


def test_link_dry_run_writes_nothing_and_reports_shape(world, monkeypatch, capsys):
    """默认 dry-run：只读 — 零行、零事件；输出 §4.4 的形状（含 affected 计数）."""
    _seed_affected(world)
    _patch_operator(monkeypatch)

    rc = _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "同一人", "--json",
    )
    assert rc == 0, capsys.readouterr().err
    data = json.loads(capsys.readouterr().out)

    assert data["applied"] is False
    assert data["would_write"] is True
    assert data["changed"] is False and data["idempotent"] is False
    assert data["alias_uid"] == ALIAS and data["canonical_uid"] == CANON
    assert data["alias_bindings"] == [
        {"channel": "feishu", "claim": "open_id", "external_id": OPEN_ID, "scope": "app"}
    ]
    assert data["canonical_login_bindings"] == [
        {"channel": "workbench:acme", "claim": "user_id", "external_id": SUB_CANON,
         "scope": "tenant"}
    ]
    assert data["affected"] == {
        "projects_created_by": 1, "owner_rows": 1, "approval_rows": 2,
    }
    # 零写：没有链接行、没有审计事件
    assert _links(world) == []
    assert _events(world, "identity.link_created") == []


def test_link_apply_writes_row_and_event(world, monkeypatch, capsys):
    """--apply：写 identity_links 行（字段齐全）+ flow domain_events（§4.6 payload）."""
    _seed_affected(world)
    _patch_operator(monkeypatch)

    rc = _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "同一人：聊天侧 → IdP 登录侧", "--apply", "--json",
    )
    assert rc == 0, capsys.readouterr().err
    data = json.loads(capsys.readouterr().out)
    assert data["applied"] is True and data["changed"] is True
    assert data["idempotent"] is False
    assert data["link_id"].startswith("lnk_") and len(data["link_id"]) == 20
    assert data["event_id"] > 0
    assert data["affected"] == {
        "projects_created_by": 1, "owner_rows": 1, "approval_rows": 2,
    }

    rows = _links(world)
    assert len(rows) == 1
    row = rows[0]
    assert row["link_id"] == data["link_id"]
    assert row["alias_uid"] == ALIAS and row["canonical_uid"] == CANON
    assert row["status"] == "active"
    assert row["created_by"] == ADMIN  # 操作者规范 uid
    assert row["operator_profile"] == "default"
    assert row["reason"] == "同一人：聊天侧 → IdP 登录侧"
    assert row["created_at"] and row["updated_at"] == row["created_at"]
    assert row["revoked_at"] == "" and row["revoked_by"] == "" and row["revoked_reason"] == ""

    events = _events(world, "identity.link_created")
    assert len(events) == 1
    ev = events[0]
    assert ev["id"] == data["event_id"]
    assert ev["resource_type"] == "identity"
    assert ev["resource_id"] == ALIAS
    assert ev["project_id"] == ""
    assert ev["actor_uid"] == ADMIN
    assert ev["actor_agent"] == "default"
    payload = json.loads(ev["payload_json"])
    assert payload == {
        "alias_uid": ALIAS,
        "canonical_uid": CANON,
        "link_id": data["link_id"],
        "reason": "同一人：聊天侧 → IdP 登录侧",
        "operator_profile": "default",
        "operator_proven": True,
        "operator_proof": "test operator",
    }
    # account_bindings 原封不动（不改绑）
    bindings = _rows(
        world["identity"],
        "SELECT channel, claim, external_id, uid FROM account_bindings"
        " WHERE uid IN (?, ?) ORDER BY channel, claim, external_id",
        (ALIAS, CANON),
    )
    assert {"channel": "feishu", "claim": "open_id", "external_id": OPEN_ID, "uid": ALIAS} in bindings
    assert any(b["uid"] == CANON and b["external_id"] == SUB_CANON for b in bindings)
    assert len(bindings) == 2  # alias 1 条 + canonical 1 条 —— 无新增、无改绑
    assert all(b["uid"] != CANON for b in bindings if b["external_id"] == OPEN_ID)


def test_link_is_idempotent_for_the_same_pair(world, monkeypatch, capsys):
    """重复 link 同一 active 对 ⇒ 幂等成功：不新行、不新事件、退出码 0."""
    _patch_operator(monkeypatch)
    argv = (
        "identity", "link", ALIAS, "--to", CANON,
        "--reason", "同一人", "--apply", "--json",
    )
    assert _run_cli(monkeypatch, *argv) == 0
    first = json.loads(capsys.readouterr().out)
    assert _run_cli(monkeypatch, *argv) == 0
    second = json.loads(capsys.readouterr().out)

    assert second["idempotent"] is True
    assert second["would_write"] is False and second["changed"] is False
    assert second["link_id"] == first["link_id"]
    assert second["event_id"] == 0
    assert len(_links(world)) == 1
    assert len(_events(world, "identity.link_created")) == 1

    # 人读形态也走幂等分支
    _patch_operator(monkeypatch)
    assert _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "同一人", "--apply",
    ) == 0
    assert "idempotent" in capsys.readouterr().out


def test_link_rejects_alias_already_linked_to_another_canonical(world, monkeypatch, capsys):
    """alias 已 active 链接到别的 canonical ⇒ 拒绝（不允许热切换；先 unlink 再 link）."""
    _patch_operator(monkeypatch)
    assert _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "先链 A→B", "--apply",
    ) == 0
    capsys.readouterr()

    rc = _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON2,
        "--reason", "想改指 C", "--apply",
    )
    assert rc == 2
    assert "alias_already_linked" in capsys.readouterr().err
    assert len(_links(world)) == 1
    assert len(_events(world, "identity.link_created")) == 1

    # unlink 之后可以重新 link（只追加：旧行保留为 revoked，新行新建）
    assert _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "改指前先撤销", "--apply",
    ) == 0
    capsys.readouterr()
    rc = _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON2,
        "--reason", "改指 C", "--apply", "--json",
    )
    assert rc == 0, capsys.readouterr().err
    data = json.loads(capsys.readouterr().out)
    assert data["canonical_uid"] == CANON2
    rows = _links(world)
    assert len(rows) == 2
    assert {r["status"] for r in rows} == {"active", "revoked"}
    active = [r for r in rows if r["status"] == "active"]
    assert len(active) == 1 and active[0]["link_id"] == data["link_id"]
    assert active[0]["canonical_uid"] == CANON2


# ══════════════════════════════════════════════════════════════════
#  3 · 前置校验（§4.2，全部 fail closed，退出码 2）
# ══════════════════════════════════════════════════════════════════


def test_link_rejects_bad_identities_and_unqualified_canonical(world, monkeypatch, capsys):
    """非 human / 停用 / 无登录侧绑定 / 无绑定 / 自链 / 不存在的 uid —— 全部拒（退出码 2）."""
    _patch_operator(monkeypatch)

    def _link(alias: str, canonical: str, reason: str = "test") -> tuple[int, str]:
        rc = _run_cli(
            monkeypatch, "identity", "link", alias, "--to", canonical,
            "--reason", reason, "--apply",
        )
        return rc, capsys.readouterr().err

    # canonical 是 agent ⇒ not_human
    rc, err = _link(ALIAS, AGENT)
    assert rc == 2 and "not_human" in err
    # canonical 停用 ⇒ not_active
    rc, err = _link(ALIAS, GONE)
    assert rc == 2 and "not_active" in err
    # alias == canonical ⇒ self_link_not_allowed
    rc, err = _link(ALIAS, ALIAS)
    assert rc == 2 and "self_link_not_allowed" in err
    # canonical 只有 feishu open_id（app 级）绑定 ⇒ 不是登录侧绑定
    store = IdentityStore(world["identity"])
    try:
        store.create_identity("human", uid=NOBIND, handle="only-open-id")
        store.bind("feishu", "open_id", "ou_TEST_LINK_ONLYAPP_00001", NOBIND)
    finally:
        store.close()
    rc, err = _link(ALIAS, NOBIND)
    assert rc == 2 and "canonical_login_binding_missing" in err
    # alias 没有任何 active 绑定
    store = IdentityStore(world["identity"])
    try:
        store.create_identity("human", uid="ZERX000000000010", handle="zero-bindings")
    finally:
        store.close()
    rc, err = _link("ZERX000000000010", CANON)
    assert rc == 2 and "alias_binding_missing" in err
    # 目标不在账本
    rc, err = _link(ALIAS, "M1SS000000000011")
    assert rc == 2 and "identity_not_found" in err
    # 不是合法 uid
    rc, err = _link("not-a-uid", CANON)
    assert rc == 2 and "invalid_argument" in err
    # reason 空
    rc, err = _link(ALIAS, CANON, "   ")
    assert rc == 2 and "reason_required" in err

    assert _links(world) == []
    assert _events(world, "identity.link_created") == []


def test_link_rejects_chains_in_both_directions(world, monkeypatch, capsys):
    """无链（§4.2 #6）：canonical 不得是 alias；alias 不得是 canonical —— 均拒."""
    _patch_operator(monkeypatch)

    # 方向一：alias 已是某条 active 链接的 canonical（ALIAS→CANON2 active，再 OTHER→ALIAS）
    assert _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON2,
        "--reason", "A→C2", "--apply",
    ) == 0
    capsys.readouterr()
    # ALIAS 需要登录侧绑定资格才会走到「无链」这一关（§4.3 canonical 资格）
    store = IdentityStore(world["identity"])
    try:
        store.bind("workbench:acme", "user_id", "sub-alias-000000000001", ALIAS, scope="tenant")
    finally:
        store.close()
    rc = _run_cli(
        monkeypatch, "identity", "link", OTHER, "--to", ALIAS,
        "--reason", "O→A（成链）", "--apply",
    )
    assert rc == 2
    assert "link_chain_not_allowed" in capsys.readouterr().err

    # 方向二：canonical 本身是某条 active 链接的 alias（OTHER→CANON active，再 CANON→CANON2）
    assert _run_cli(
        monkeypatch, "identity", "link", OTHER, "--to", CANON,
        "--reason", "O→B", "--apply",
    ) == 0
    capsys.readouterr()
    rc = _run_cli(
        monkeypatch, "identity", "link", CANON, "--to", CANON2,
        "--reason", "B→C2（成链）", "--apply",
    )
    assert rc == 2 and "link_chain_not_allowed" in capsys.readouterr().err

    # 只写成了两条合法链接
    assert sorted(r["canonical_uid"] for r in _links(world)) == sorted([CANON2, CANON])


# ══════════════════════════════════════════════════════════════════
#  4 · unlink / links
# ══════════════════════════════════════════════════════════════════


def test_unlink_is_idempotent_and_keeps_history(world, monkeypatch, capsys):
    """unlink：status=revoked + revoked_* 字段 + identity.link_revoked；重复 ⇒ 幂等 no-op."""
    _patch_operator(monkeypatch)
    assert _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "建立", "--apply", "--json",
    ) == 0
    link = json.loads(capsys.readouterr().out)

    # dry-run unlink 不写
    rc = _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "撤销预览", "--json",
    )
    assert rc == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["applied"] is False and preview["would_write"] is True
    assert preview["link_id"] == link["link_id"]
    assert _links(world)[0]["status"] == "active"

    # apply unlink
    rc = _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "成员改走 canonical",
        "--apply", "--json",
    )
    assert rc == 0, capsys.readouterr().err
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["applied"] is True and revoked["changed"] is True
    assert revoked["idempotent"] is False
    assert revoked["link_id"] == link["link_id"]
    assert revoked["event_id"] > 0

    row = _links(world)[0]
    assert row["status"] == "revoked"
    assert row["revoked_by"] == ADMIN
    assert row["revoked_reason"] == "成员改走 canonical"
    assert row["revoked_at"] == row["updated_at"]
    assert row["created_by"] == ADMIN and row["reason"] == "建立"  # 历史行保留

    events = _events(world, "identity.link_revoked")
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["link_id"] == link["link_id"]
    assert payload["alias_uid"] == ALIAS and payload["canonical_uid"] == CANON
    assert payload["reason"] == "成员改走 canonical"
    assert payload["operator_proven"] is True
    assert events[0]["resource_type"] == "identity"
    assert events[0]["resource_id"] == ALIAS
    assert events[0]["actor_uid"] == ADMIN

    # 幂等：再次 unlink ⇒ 成功 no-op，不新事件
    rc = _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "再来一次", "--apply", "--json",
    )
    assert rc == 0
    again = json.loads(capsys.readouterr().out)
    assert again["idempotent"] is True and again["would_write"] is False
    assert again["event_id"] == 0
    assert len(_events(world, "identity.link_revoked")) == 1
    assert len(_links(world)) == 1


def test_links_lists_active_and_all(world, monkeypatch, capsys):
    """``identity links`` 只读：默认只看 active；``--all`` 含 revoked；``--json`` 机读."""
    _patch_operator(monkeypatch)
    assert _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "建立", "--apply",
    ) == 0
    capsys.readouterr()

    rc = _run_cli(monkeypatch, "identity", "links", "--json")
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 1 and data["include_revoked"] is False
    assert data["links"][0]["alias_uid"] == ALIAS
    assert data["links"][0]["status"] == "active"

    assert _run_cli(monkeypatch, "identity", "links") == 0
    out = capsys.readouterr().out
    assert f"alias={ALIAS}" in out
    assert " active " in out
    assert "lnk_" in out

    assert _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "撤销", "--apply",
    ) == 0
    capsys.readouterr()

    assert _run_cli(monkeypatch, "identity", "links", "--json") == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0
    assert _run_cli(monkeypatch, "identity", "links", "--all", "--json") == 0
    all_links = json.loads(capsys.readouterr().out)
    assert all_links["count"] == 1
    assert all_links["links"][0]["status"] == "revoked"
    assert all_links["links"][0]["revoked_reason"] == "撤销"

    # 空账本 / 缺账本 ⇒ 只读、不建库
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(world["home"] + "/nope.db"))
    assert _run_cli(monkeypatch, "identity", "links", "--json") == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0


# ══════════════════════════════════════════════════════════════════
#  5 · 唯一入口：proven platform-admin（退出码 3）
# ══════════════════════════════════════════════════════════════════


def test_non_proven_admin_is_rejected_with_exit_3(world, monkeypatch, capsys):
    """非 proven platform-admin / 操作者身份映射不出 ⇒ 退出码 3，零写入."""
    argv = ("identity", "link", ALIAS, "--to", CANON, "--reason", "x", "--apply")

    # ① 普通 human 交互档（非 admin）⇒ platform_admin_required
    _patch_operator(monkeypatch, admin=False, role="")
    assert _run_cli(monkeypatch, *argv) == 3
    assert "platform_admin_required" in capsys.readouterr().err

    # ② 声称 admin 但没有 unit 证明 ⇒ platform_admin_required
    _patch_operator(monkeypatch, proven=False)
    assert _run_cli(monkeypatch, *argv) == 3
    assert "platform_admin_required" in capsys.readouterr().err

    # ③ profile → uid 解析不出 ⇒ operator_identity_unresolved
    _patch_operator(monkeypatch, resolved=False)
    assert _run_cli(monkeypatch, *argv) == 3
    assert "operator_identity_unresolved" in capsys.readouterr().err

    # unlink 同样要证明（先手工造一条 active 链接，证明拒绝后仍是 active）
    store = IdentityStore(world["identity"])
    try:
        store.close()
    finally:
        pass
    conn = sqlite3.connect(world["identity"])
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES ('lnk_seed0000000001', ?, ?, 'active', ?, 'default', 'seed',"
            " '2026-12-01 00:00:00', '2026-12-01 00:00:00')",
            (ALIAS, CANON, ADMIN),
        )
        conn.commit()
    finally:
        conn.close()
    _patch_operator(monkeypatch, admin=False, role="")
    assert _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "y", "--apply",
    ) == 3
    assert "platform_admin_required" in capsys.readouterr().err
    assert _links(world)[0]["status"] == "active"

    # 全程零事件（没有任何一次 --apply 成功）
    assert _events(world, "identity.link_created") == []
    assert _events(world, "identity.link_revoked") == []


def test_operator_uid_follows_active_link(world, monkeypatch, capsys):
    """操作者自己若已是 active 链接的 alias ⇒ actor_uid / created_by 写 canonical（§4.6）."""
    _patch_operator(monkeypatch, uid=ADMIN)
    assert _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "建立", "--apply",
    ) == 0
    capsys.readouterr()
    # 把「操作者 ADMIN」也链到 CANON2（直接写库模拟既有链接）
    conn = sqlite3.connect(world["identity"])
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES ('lnk_seedadmin00001', ?, ?, 'active', ?, 'default', 'seed',"
            " '2026-12-01 00:00:00', '2026-12-01 00:00:00')",
            (ADMIN, CANON2, CANON2),
        )
        conn.commit()
    finally:
        conn.close()
    # 这次 unlink 由「ADMIN（alias of CANON2）」执行 ⇒ revoked_by / actor_uid = CANON2
    _patch_operator(monkeypatch, uid=ADMIN)
    assert _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "撤销", "--apply",
    ) == 0
    capsys.readouterr()
    alink = next(r for r in _links(world) if r["alias_uid"] == ALIAS)
    assert alink["revoked_by"] == CANON2
    ev = _events(world, "identity.link_revoked")[0]
    assert ev["actor_uid"] == CANON2


# ══════════════════════════════════════════════════════════════════
#  6 · 事件写失败 ⇒ 整笔回滚（不留无痕链接）
# ══════════════════════════════════════════════════════════════════


def test_link_audit_event_failure_rolls_back(world, monkeypatch, capsys):
    """审计事件写不进去 ⇒ identity_links 那一笔回滚、退出码 1、不留无痕链接."""
    _patch_operator(monkeypatch)
    monkeypatch.setattr(
        flow_commands, "emit_identity_link_event", lambda *a, **k: None
    )
    rc = _run_cli(
        monkeypatch, "identity", "link", ALIAS, "--to", CANON,
        "--reason", "事件失败", "--apply",
    )
    assert rc == 1
    assert "audit_event_unavailable" in capsys.readouterr().err
    assert _links(world) == []
    assert _events(world, "identity.link_created") == []

    # unlink 同理：事件写不进去 ⇒ 链接保持 active（整笔回滚）
    conn = sqlite3.connect(world["identity"])
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES ('lnk_seedrollback01', ?, ?, 'active', ?, 'default', 'seed',"
            " '2026-12-01 00:00:00', '2026-12-01 00:00:00')",
            (ALIAS, CANON, ADMIN),
        )
        conn.commit()
    finally:
        conn.close()
    rc = _run_cli(
        monkeypatch, "identity", "unlink", ALIAS, "--reason", "事件失败", "--apply",
    )
    assert rc == 1 and "audit_event_unavailable" in capsys.readouterr().err
    assert _links(world)[0]["status"] == "active"
    assert _events(world, "identity.link_revoked") == []


def test_link_audit_exception_rolls_back_domain_level(world):
    """领域层：audit 回调抛异常 / 返回空 / 缺回调 ⇒ LinkError(audit_event_unavailable) + 回滚."""
    def _boom(link):
        raise RuntimeError("flow.db 写不进去")

    with pytest.raises(identity_store.LinkError) as excinfo:
        identity_store.link_identity(
            ALIAS, CANON, reason="事件失败", created_by=ADMIN,
            operator_profile="default", apply=True, audit=_boom,
        )
    assert excinfo.value.code == "audit_event_unavailable"
    assert excinfo.value.exit_code == 1
    assert _links(world) == []

    with pytest.raises(identity_store.LinkError) as excinfo:
        identity_store.link_identity(
            ALIAS, CANON, reason="无审计回调", created_by=ADMIN,
            apply=True, audit=None,
        )
    assert excinfo.value.code == "audit_event_unavailable"
    assert _links(world) == []


# ══════════════════════════════════════════════════════════════════
#  7 · 领域层只读面
# ══════════════════════════════════════════════════════════════════


def test_list_links_read_only_never_creates_a_ledger(tmp_path, monkeypatch, world):
    """``list_links`` 只读：账本缺失 ⇒ ``[]`` 且不建文件；缺表 ⇒ ``[]`` 且不建表."""
    missing = tmp_path / "missing-identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(missing))
    assert identity_store.list_links() == []
    assert not missing.exists()

    conn = sqlite3.connect(world["identity"])
    try:
        conn.execute("DROP TABLE identity_links")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", world["identity"])
    assert identity_store.list_links(include_revoked=True) == []
    conn = sqlite3.connect(world["identity"])
    try:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_links'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()

    # dry-run link / unlink 在缺账本时同样只读：identity_not_found + 幂等 no-op，不建空库
    missing2 = tmp_path / "missing-link.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(missing2))
    with pytest.raises(identity_store.LinkError) as excinfo:
        identity_store.link_identity(ALIAS, CANON, reason="dry", apply=False)
    assert excinfo.value.code == "identity_not_found"
    assert not missing2.exists()
    out = identity_store.unlink_identity(ALIAS, reason="dry", apply=False)
    assert out.idempotent is True and out.would_write is False
    assert not missing2.exists()
