"""#149 · project_members 写路径 canonical UID + legacy 行兼容。

覆盖：

- HTTP API（PUT / DELETE /v1/projects/{id}/members/{subject}）接受
  ``human:<external_id>``（按 active account_bindings 解析）与 profile 别名，
  落库 uid 是 canonical UID；未知 / 歧义 / 停用 ⇒ 400 + resolver 的 distinct code，
  不落库、不伪装成 member_not_found；
- legacy active 行（行上存的是旧标识）通过 canonical 目标可改角色 / 可撤销；
  同角色 PUT 做**原地 canonical 化**（保留 member id / granted_at_ms / 角色），
  不新增重复 active 行；
- 低层 authz（grant / revoke_member / bootstrap_members）同样先归一；
- 迁移（migrate_member_aliases）：``human:<external_id>`` 按 active
  account_bindings rename；已有 canonical 行 merge 保留高角色；ambiguous /
  unresolved 跳过；二次 apply 幂等。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd import identity
from shepherd.flow import authz
from shepherd.flow import db as flow_db
from shepherd.identity_migration import migrate_member_aliases
from shepherd.identity_store import IdentityStore

PRJ = "prj-1"
OWNER = "human-owner"

_MIGRATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_members (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id    TEXT NOT NULL,
  uid           TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('reporter','developer','maintainer','owner')),
  granted_by    TEXT NOT NULL,
  granted_at_ms INTEGER NOT NULL,
  revoked_at_ms INTEGER,
  revoked_by    TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pm_active
  ON project_members(project_id, uid) WHERE revoked_at_ms IS NULL;
CREATE TABLE IF NOT EXISTS domain_events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  occurred_at_ms  INTEGER NOT NULL,
  actor_uid       TEXT NOT NULL DEFAULT '',
  actor_agent     TEXT NOT NULL DEFAULT '',
  on_behalf       TEXT NOT NULL DEFAULT '',
  action          TEXT NOT NULL,
  resource_type   TEXT NOT NULL,
  resource_id     TEXT NOT NULL,
  project_id      TEXT NOT NULL DEFAULT '',
  before_rev      INTEGER,
  after_rev       INTEGER,
  fence           INTEGER,
  request_id      TEXT NOT NULL DEFAULT '',
  idempotency_key TEXT NOT NULL DEFAULT '',
  payload_json    TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS pending_grants (
  id             TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL,
  subject_uid    TEXT NOT NULL,
  target_role    TEXT NOT NULL,
  proposed_by    TEXT NOT NULL,
  reason         TEXT NOT NULL DEFAULT '',
  state          TEXT NOT NULL DEFAULT 'pending',
  created_at_ms  INTEGER NOT NULL,
  decided_at_ms  INTEGER,
  decided_by     TEXT NOT NULL DEFAULT ''
);
"""


def _call(world: World, method: str, path: str, *, token: str, body: dict[str, Any] | None = None, idem: str | None = None):
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if idem is not None:
        headers["Idempotency-Key"] = idem
    return world.app.handle(method, path, headers, payload)


def _db(world: World) -> sqlite3.Connection:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _active_rows(world: World, project_id: str = PRJ) -> list[sqlite3.Row]:
    conn = _db(world)
    try:
        return conn.execute(
            "SELECT * FROM project_members WHERE project_id = ? AND revoked_at_ms IS NULL ORDER BY id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="uid-write-test", project_key="UIDW")
        w.add_member(OWNER, "owner", project_id=PRJ, granted_at_ms=1_700_000_000_000)
        w.add_account(OWNER, kind="human", status="active")
        yield w
    finally:
        w.close()


def _mint_pair() -> tuple[str, str]:
    """在身份账本建两个 active human 身份，返回 (uid_a, uid_b)。"""
    uid_a = identity.mint_uid()
    uid_b = identity.mint_uid()
    with IdentityStore() as store:
        store.create_identity("human", uid=uid_a, handle=f"canon-{uid_a[-6:]}")
        store.create_identity("human", uid=uid_b, handle=f"canon-{uid_b[-6:]}")
    return uid_a, uid_b


# ── A · API 写路径接受身份标识并落 canonical UID ──────────────────────


def test_api_put_member_human_binding_lands_canonical_uid(world: World):
    uid_a, _ = _mint_pair()
    with IdentityStore() as store:
        store.bind("feishu", "open_id", "ou_bind_1", uid_a)
    owner_tok = world.mint(OWNER, kind="human", label=OWNER)

    resp = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/human:ou_bind_1",
        token=owner_tok,
        idem="uid-human-bind-1",
        body={"role": "developer", "expected_revision": 0},
    )
    assert resp.status == 201, resp.payload
    assert resp.payload["uid"] == uid_a
    rows = _active_rows(world)
    assert any(r["uid"] == uid_a and r["role"] == "developer" for r in rows)
    assert all(not str(r["uid"]).startswith("human:") for r in rows)
    # canonical 目标可读回
    detail = world.get(f"/v1/projects/{PRJ}/members/{uid_a}", token=owner_tok)
    assert detail.status == 200
    assert detail.payload["uid"] == uid_a


