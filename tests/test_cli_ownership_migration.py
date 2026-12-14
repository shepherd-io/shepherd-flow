"""0.1.4 身份卫生 · ownership import-agents / migrate-member-aliases CLI 定向测试。

覆盖：
- ``import-agents`` CLI：报告字段 + 幂等 + 不动 flow.db；
- ``migrate-member-aliases`` dry-run 不写库；rename；merge 保留较高角色并撤销
  alias + 写事件；owner 不丢；ambiguous/unresolved/cli/already_identity 跳过；
  非 active human ``--by`` 拒绝；二次 apply 幂等。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

import shepherd.cli as cli
from shepherd.flow import db as flow_db
from shepherd.identity_store import IdentityStore

HUMAN = "PERSN00000000001"
HUMAN_DISABLED = "PERSN00000000002"
HUMAN_AGENT = "AGENT00000000009"
CANON_A = "AGENT00000000001"
CANON_B = "AGENT00000000002"
CANON_C = "AGENT00000000003"
CANON_D = "AGENT00000000004"
CANON_E = "AGENT00000000005"

_FLOW_SCHEMA = """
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


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch) -> dict[str, Path]:
    data = tmp_path / "data"
    data.mkdir()
    identity = data / "identity.db"
    flow = data / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    return {"identity": identity, "flow": flow, "root": tmp_path}


def run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _init_flow(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_FLOW_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _db_bytes(path: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            digests[suffix or "main"] = hashlib.sha256(
                candidate.read_bytes()
            ).hexdigest()
    return digests


def _seed_identity(uid: str, kind: str, handle: str, *, status: str = "active") -> None:
    with IdentityStore() as store:
        store.create_identity(kind, uid=uid, handle=handle)
        if status != "active":
            store.set_status(uid, status)


def _seed_alias(profile: str, uid: str, framework: str = "shepherd") -> None:
    with IdentityStore() as store:
        store.set_legacy_alias(framework, profile, uid)


def _insert_member(
    path: Path,
    project_id: str,
    uid: str,
    role: str,
    *,
    granted_at_ms: int = 1700000000000,
    revoked_at_ms: int | None = None,
    revoked_by: str = "",
) -> int:
    conn = sqlite3.connect(str(path))
    try:
        cur = conn.execute(
            "INSERT INTO project_members (project_id, uid, role, granted_by,"
            " granted_at_ms, revoked_at_ms, revoked_by)"
            " VALUES (?, ?, ?, 'test', ?, ?, ?)",
            (project_id, uid, role, granted_at_ms, revoked_at_ms, revoked_by),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _members(path: Path, project_id: str | None = None) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM project_members"
        params: tuple = ()
        if project_id is not None:
            sql += " WHERE project_id = ?"
            params = (project_id,)
        sql += " ORDER BY id"
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def _events(path: Path) -> list[dict]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM domain_events ORDER BY id").fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            out.append(item)
        return out
    finally:
        conn.close()


def _seed_basic_identities() -> None:
    _seed_identity(HUMAN, "human", "alice")
    _seed_identity(CANON_A, "agent", "canon-a")
    _seed_identity(CANON_B, "agent", "canon-b")
    _seed_identity(CANON_C, "agent", "canon-c")
    _seed_identity(CANON_D, "agent", "canon-d")
    _seed_identity(CANON_E, "agent", "canon-e")


# ── A · import-agents ────────────────────────────────────────────────


def test_import_agents_cli_prints_report_and_is_idempotent(
    monkeypatch, capsys, sandbox, tmp_path
):
    profiles = tmp_path / "profiles"
    (profiles / "alpha").mkdir(parents=True)
    (profiles / "alpha" / "agent.json").write_text(
        json.dumps(
            {"uid": CANON_A, "handle": "alpha-a", "display_name": "甲"}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    (profiles / "beta").mkdir(parents=True)
    (profiles / "beta" / "agent.json").write_text(
        json.dumps({"handle": "beta-b"}), encoding="utf-8"
    )
    flow_before = _db_bytes(sandbox["flow"])

    assert run_cli(
        monkeypatch, "ownership", "import-agents", "--profiles-dir", str(profiles)
    ) == 0
    out = capsys.readouterr().out
    assert "profiles    2" in out
    assert "identities  1" in out
    assert "aliases     1" in out
    assert "skipped     1" in out
    assert "beta" in out and "未注册" in out

    with IdentityStore() as store:
        assert store.get_identity(CANON_A).handle == "alpha-a"
        assert store.lookup_legacy_alias("shepherd", "alpha") == CANON_A
        ident_count = store.connection.execute(
            "SELECT COUNT(*) FROM identities"
        ).fetchone()[0]
        alias_count = store.connection.execute(
            "SELECT COUNT(*) FROM identity_legacy_aliases"
        ).fetchone()[0]
    assert (ident_count, alias_count) == (1, 1)
    assert _db_bytes(sandbox["flow"]) == flow_before  # 没动 flow.db

    # 第二次执行：幂等，不新增行
    assert run_cli(
        monkeypatch, "ownership", "import-agents", "--profiles-dir", str(profiles)
    ) == 0
    capsys.readouterr()
    with IdentityStore() as store:
        assert store.connection.execute(
            "SELECT COUNT(*) FROM identities"
        ).fetchone()[0] == 1
        assert store.connection.execute(
            "SELECT COUNT(*) FROM identity_legacy_aliases"
        ).fetchone()[0] == 1


# ── B · migrate-member-aliases ───────────────────────────────────────


def test_migrate_dry_run_reports_plan_without_writing(
    monkeypatch, capsys, sandbox
):
    _init_flow(sandbox["flow"])
    _seed_basic_identities()
    _seed_alias("old-profile", CANON_A)
    _insert_member(sandbox["flow"], "p-dry", "old-profile", "developer")
    conn = sqlite3.connect(str(sandbox["flow"]))
    conn.execute(
        "INSERT INTO pending_grants (id, project_id, subject_uid, target_role,"
        " proposed_by, state, created_at_ms) VALUES ('pg-1','p-dry','old-profile',"
        " 'owner','bot','pending',1)"
    )
    conn.commit()
    conn.close()
    flow_before = _db_bytes(sandbox["flow"])
    id_before = _db_bytes(sandbox["identity"])

    rc = run_cli(
        monkeypatch,
        "ownership", "migrate-member-aliases",
        "--by", HUMAN,
        "--flow-db", str(sandbox["flow"]),
        "--identity-db", str(sandbox["identity"]),
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "dry run" in out
    assert "plan" in out
    assert f"project=p-dry from=old-profile to={CANON_A} role=developer action=rename" in out
    assert "pending_grants" in out  # 提示存在但 0.1.4 不迁移
    assert _db_bytes(sandbox["flow"]) == flow_before
    assert _db_bytes(sandbox["identity"]) == id_before
    assert _events(sandbox["flow"]) == []
    rows = _members(sandbox["flow"], "p-dry")
    assert len(rows) == 1 and rows[0]["uid"] == "old-profile"


def test_migrate_rename_updates_uid_in_place_and_writes_event(
    monkeypatch, capsys, sandbox
):
    _init_flow(sandbox["flow"])
    _seed_basic_identities()
    _seed_alias("old-profile", CANON_A)
    member_id = _insert_member(
        sandbox["flow"], "p-rename", "old-profile", "developer"
    )

    rc = run_cli(
        monkeypatch,
        "ownership", "migrate-member-aliases", "--apply", "--by", HUMAN,
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "done" in out and "action=rename" in out
    rows = _members(sandbox["flow"], "p-rename")
    assert len(rows) == 1
    assert rows[0]["id"] == member_id  # 原地改，不新建行
    assert rows[0]["uid"] == CANON_A
    assert rows[0]["role"] == "developer"
    assert rows[0]["revoked_at_ms"] is None

    events = _events(sandbox["flow"])
    assert len(events) == 1
    ev = events[0]
    assert ev["action"] == "member.alias_migrated"
    assert ev["resource_type"] == "project"
    assert ev["resource_id"] == "p-rename"
    assert ev["project_id"] == "p-rename"
    assert ev["actor_uid"] == HUMAN
    assert ev["payload"]["subject_uid"] == CANON_A
    assert ev["payload"]["from_uid"] == "old-profile"
    assert ev["payload"]["role"] == "developer"
    assert ev["payload"]["role_before"] == "developer"
    assert ev["payload"]["role_after"] == "developer"
    assert ev["payload"]["merged"] is False


def test_migrate_merge_keeps_higher_role_revokes_alias_and_emits_events(
    monkeypatch, capsys, sandbox
):
    _init_flow(sandbox["flow"])
    _seed_basic_identities()
    _seed_alias("alias-up", CANON_A)
    _seed_alias("alias-down", CANON_B)
    _insert_member(sandbox["flow"], "p-up", CANON_A, "reporter", granted_at_ms=100)
    alias_up_id = _insert_member(
        sandbox["flow"], "p-up", "alias-up", "maintainer", granted_at_ms=200
    )
    _insert_member(sandbox["flow"], "p-down", CANON_B, "maintainer", granted_at_ms=100)
    alias_down_id = _insert_member(
        sandbox["flow"], "p-down", "alias-down", "reporter", granted_at_ms=200
    )

    rc = run_cli(
        monkeypatch, "ownership", "migrate-member-aliases", "--apply", "--by", HUMAN
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "action=merge" in out

    # p-up：alias 角色更高 ⇒ 目标行升 maintainer，再撤销 alias 行
    up = _members(sandbox["flow"], "p-up")
    canonical_up = next(r for r in up if r["uid"] == CANON_A)
    alias_up = next(r for r in up if r["id"] == alias_up_id)
    assert canonical_up["role"] == "maintainer"
    assert alias_up["uid"] == "alias-up"
    assert alias_up["revoked_at_ms"] is not None
    assert alias_up["revoked_by"] == HUMAN
    assert sum(1 for r in up if r["revoked_at_ms"] is None) == 1

    # p-down：alias 角色不高 ⇒ 仅撤销 alias 行，目标角色不动
    down = _members(sandbox["flow"], "p-down")
    canonical_down = next(r for r in down if r["uid"] == CANON_B)
    alias_down = next(r for r in down if r["id"] == alias_down_id)
    assert canonical_down["role"] == "maintainer"
    assert alias_down["revoked_at_ms"] is not None
    assert alias_down["revoked_by"] == HUMAN

    events = _events(sandbox["flow"])
    up_events = [e for e in events if e["resource_id"] == "p-up"]
    actions = [e["action"] for e in up_events]
    assert actions == ["member.alias_migrated", "member.role_changed"]
    migrated = up_events[0]["payload"]
    assert migrated["subject_uid"] == CANON_A
    assert migrated["from_uid"] == "alias-up"
    assert migrated["role"] == "maintainer"
    assert migrated["role_before"] == "reporter"
    assert migrated["role_after"] == "maintainer"
    assert migrated["merged"] is True
    changed = up_events[1]["payload"]
    assert changed["subject_uid"] == CANON_A
    assert changed["from_role"] == "reporter"
    assert changed["to_role"] == "maintainer"

    down_events = [e for e in events if e["resource_id"] == "p-down"]
    assert [e["action"] for e in down_events] == ["member.alias_migrated"]
    down_payload = down_events[0]["payload"]
    assert down_payload["merged"] is True
    assert down_payload["role_before"] == "maintainer"
    assert down_payload["role_after"] == "maintainer"


def test_migrate_owner_alias_promotes_target_before_revoking_alias(
    monkeypatch, capsys, sandbox
):
    _init_flow(sandbox["flow"])
    _seed_basic_identities()
    _seed_alias("owner-alias", CANON_C)
    _seed_alias("solo-owner", CANON_D)
    _insert_member(sandbox["flow"], "p-owner", CANON_C, "developer")
    alias_owner_id = _insert_member(
        sandbox["flow"], "p-owner", "owner-alias", "owner", granted_at_ms=200
    )
    _insert_member(sandbox["flow"], "p-solo", "solo-owner", "owner")

    assert run_cli(
        monkeypatch, "ownership", "migrate-member-aliases", "--apply", "--by", HUMAN
    ) == 0
    capsys.readouterr()

    owner_rows = _members(sandbox["flow"], "p-owner")
    canonical = next(r for r in owner_rows if r["uid"] == CANON_C)
    alias = next(r for r in owner_rows if r["id"] == alias_owner_id)
    assert canonical["role"] == "owner"
    assert canonical["revoked_at_ms"] is None
    assert alias["revoked_at_ms"] is not None
    assert sum(
        1 for r in owner_rows if r["role"] == "owner" and r["revoked_at_ms"] is None
    ) == 1

    solo_rows = _members(sandbox["flow"], "p-solo")
    assert len(solo_rows) == 1
    assert solo_rows[0]["uid"] == CANON_D and solo_rows[0]["role"] == "owner"


def test_migrate_skips_already_identity_cli_ambiguous_and_unresolved(
    monkeypatch, capsys, sandbox
):
    _init_flow(sandbox["flow"])
    _seed_basic_identities()
    # ambiguous：同一个 profile 名在两个 framework 下指向不同 uid
    _seed_alias("ambig", CANON_A, framework="shepherd")
    _seed_alias("ambig", CANON_B, framework="flute")
    _seed_alias("old-ok", CANON_C)
    _insert_member(sandbox["flow"], "p-skip", CANON_D, "reporter")  # already identity
    _insert_member(sandbox["flow"], "p-skip", "cli:ubuntu", "owner")
    _insert_member(sandbox["flow"], "p-skip", "ambig", "maintainer")
    _insert_member(sandbox["flow"], "p-skip", "unknown-profile", "developer")
    _insert_member(
        sandbox["flow"], "p-skip", "revoked-profile", "owner", revoked_at_ms=5
    )

    assert run_cli(
        monkeypatch, "ownership", "migrate-member-aliases", "--apply", "--by", HUMAN
    ) == 0
    out = capsys.readouterr().out

    assert "already_identity: 1" in out
    assert "cli_uid: 1" in out
    assert "ambiguous: 1" in out
    assert "unresolved: 1" in out
    rows = _members(sandbox["flow"], "p-skip")
    uids = {r["uid"] for r in rows}
    assert uids == {
        CANON_D,
        "cli:ubuntu",
        "ambig",
        "unknown-profile",
        "revoked-profile",
    }
    # revoked 行和所有跳过行都不动、也没有事件
    assert _events(sandbox["flow"]) == []


@pytest.mark.parametrize("actor", [HUMAN_DISABLED, HUMAN_AGENT, "PERSN99999999999"])
def test_migrate_apply_rejects_non_active_human_by(
    monkeypatch, capsys, sandbox, actor
):
    _init_flow(sandbox["flow"])
    _seed_identity(HUMAN_DISABLED, "human", "disabled-h", status="disabled")
    _seed_identity(HUMAN_AGENT, "agent", "agent-actor")
    _seed_identity(CANON_A, "agent", "canon-a")
    _seed_alias("old-profile", CANON_A)
    _insert_member(sandbox["flow"], "p-deny", "old-profile", "developer")
    before = _db_bytes(sandbox["flow"])

    rc = run_cli(
        monkeypatch, "ownership", "migrate-member-aliases", "--apply", "--by", actor
    )
    err = capsys.readouterr().err

    assert rc != 0
    assert "active human" in err
    assert "Traceback" not in err
    assert _db_bytes(sandbox["flow"]) == before


def test_migrate_second_apply_is_idempotent(monkeypatch, capsys, sandbox):
    _init_flow(sandbox["flow"])
    _seed_basic_identities()
    _seed_alias("old-rename", CANON_A)
    _seed_alias("old-merge", CANON_B)
    _insert_member(sandbox["flow"], "p-idem", "old-rename", "developer")
    _insert_member(sandbox["flow"], "p-idem", CANON_B, "reporter")
    _insert_member(sandbox["flow"], "p-idem", "old-merge", "owner")

    assert run_cli(
        monkeypatch, "ownership", "migrate-member-aliases", "--apply", "--by", HUMAN
    ) == 0
    capsys.readouterr()
    members_after = [tuple(r) for r in _members(sandbox["flow"])]
    events_after = len(_events(sandbox["flow"]))

    assert run_cli(
        monkeypatch, "ownership", "migrate-member-aliases", "--apply", "--by", HUMAN
    ) == 0
    out = capsys.readouterr().out

    assert "done         0" in out
    assert "没有需要迁移" in out
    assert [tuple(r) for r in _members(sandbox["flow"])] == members_after
    assert len(_events(sandbox["flow"])) == events_after