def test_api_put_member_profile_alias_lands_canonical_uid(world: World):
    uid_a, _ = _mint_pair()
    with IdentityStore() as store:
        store.set_legacy_alias("shepherd", "legacy-prof-x", uid_a)
    owner_tok = world.mint(OWNER, kind="human", label=OWNER)

    resp = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/legacy-prof-x",
        token=owner_tok,
        idem="uid-alias-1",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert resp.status == 201, resp.payload
    assert resp.payload["uid"] == uid_a
    assert any(r["uid"] == uid_a for r in _active_rows(world))


def test_api_rejects_unknown_ambiguous_disabled_without_writing(world: World):
    uid_a, uid_b = _mint_pair()
    uid_disabled = identity.mint_uid()
    with IdentityStore() as store:
        store.create_identity("human", uid=uid_disabled, handle="disabled-person", status="disabled")
        # 歧义：同一 external_id 在两个 claim 上绑到不同 uid
        store.bind("feishu", "open_id", "ou_ambig", uid_a)
        store.bind("feishu", "union_id", "ou_ambig", uid_b)
        # 停用：绑定指向 disabled 账号
        store.bind("feishu", "open_id", "ou_disabled", uid_disabled)
    owner_tok = world.mint(OWNER, kind="human", label=OWNER)

    cases = [
        ("no-such-person", "identity_unknown", 1),
        ("human:ou_nobody", "identity_unknown", 2),
        ("human:ou_ambig", "identity_ambiguous", 3),
        ("human:ou_disabled", "identity_disabled", 4),
        (uid_disabled, "identity_disabled", 5),
    ]
    for subject, expected_code, idx in cases:
        resp = _call(
            world,
            "PUT",
            f"/v1/projects/{PRJ}/members/{subject}",
            token=owner_tok,
            idem=f"uid-bad-{idx}",
            body={"role": "reporter", "expected_revision": 0},
        )
        assert resp.status == 400, (subject, resp.payload)
        assert resp.payload["code"] == expected_code, (subject, resp.payload)
    # 一个都没落库
    assert [r["uid"] for r in _active_rows(world)] == [OWNER]


def test_api_legacy_row_upgraded_in_place_and_revocable_via_canonical(world: World):
    uid_a, _ = _mint_pair()
    with IdentityStore() as store:
        store.bind("feishu", "open_id", "ou_legacy_1", uid_a)
    world.add_member("human:ou_legacy_1", "developer", project_id=PRJ, granted_at_ms=1_700_000_500_000)
    conn = _db(world)
    try:
        original = conn.execute(
            "SELECT id, granted_at_ms FROM project_members WHERE project_id = ? AND uid = 'human:ou_legacy_1'",
            (PRJ,),
        ).fetchone()
    finally:
        conn.close()
    owner_tok = world.mint(OWNER, kind="human", label=OWNER)

    # 同角色 PUT ⇒ 原地 canonical 化：id / granted_at_ms / 角色不变、单条 active 行
    noop = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{uid_a}",
        token=owner_tok,
        idem="uid-legacy-noop-1",
        body={"role": "developer", "expected_revision": int(original["granted_at_ms"])},
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["uid"] == uid_a
    assert noop.payload["revision"] == int(original["granted_at_ms"])
    conn = _db(world)
    try:
        row = conn.execute(
            "SELECT id, uid, role, granted_at_ms, revoked_at_ms FROM project_members WHERE id = ?",
            (int(original["id"]),),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["id"] == int(original["id"])
    assert row["uid"] == uid_a
    assert row["role"] == "developer"
    assert int(row["granted_at_ms"]) == int(original["granted_at_ms"])
    assert row["revoked_at_ms"] is None
    assert sum(1 for r in _active_rows(world) if r["uid"] == uid_a) == 1
    assert all(r["id"] != int(original["id"]) or r["uid"] == uid_a for r in _active_rows(world))

    # 通过 canonical 目标撤销 legacy 行
    rev = noop.payload["revision"]
    deleted = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{uid_a}",
        token=owner_tok,
        idem="uid-legacy-del-1",
        body={"reason": "清理", "expected_revision": rev},
    )
    assert deleted.status == 200, deleted.payload
    assert deleted.payload["deleted"] is True
    assert deleted.payload["uid"] == uid_a
    assert all(r["uid"] != uid_a for r in _active_rows(world))


# ── B · 低层 authz 写路径 ───────────────────────────────────────────────


@pytest.fixture()
def authz_db(tmp_path):
    conn = fx.make_db(tmp_path / "flow-authz-uid.db")
    fx.add_project(conn)
    fx.add_account(conn, "owner-u", kind="human")
    yield conn
    conn.close()


def test_authz_grant_and_revoke_resolve_and_upgrade_legacy(authz_db):
    uid_a, _ = _mint_pair()
    with IdentityStore() as store:
        store.set_legacy_alias("shepherd", "legacy-prof-g", uid_a)
        store.bind("feishu", "open_id", "ou_g", uid_a)
    fx.add_member(authz_db, "owner-u", "owner")

    # profile 别名 → canonical UID
    authz.grant("prj-1", "legacy-prof-g", "reporter", granted_by="owner-u", conn=authz_db)
    assert authz.role_of(uid_a, "prj-1", conn=authz_db) == "reporter"
    assert authz.role_of("legacy-prof-g", "prj-1", conn=authz_db) == "reporter"

    # legacy active 行 (human:<ext>) + canonical grant ⇒ 原地升级，不新增重复行
    fx.add_member(authz_db, "human:ou_g", "developer")
    before = authz_db.execute(
        "SELECT id, granted_at_ms FROM project_members WHERE uid = 'human:ou_g' AND revoked_at_ms IS NULL"
    ).fetchone()
    authz.grant("prj-1", uid_a, "maintainer", granted_by="owner-u", conn=authz_db)
    rows = authz_db.execute(
        "SELECT id, uid, role FROM project_members WHERE revoked_at_ms IS NULL AND uid IN (?, 'human:ou_g') ORDER BY id",
        (uid_a,),
    ).fetchall()
    # 已有 canonical active 行 ⇒ 走合并语义：canonical 行更新，legacy 副本撤销，
    # 不留两条 active 行
    active = authz_db.execute(
        "SELECT id, uid, role FROM project_members WHERE revoked_at_ms IS NULL AND uid = ?",
        (uid_a,),
    ).fetchall()
    assert len(active) == 1
    assert active[0]["role"] == "maintainer"
    legacy = authz_db.execute(
        "SELECT revoked_at_ms FROM project_members WHERE id = ?", (int(before["id"]),)
    ).fetchone()
    assert legacy["revoked_at_ms"] is not None
    assert authz.role_of(uid_a, "prj-1", conn=authz_db) == "maintainer"

    # 通过 canonical 目标撤销 legacy 行
    assert authz.revoke_member("prj-1", uid_a, revoked_by="owner-u", conn=authz_db) is True
    assert authz.role_of(uid_a, "prj-1", conn=authz_db) is None


def test_authz_bootstrap_members_and_reject_unknown(authz_db):
    uid_a, _ = _mint_pair()
    with IdentityStore() as store:
        store.bind("feishu", "open_id", "ou_boot_1", uid_a)
    fx.add_project(authz_db, "prj-boot")
    authz.bootstrap_members(
        "prj-boot",
        [("human:ou_boot_1", "owner")],
        granted_by="cli:ubuntu",
        conn=authz_db,
    )
    assert authz.role_of(uid_a, "prj-boot", conn=authz_db) == "owner"
    raw = authz_db.execute(
        "SELECT uid FROM project_members WHERE project_id = 'prj-boot' AND revoked_at_ms IS NULL"
    ).fetchall()
    assert [r["uid"] for r in raw] == [uid_a]

    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-boot", "definitely-unknown", "reporter", granted_by=uid_a, conn=authz_db)
    assert exc.value.code == "identity_unknown"
    assert authz.role_of("definitely-unknown", "prj-boot", conn=authz_db) is None


# ── C · 迁移：human:<external_id> 按 active account_bindings 解析 ───────


def _init_migration_flow(path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_MIGRATION_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _insert_member(path, project_id: str, uid: str, role: str, *, granted_at_ms: int = 1_700_000_000_000) -> int:
    conn = sqlite3.connect(str(path))
    try:
        cur = conn.execute(
            "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms,"
            " revoked_at_ms, revoked_by) VALUES (?, ?, ?, 'test', ?, NULL, '')",
            (project_id, uid, role, granted_at_ms),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _migration_rows(path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("SELECT * FROM project_members ORDER BY id").fetchall())
    finally:
        conn.close()


def test_migration_human_binding_rename_merge_skip_and_idempotent(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    identity_db = data / "identity.db"
    flow_path = data / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_db))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_path))
    _init_migration_flow(flow_path)

    actor = identity.mint_uid()
    canon_rename = identity.mint_uid()
    canon_merge_a = identity.mint_uid()
    canon_merge_b = identity.mint_uid()
    ambig_a = identity.mint_uid()
    ambig_b = identity.mint_uid()
    with IdentityStore() as store:
        store.create_identity("human", uid=actor, handle="migration-actor")
        store.create_identity("agent", uid=canon_rename, handle="canon-rename")
        store.create_identity("agent", uid=canon_merge_a, handle="canon-merge-a")
        store.create_identity("agent", uid=canon_merge_b, handle="canon-merge-b")
        store.create_identity("agent", uid=ambig_a, handle="ambig-a")
        store.create_identity("agent", uid=ambig_b, handle="ambig-b")
        store.bind("feishu", "open_id", "ou_rename", canon_rename)
        store.bind("feishu", "open_id", "ou_merge", canon_merge_a)
        store.bind("feishu", "open_id", "ou_ambig", ambig_a)
        store.bind("feishu", "union_id", "ou_ambig", ambig_b)

    rename_id = _insert_member(flow_path, "p-ren", "human:ou_rename", "developer")
    merge_target = _insert_member(flow_path, "p-mrg", canon_merge_a, "reporter", granted_at_ms=100)
    merge_alias = _insert_member(flow_path, "p-mrg", "human:ou_merge", "maintainer", granted_at_ms=200)
    _insert_member(flow_path, "p-skip", "human:ou_ambig", "developer")
    _insert_member(flow_path, "p-skip", "human:ou_unbound", "developer")

    dry = migrate_member_aliases(flow_db=str(flow_path), identity_db=str(identity_db))
    assert dry["apply"] is False
    assert dry["skipped_counts"]["ambiguous"] == 1
    assert dry["skipped_counts"]["unresolved"] == 1
    actions = {(c["project_id"], c["from_uid"]): c["action"] for c in dry["candidates"]}
    assert actions[("p-ren", "human:ou_rename")] == "rename"
    assert actions[("p-mrg", "human:ou_merge")] == "merge"
    assert all(r["uid"] != canon_rename for r in _migration_rows(flow_path))

    applied = migrate_member_aliases(
        flow_db=str(flow_path), identity_db=str(identity_db), by=actor, apply=True
    )
    assert len(applied["done"]) == 2
    rows = {int(r["id"]): r for r in _migration_rows(flow_path)}
    assert rows[rename_id]["uid"] == canon_rename
    assert rows[rename_id]["role"] == "developer"
    # merge：保留较高角色（maintainer）并撤销 alias 行
    assert rows[merge_target]["role"] == "maintainer"
    assert rows[merge_target]["revoked_at_ms"] is None
    assert rows[merge_alias]["revoked_at_ms"] is not None
    # ambiguous / unresolved 原样跳过
    skipped = [r for r in rows.values() if r["project_id"] == "p-skip"]
    assert {r["uid"] for r in skipped} == {"human:ou_ambig", "human:ou_unbound"}

    # 二次 apply：幂等（无新候选、无新事件）
    again = migrate_member_aliases(
        flow_db=str(flow_path), identity_db=str(identity_db), by=actor, apply=True
    )
    assert again["done"] == []
