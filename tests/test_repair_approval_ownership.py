"""旧审批归属清点与修复（#405 · M4）· repair-approval-ownership tests.

真源：``docs/design/approval-identity.md`` §七（§7.8 测试 fixture）。

覆盖 · Coverage
---------------
- ``inventory`` 两库只读（hash 不变、绝不建库 / 建表），列出 links / suspicious /
  approval rows / projects / members / pending_grants / domain_events / agent_ownership；
- dry-run 只读（两库 hash 不变）、给出 ``would_apply`` / ``skipped`` / ``ambiguous`` / warnings；
- apply：rename（p1）、merge（p4：B 已是成员 → 先提 owner 再撤 A）、approval_unmatched 警告不阻止（p9）；
- skip / ambiguous 不修：not_approval_minted / pending_grant_on_alias /
  multiple_owner_aliases / canonical_not_active_human / link_revoked；
- 幂等：第二次跑 0 候选、0 applied；
- 强制备份（SQLite Backup API，含 report.json + 备份内容为改前状态）、备份失败中止不写；
- 事件：ownership.decider_repaired 每项目一条 + merge 的 member.role_changed；
- 无关行零改动（approval_requests / domain_events 老行 / revoked 行 / pending_grants /
  project_paths / identity.db / agent_ownership）；
- CLI：默认 dry-run 无需证明；--apply 缺 --reason exit 2；证明不出 exit 3；proven admin 成功。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from shepherd import identity_store
from shepherd.approval.identity_repair import (
    RepairError,
    inventory,
    repair_approval_ownership,
)
from shepherd.flow import db as flow_db

ADMIN = "ADMNXA0000000001"
ALIAS_A = "CHATA00000000001"
CANON_B = "CANBNB0000000001"
ALIAS_C = "CHATC00000000001"
CANON_D = "CANBND0000000001"
ALIAS_E = "CHATE00000000001"
INACTIVE_X = "CANBNX0000000001"
ALIAS_G = "CHATG00000000001"
ALIAS_R = "CHATR00000000001"
OTHER = "PERSN00000000001"
AGENT1 = "AGENTA0000000001"

OPERATOR = {
    "operator_uid": ADMIN,
    "operator_profile": "default",
    "operator_proven": True,
    "operator_proof": "test proof",
}


# ══════════════════════════════════════════════════════════════════
#  夹具 · Fixture（§7.8）
# ══════════════════════════════════════════════════════════════════


def _make_identity_db(path: Path) -> None:
    store = identity_store.IdentityStore(str(path))
    try:
        store.create_identity("human", uid=ADMIN, handle="admin", display_name="管理员")
        # A：聊天侧 alias，无显示名；app + tenant 绑定的 channel 都不含 ':'
        store.create_identity("human", uid=ALIAS_A, handle="chat-a", display_name="")
        store.bind("feishu", "open_id", "ou_aaaa0000000001", ALIAS_A, scope="app")
        store.bind("feishu", "union_id", "on_aaaa0000000001", ALIAS_A, scope="tenant")
        # B：IdP 登录侧 canonical，有显示名 + 登录侧绑定（channel 含 ':'）
        store.create_identity("human", uid=CANON_B, handle="canon-b", display_name="示例名")
        store.bind("workbench:acme", "user_id", "sub-b", CANON_B, scope="tenant")
        store.create_identity("human", uid=ALIAS_G, handle="chat-g", display_name="")
        store.create_identity("human", uid=ALIAS_C, handle="chat-c", display_name="")
        store.create_identity("human", uid=CANON_D, handle="canon-d", display_name="规范D")
        store.bind("workbench:acme", "user_id", "sub-d", CANON_D, scope="tenant")
        store.create_identity("human", uid=ALIAS_E, handle="chat-e", display_name="")
        store.create_identity(
            "human", uid=INACTIVE_X, handle="inactive-x", display_name="停用", status="disabled"
        )
        store.create_identity("human", uid=ALIAS_R, handle="chat-r", display_name="")
        store.create_identity("human", uid=OTHER, handle="other", display_name="别人")
    finally:
        store.close()

    conn = sqlite3.connect(str(path))
    try:
        conn.executemany(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at,"
            " revoked_at, revoked_by, revoked_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("lnk-a", ALIAS_A, CANON_B, "active", ADMIN, "default", "link a",
                 "2026-12-01", "2026-12-01", "", "", ""),
                ("lnk-g", ALIAS_G, CANON_B, "active", ADMIN, "default", "link g",
                 "2026-12-01", "2026-12-01", "", "", ""),
                ("lnk-c", ALIAS_C, CANON_D, "active", ADMIN, "default", "link c",
                 "2026-12-01", "2026-12-01", "", "", ""),
                ("lnk-e", ALIAS_E, INACTIVE_X, "active", ADMIN, "default", "link e",
                 "2026-12-01", "2026-12-01", "", "", ""),
                ("lnk-r", ALIAS_R, CANON_B, "revoked", ADMIN, "default", "link r",
                 "2026-12-01", "2026-12-02", "2026-12-02", ADMIN, "mistake"),
            ],
        )
        conn.execute(
            "INSERT INTO agent_ownership (agent_uid, owner_uid, status, revision,"
            " created_at, confirmed_at, revoked_at, updated_at)"
            " VALUES (?, ?, 'active', 1, '2026-12-01', '2026-12-01', '', '2026-12-01')",
            (AGENT1, ALIAS_A),
        )
        conn.commit()
    finally:
        conn.close()


def _make_flow_db(path: Path) -> None:
    flow_db.ensure_schema(str(path))
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executemany(
            "INSERT INTO projects (id, name, project_key, created_by) VALUES (?, ?, ?, ?)",
            [
                ("p1", "p1", "P1", ALIAS_A),
                ("p2", "p2", "P2", ALIAS_A),
                ("p3", "p3", "P3", OTHER),
                ("p4", "p4", "P4", ALIAS_A),
                ("p5", "p5", "P5", ALIAS_A),
                ("p6", "p6", "P6", ALIAS_A),
                ("p7", "p7", "P7", ALIAS_R),
                ("p8", "p8", "P8", ALIAS_E),
                ("p9", "p9", "P9", ALIAS_A),
                ("p10", "p10", "P10", OTHER),
            ],
        )
        conn.executemany(
            "INSERT INTO project_members (project_id, uid, role, granted_by,"
            " granted_at_ms, revoked_at_ms, revoked_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("p1", ALIAS_A, "owner", ALIAS_A, 1001, None, ""),
                ("p1", ALIAS_G, "developer", ALIAS_A, 1002, None, ""),
                ("p1", ALIAS_A, "developer", ALIAS_A, 1003, 900, "legacy"),
                ("p2", OTHER, "owner", ALIAS_A, 1004, None, ""),
                ("p3", ALIAS_A, "owner", OTHER, 1005, None, ""),
                ("p4", ALIAS_A, "owner", ALIAS_A, 1006, None, ""),
                ("p4", CANON_B, "developer", ALIAS_A, 1007, None, ""),
                ("p5", ALIAS_A, "owner", ALIAS_A, 1008, None, ""),
                ("p6", ALIAS_A, "owner", ALIAS_A, 1009, None, ""),
                ("p6", ALIAS_C, "owner", ALIAS_C, 1010, None, ""),
                ("p7", ALIAS_R, "owner", ALIAS_R, 1011, None, ""),
                ("p8", ALIAS_E, "owner", ALIAS_E, 1012, None, ""),
                ("p9", ALIAS_A, "owner", ALIAS_A, 1013, None, ""),
                ("p10", OTHER, "owner", OTHER, 1014, None, ""),
            ],
        )
        conn.execute(
            "INSERT INTO pending_grants (id, project_id, subject_uid, target_role,"
            " proposed_by, reason, state, created_at_ms)"
            " VALUES ('pg-p5', 'p5', ?, 'owner', 'agent:x', 'pending grant', 'pending', 1015)",
            (ALIAS_A,),
        )
        conn.executemany(
            "INSERT INTO approval_requests (id, action, target, risk_level, requester,"
            " chat_id, status, decision, decided_by, decided_by_name, context,"
            " created_at, resolved_at, decided_by_uid)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("apv-p1", "project.create", "Project p1", "P0", "agent:x", "chat1",
                 "approved", "approve", "ou_aaaa0000000001", "旧名",
                 json.dumps({"name": "p1", "project_key": "P1"}, ensure_ascii=False),
                 "2026-12-01 10:00:00", "2026-12-01 10:01:00", ""),
                ("apv-p4", "project.create", "Project p4", "P0", "agent:x", "chat1",
                 "approved", "approve", "ou_aaaa0000000001", "旧名",
                 json.dumps({"name": "p4", "project_key": "P4"}, ensure_ascii=False),
                 "2026-12-02 10:00:00", "2026-12-02 10:01:00", ""),
            ],
        )
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role)"
            " VALUES ('p1', 'flow', '/tmp/shepherd-p1', 'primary')"
        )
        conn.execute(
            "INSERT INTO domain_events (occurred_at_ms, actor_uid, action,"
            " resource_type, resource_id, project_id, payload_json)"
            " VALUES (500, ?, 'issue.created', 'issue', 'issue-old', 'p1', '{}')",
            (ALIAS_A,),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    data = tmp_path / "data"
    home.mkdir()
    data.mkdir()
    flow_path = data / "flow.db"
    identity_path = data / "identity.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_path))
    _make_identity_db(identity_path)
    _make_flow_db(flow_path)
    return {
        "home": home,
        "flow": flow_path,
        "identity": identity_path,
        "backup_root": home / "backups",
    }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _flow_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _project_rows(conn: sqlite3.Connection, project_id: str) -> tuple[list[tuple], list[tuple]]:
    project = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, name, project_key, description, created_by FROM projects WHERE id = ?",
            (project_id,),
        )
    ]
    members = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, project_id, uid, role, granted_by, granted_at_ms,"
            " revoked_at_ms, revoked_by FROM project_members"
            " WHERE project_id = ? ORDER BY id",
            (project_id,),
        )
    ]
    return project, members


def _table_rows(conn: sqlite3.Connection, table: str, order_by: str) -> list[tuple]:
    return [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order_by}")]


def _run_cli(monkeypatch, *argv: str):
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
):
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


def _apply(world, **kwargs):
    params = {
        "apply": True,
        "reason": "修复旧审批归属",
        "operator": OPERATOR,
        "flow_db_path": str(world["flow"]),
        "identity_db_path": str(world["identity"]),
    }
    params.update(kwargs)
    return repair_approval_ownership(**params)


# ══════════════════════════════════════════════════════════════════
#  1 · inventory 只读清点
# ══════════════════════════════════════════════════════════════════


def test_inventory_is_read_only_and_lists_findings(world):
    flow_hash = _sha(world["flow"])
    identity_hash = _sha(world["identity"])

    inv = inventory(str(world["flow"]), str(world["identity"]))

    assert _sha(world["flow"]) == flow_hash
    assert _sha(world["identity"]) == identity_hash
    assert not world["backup_root"].exists()
    assert inv["flow_db_exists"] is True and inv["identity_db_exists"] is True

    assert len(inv["identity_links"]) == 5
    assert {item["link_id"] for item in inv["candidate_links"]} == {
        "lnk-a", "lnk-g", "lnk-c"
    }
    invalid = [item for item in inv["identity_links"] if not item["canonical_valid"]]
    assert [item["link_id"] for item in invalid] == ["lnk-e"]
    assert invalid[0]["canonical_detail"] == "not_active"

    suspicious = inv["suspicious_identities"]
    nameless_uids = {item["uid"] for item in suspicious["nameless_active_humans"]}
    assert {ALIAS_A, ALIAS_G, ALIAS_C, ALIAS_E, ALIAS_R} <= nameless_uids
    assert CANON_B not in nameless_uids
    named_uids = {item["uid"] for item in suspicious["named_login_candidates"]}
    assert {CANON_B, CANON_D} <= named_uids
    assert ADMIN not in named_uids  # 无登录侧绑定

    assert {row["id"] for row in inv["approval_rows"]} == {"apv-p1", "apv-p4"}
    assert all(row["decided_by_uid"] == "" for row in inv["approval_rows"])

    assert inv["projects"]["total"] == 10
    created_by_alias = {p["id"] for p in inv["projects"]["created_by_alias"]}
    assert {"p1", "p2", "p4", "p5", "p6", "p7", "p8", "p9"} <= created_by_alias
    assert "p3" not in created_by_alias and "p10" not in created_by_alias

    members = inv["project_members"]
    assert members["alias_active_by_role"]["owner"] == 9
    assert members["alias_active_by_role"]["developer"] == 1
    assert members["active_total"] == 13

    assert inv["pending_grants"]["pending_total"] == 1
    assert [g["id"] for g in inv["pending_grants"]["pending_on_alias"]] == ["pg-p5"]
    assert inv["domain_events"]["actor_alias_count"] == 1
    assert inv["agent_ownership"]["owner_alias_rows"] == [
        {"agent_uid": AGENT1, "owner_uid": ALIAS_A, "status": "active"}
    ]


# ══════════════════════════════════════════════════════════════════
#  2 · dry-run 计划与零写入
# ══════════════════════════════════════════════════════════════════


def test_dry_run_reports_plan_and_writes_nothing(world):
    flow_hash = _sha(world["flow"])
    identity_hash = _sha(world["identity"])

    report = repair_approval_ownership(
        flow_db_path=str(world["flow"]), identity_db_path=str(world["identity"])
    )

    assert _sha(world["flow"]) == flow_hash
    assert _sha(world["identity"]) == identity_hash
    assert not world["backup_root"].exists()
    assert report["mode"] == "dry-run" and report["dry_run"] is True
    assert report["applied"] == [] and report["backup_dir"] == ""
    assert report["reason"] == "" and report["operator"] is None

    would = {item["project_id"]: item for item in report["would_apply"]}
    assert set(would) == {"p1", "p4", "p9"}
    assert would["p1"]["action"] == "rename"
    assert would["p1"]["approval_id"] == "apv-p1"
    assert would["p1"]["before"]["created_by"] == ALIAS_A
    assert would["p1"]["after"]["created_by"] == CANON_B
    assert would["p1"]["warnings"] == []
    assert would["p4"]["action"] == "merge"
    assert would["p4"]["approval_id"] == "apv-p4"
    assert would["p4"]["after"]["alias_role"] == ""
    assert would["p4"]["after"]["canonical_role"] == "owner"
    assert would["p9"]["action"] == "rename"
    assert would["p9"]["approval_id"] == ""
    assert would["p9"]["warnings"] == ["approval_unmatched"]

    reasons = {item["project_id"]: item["reason"] for item in report["skipped"]}
    assert reasons == {
        "p2": "not_approval_minted",
        "p5": "pending_grant_on_alias",
        "p6": "multiple_owner_aliases",
        "p7": "link_revoked",
        "p8": "canonical_not_active_human",
    }
    assert {item["project_id"] for item in report["ambiguous"]} == set(reasons)
    assert {item["project_id"] for item in report["warnings"]} == {"p9"}

    counts = report["counts"]
    assert counts["would_apply"] == 3 and counts["applied"] == 0
    assert counts["renamed"] == 2 and counts["merged"] == 1
    assert counts["skipped"] == 5 and counts["ambiguous"] == 5
    assert counts["warnings"] == 1
    assert counts["links_total"] == 5 and counts["active_links"] == 4
    assert counts["candidate_links"] == 3
    assert counts["projects_total"] == 10


def test_dry_run_never_creates_databases(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    flow_path = tmp_path / "missing" / "flow.db"
    identity_path = tmp_path / "missing" / "identity.db"
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_path))

    report = repair_approval_ownership(
        flow_db_path=str(flow_path), identity_db_path=str(identity_path)
    )
    assert report["would_apply"] == [] and report["skipped"] == []
    assert report["inventory"]["flow_db_exists"] is False
    assert report["inventory"]["identity_db_exists"] is False
    assert not flow_path.exists() and not identity_path.exists()

    inv = inventory(str(flow_path), str(identity_path))
    assert inv["identity_links"] == [] and inv["projects"]["total"] == 0
    assert not flow_path.exists() and not identity_path.exists()
    assert not (flow_path.parent).exists()


# ══════════════════════════════════════════════════════════════════
#  3 · apply · rename / merge / 审计 / 备份 / 无关行
# ══════════════════════════════════════════════════════════════════


def test_apply_renames_merges_audits_and_backs_up(world):
    conn = _flow_conn(world["flow"])
    untouched_ids = ["p2", "p3", "p5", "p6", "p7", "p8", "p10"]
    untouched_before = {pid: _project_rows(conn, pid) for pid in untouched_ids}
    approvals_before = _table_rows(conn, "approval_requests", "id")
    paths_before = _table_rows(conn, "project_paths", "id")
    grants_before = _table_rows(conn, "pending_grants", "id")
    old_events_before = _table_rows(conn, "domain_events", "id")
    old_max_event = int(
        conn.execute("SELECT MAX(id) FROM domain_events").fetchone()[0]
    )
    conn.close()
    identity_hash_before = _sha(world["identity"])

    report = _apply(world)

    assert report["mode"] == "apply" and report["dry_run"] is False
    assert report["would_apply"] == []
    assert report["counts"]["applied"] == 3
    assert report["counts"]["renamed"] == 2 and report["counts"]["merged"] == 1
    assert report["reason"] == "修复旧审批归属"
    assert report["operator"]["operator_uid"] == ADMIN
    applied = {item["project_id"]: item for item in report["applied"]}
    assert set(applied) == {"p1", "p4", "p9"}
    assert applied["p1"]["action"] == "rename"
    assert applied["p4"]["action"] == "merge"
    assert applied["p9"]["warnings"] == ["approval_unmatched"]
    assert {item["reason"] for item in report["skipped"]} == {
        "not_approval_minted",
        "pending_grant_on_alias",
        "multiple_owner_aliases",
        "link_revoked",
        "canonical_not_active_human",
    }

    conn = _flow_conn(world["flow"])
    try:
        # ── p1 rename：A→B，保留 role / granted_by / granted_at_ms；revoked 行不动 ──
        assert conn.execute("SELECT created_by FROM projects WHERE id='p1'").fetchone()[0] == CANON_B
        p1_active = [
            tuple(row)
            for row in conn.execute(
                "SELECT uid, role, granted_by, granted_at_ms FROM project_members"
                " WHERE project_id='p1' AND revoked_at_ms IS NULL ORDER BY uid"
            )
        ]
        assert (CANON_B, "owner", ALIAS_A, 1001) in p1_active
        assert (ALIAS_G, "developer", ALIAS_A, 1002) in p1_active
        assert len(p1_active) == 2
        p1_revoked = [
            tuple(row)
            for row in conn.execute(
                "SELECT uid, role, revoked_at_ms, revoked_by FROM project_members"
                " WHERE project_id='p1' AND revoked_at_ms IS NOT NULL"
            )
        ]
        assert p1_revoked == [(ALIAS_A, "developer", 900, "legacy")]

        # ── p4 merge：B 先提 owner，再撤 A ──
        assert conn.execute("SELECT created_by FROM projects WHERE id='p4'").fetchone()[0] == CANON_B
        p4_active = [
            tuple(row)
            for row in conn.execute(
                "SELECT uid, role, granted_by FROM project_members"
                " WHERE project_id='p4' AND revoked_at_ms IS NULL"
            )
        ]
        assert p4_active == [(CANON_B, "owner", ADMIN)]
        p4_revoked = conn.execute(
            "SELECT revoked_at_ms, revoked_by, role FROM project_members"
            " WHERE project_id='p4' AND uid=? AND revoked_at_ms IS NOT NULL",
            (ALIAS_A,),
        ).fetchone()
        assert p4_revoked is not None
        assert p4_revoked["revoked_by"] == f"repair:{ADMIN}"
        assert p4_revoked["revoked_at_ms"] > 0
        assert p4_revoked["role"] == "owner"

        # ── p9 rename（approval_unmatched 仅警告，不阻止）──
        assert conn.execute("SELECT created_by FROM projects WHERE id='p9'").fetchone()[0] == CANON_B
        assert conn.execute(
            "SELECT uid, role FROM project_members"
            " WHERE project_id='p9' AND revoked_at_ms IS NULL"
        ).fetchone()[:] == (CANON_B, "owner")

        # ── 无关项目零改动 ──
        for pid in untouched_ids:
            assert _project_rows(conn, pid) == untouched_before[pid]

        # ── 不改的表 ──
        assert _table_rows(conn, "approval_requests", "id") == approvals_before
        assert _table_rows(conn, "project_paths", "id") == paths_before
        assert _table_rows(conn, "pending_grants", "id") == grants_before

        # ── domain_events：老行不动；新行 = 3 × ownership.decider_repaired + 1 role_changed ──
        old_events_after = [
            tuple(row)
            for row in conn.execute(
                "SELECT * FROM domain_events WHERE id <= ? ORDER BY id", (old_max_event,)
            )
        ]
        assert old_events_after == old_events_before
        new_events = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM domain_events WHERE id > ? ORDER BY id", (old_max_event,)
            )
        ]
        actions = [event["action"] for event in new_events]
        assert actions.count("ownership.decider_repaired") == 3
        assert actions.count("member.role_changed") == 1
        assert set(actions) == {"ownership.decider_repaired", "member.role_changed"}

        repaired = [e for e in new_events if e["action"] == "ownership.decider_repaired"]
        by_pid = {event["project_id"]: event for event in repaired}
        for event in repaired:
            assert event["actor_uid"] == ADMIN
            assert event["resource_type"] == "project"
            assert event["resource_id"] == event["project_id"]
            assert event["occurred_at_ms"] > 0
            payload = json.loads(event["payload_json"])
            assert payload["reason"] == "修复旧审批归属"
            assert payload["alias_uid"] == ALIAS_A
            assert payload["canonical_uid"] == CANON_B
            assert payload["link_id"] == "lnk-a"
            assert payload["action"] in ("rename", "merge")
            assert payload["before"]["created_by"] == ALIAS_A
            assert payload["after"]["created_by"] == CANON_B
        assert json.loads(by_pid["p1"]["payload_json"])["approval_id"] == "apv-p1"
        assert json.loads(by_pid["p1"]["payload_json"])["action"] == "rename"
        assert json.loads(by_pid["p4"]["payload_json"])["approval_id"] == "apv-p4"
        assert json.loads(by_pid["p4"]["payload_json"])["action"] == "merge"
        assert json.loads(by_pid["p9"]["payload_json"])["approval_id"] == ""

        role_event = next(e for e in new_events if e["action"] == "member.role_changed")
        assert role_event["project_id"] == "p4"
        assert role_event["actor_uid"] == ADMIN
        assert role_event["resource_type"] == "project"
        assert json.loads(role_event["payload_json"]) == {
            "subject_uid": CANON_B,
            "uid": CANON_B,
            "from_role": "developer",
            "to_role": "owner",
            "granted_by": ADMIN,
        }
    finally:
        conn.close()

    # identity.db 只被备份读取：文件 hash 不变；agent_ownership 不动
    assert _sha(world["identity"]) == identity_hash_before
    iconn = sqlite3.connect(str(world["identity"]))
    try:
        assert iconn.execute(
            "SELECT owner_uid FROM agent_ownership WHERE agent_uid = ?", (AGENT1,)
        ).fetchone()[0] == ALIAS_A
        assert iconn.execute(
            "SELECT status FROM identity_links WHERE link_id = 'lnk-a'"
        ).fetchone()[0] == "active"
    finally:
        iconn.close()

    # ── 备份目录：flow.db / identity.db / report.json（备份是改前状态）──
    backup_dir = Path(report["backup_dir"])
    assert backup_dir.is_dir()
    assert backup_dir.name.startswith("repair-approval-identity-")
    assert backup_dir.parent == world["backup_root"]
    for name in ("flow.db", "identity.db", "report.json"):
        assert (backup_dir / name).is_file()
    bconn = sqlite3.connect(str(backup_dir / "flow.db"))
    try:
        assert bconn.execute(
            "SELECT created_by FROM projects WHERE id = 'p1'"
        ).fetchone()[0] == ALIAS_A
        assert bconn.execute(
            "SELECT COUNT(*) FROM project_members WHERE project_id = 'p4'"
            " AND uid = ? AND role = 'owner' AND revoked_at_ms IS NULL",
            (ALIAS_A,),
        ).fetchone()[0] == 1
        assert bconn.execute(
            "SELECT COUNT(*) FROM domain_events WHERE action = 'ownership.decider_repaired'"
        ).fetchone()[0] == 0
    finally:
        bconn.close()
    bconn = sqlite3.connect(str(backup_dir / "identity.db"))
    try:
        assert bconn.execute(
            "SELECT COUNT(*) FROM identity_links WHERE status = 'active'"
        ).fetchone()[0] == 4
        assert bconn.execute(
            "SELECT owner_uid FROM agent_ownership WHERE agent_uid = ?", (AGENT1,)
        ).fetchone()[0] == ALIAS_A
    finally:
        bconn.close()
    saved = json.loads((backup_dir / "report.json").read_text(encoding="utf-8"))
    assert saved["counts"]["applied"] == 3
    assert saved["backup_dir"] == str(backup_dir)
    p1_saved = next(item for item in saved["applied"] if item["project_id"] == "p1")
    assert p1_saved["before"]["created_by"] == ALIAS_A
    assert p1_saved["after"]["created_by"] == CANON_B


# ══════════════════════════════════════════════════════════════════
#  4 · 幂等 / 过滤 / 护栏 / 备份失败
# ══════════════════════════════════════════════════════════════════


def test_second_run_has_zero_candidates_and_zero_writes(world):
    first = _apply(world)
    assert len(first["applied"]) == 3

    conn = _flow_conn(world["flow"])
    try:
        state_after_first = {
            pid: _project_rows(conn, pid) for pid in ("p1", "p4", "p9")
        }
        events_after_first = int(
            conn.execute("SELECT COUNT(*) FROM domain_events").fetchone()[0]
        )
    finally:
        conn.close()

    dry = repair_approval_ownership(
        flow_db_path=str(world["flow"]), identity_db_path=str(world["identity"])
    )
    assert dry["would_apply"] == []
    assert dry["counts"]["would_apply"] == 0

    second = _apply(world)
    assert second["applied"] == []
    assert second["counts"]["applied"] == 0
    assert second["counts"]["planned"] == 0

    conn = _flow_conn(world["flow"])
    try:
        for pid in ("p1", "p4", "p9"):
            assert _project_rows(conn, pid) == state_after_first[pid]
        assert int(
            conn.execute("SELECT COUNT(*) FROM domain_events").fetchone()[0]
        ) == events_after_first
    finally:
        conn.close()


def test_alias_filter_limits_scope_and_rejects_bad_uid(world):
    report = repair_approval_ownership(
        alias_uid=ALIAS_A,
        flow_db_path=str(world["flow"]),
        identity_db_path=str(world["identity"]),
    )
    assert {item["project_id"] for item in report["would_apply"]} == {"p1", "p4", "p9"}
    for item in report["would_apply"] + report["skipped"] + report["warnings"]:
        assert item["alias_uid"] == ALIAS_A
    assert "p7" not in {item["project_id"] for item in report["skipped"]}
    assert "p8" not in {item["project_id"] for item in report["skipped"]}

    # C→D 链接没有 created_by=C 的项目 ⇒ 无候选、无发现
    report_c = repair_approval_ownership(
        alias_uid=ALIAS_C,
        flow_db_path=str(world["flow"]),
        identity_db_path=str(world["identity"]),
    )
    assert report_c["would_apply"] == [] and report_c["skipped"] == []

    with pytest.raises(RepairError) as exc:
        repair_approval_ownership(
            alias_uid="not-a-uid",
            flow_db_path=str(world["flow"]),
            identity_db_path=str(world["identity"]),
        )
    assert exc.value.code == "invalid_alias_uid"
    assert exc.value.exit_code == 2


def test_owner_guard_rolls_back_project_without_half_write(world, monkeypatch):
    """护栏不满足 ⇒ 该项目 skip（owner_guard），savepoint 回滚：不留半截。"""
    from shepherd.approval import identity_repair as mod

    real_evaluate = mod._evaluate
    real_owners = mod._active_owner_uids
    armed = {"on": False}

    def evaluate_then_arm(*args, **kwargs):
        result = real_evaluate(*args, **kwargs)
        armed["on"] = True
        return result

    def owners(conn, project_id):
        if armed["on"]:
            return []
        return real_owners(conn, project_id)

    monkeypatch.setattr(mod, "_evaluate", evaluate_then_arm)
    monkeypatch.setattr(mod, "_active_owner_uids", owners)

    report = _apply(world)

    assert report["applied"] == []
    assert report["counts"]["applied"] == 0
    guard_skipped = [
        item for item in report["skipped"] if item["reason"] == "owner_guard"
    ]
    assert {item["project_id"] for item in guard_skipped} == {"p1", "p4", "p9"}

    conn = _flow_conn(world["flow"])
    try:
        # p1 / p9 仍归 A；p4 的 B 仍 developer、A 仍 active owner
        assert conn.execute("SELECT created_by FROM projects WHERE id='p1'").fetchone()[0] == ALIAS_A
        assert conn.execute("SELECT created_by FROM projects WHERE id='p4'").fetchone()[0] == ALIAS_A
        assert conn.execute("SELECT created_by FROM projects WHERE id='p9'").fetchone()[0] == ALIAS_A
        p4_members = [
            tuple(row)
            for row in conn.execute(
                "SELECT uid, role FROM project_members WHERE project_id='p4'"
                " AND revoked_at_ms IS NULL ORDER BY uid"
            )
        ]
        assert (ALIAS_A, "owner") in p4_members
        assert (CANON_B, "developer") in p4_members
        assert conn.execute(
            "SELECT COUNT(*) FROM domain_events"
            " WHERE action IN ('ownership.decider_repaired', 'member.role_changed')"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_apply_backup_failure_aborts_without_writes(world, tmp_path):
    flow_hash = _sha(world["flow"])
    missing_identity = tmp_path / "missing-identity.db"

    with pytest.raises(RepairError) as exc:
        repair_approval_ownership(
            apply=True,
            reason="修复旧审批归属",
            operator=OPERATOR,
            flow_db_path=str(world["flow"]),
            identity_db_path=str(missing_identity),
        )
    assert exc.value.code == "backup_failed"
    assert exc.value.exit_code == 1
    assert _sha(world["flow"]) == flow_hash
    assert not any(world["backup_root"].glob("repair-approval-identity-*"))


def test_apply_requires_reason_and_proven_operator(world):
    flow_hash = _sha(world["flow"])

    with pytest.raises(RepairError) as exc:
        _apply(world, reason="   ")
    assert exc.value.code == "reason_required"
    assert exc.value.exit_code == 2

    with pytest.raises(RepairError) as exc:
        _apply(world, operator=None)
    assert exc.value.code == "operator_identity_unresolved"
    assert exc.value.exit_code == 3

    with pytest.raises(RepairError) as exc:
        _apply(world, operator={**OPERATOR, "operator_proven": False})
    assert exc.value.exit_code == 3

    assert _sha(world["flow"]) == flow_hash
    assert not any(world["backup_root"].glob("repair-approval-identity-*"))


# ══════════════════════════════════════════════════════════════════
#  5 · CLI
# ══════════════════════════════════════════════════════════════════


def test_cli_dry_run_json_needs_no_proof(world, monkeypatch, capsys):
    flow_hash = _sha(world["flow"])

    rc = _run_cli(monkeypatch, "identity", "repair-approval-ownership", "--json")
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "dry-run" and payload["dry_run"] is True
    assert {item["project_id"] for item in payload["would_apply"]} == {"p1", "p4", "p9"}
    assert payload["applied"] == []
    assert _sha(world["flow"]) == flow_hash
    assert not world["backup_root"].exists()

    # 人读摘要
    rc = _run_cli(monkeypatch, "identity", "repair-approval-ownership")
    assert rc == 0
    out = capsys.readouterr().out
    assert "mode=dry-run" in out
    assert "would_apply: project=p1 action=rename" in out
    assert "skipped: project=p7 reason=link_revoked" in out


def test_cli_apply_gates_reason_and_proven_admin(world, monkeypatch, capsys):
    flow_hash = _sha(world["flow"])

    # 缺 --reason ⇒ 2（先于证明）
    rc = _run_cli(
        monkeypatch, "identity", "repair-approval-ownership", "--apply", "--reason", "  "
    )
    assert rc == 2
    assert "reason_required" in capsys.readouterr().err

    # 非管理员 / 无证明 ⇒ 3
    _patch_operator(monkeypatch, admin=False, role="")
    rc = _run_cli(
        monkeypatch, "identity", "repair-approval-ownership", "--apply", "--reason", "x"
    )
    assert rc == 3
    assert "platform_admin_required" in capsys.readouterr().err

    _patch_operator(monkeypatch, proven=False)
    rc = _run_cli(
        monkeypatch, "identity", "repair-approval-ownership", "--apply", "--reason", "x"
    )
    assert rc == 3
    assert "platform_admin_required" in capsys.readouterr().err

    _patch_operator(monkeypatch, resolved=False)
    rc = _run_cli(
        monkeypatch, "identity", "repair-approval-ownership", "--apply", "--reason", "x"
    )
    assert rc == 3
    assert "operator_identity_unresolved" in capsys.readouterr().err

    assert _sha(world["flow"]) == flow_hash
    assert not any(world["backup_root"].glob("repair-approval-identity-*"))

    # proven platform-admin ⇒ apply 成功
    _patch_operator(monkeypatch)
    rc = _run_cli(
        monkeypatch,
        "identity",
        "repair-approval-ownership",
        "--apply",
        "--reason",
        "修复旧审批归属",
        "--json",
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "apply"
    assert payload["counts"]["applied"] == 3
    assert payload["operator"]["operator_uid"] == ADMIN
    assert payload["operator"]["operator_profile"] == "default"
    assert payload["operator"]["operator_proven"] is True
    backup_dir = Path(payload["backup_dir"])
    assert (backup_dir / "report.json").is_file()

    conn = _flow_conn(world["flow"])
    try:
        assert conn.execute("SELECT created_by FROM projects WHERE id='p1'").fetchone()[0] == CANON_B
        repaired = conn.execute(
            "SELECT actor_uid, payload_json FROM domain_events"
            " WHERE action = 'ownership.decider_repaired' ORDER BY id"
        ).fetchall()
        assert len(repaired) == 3
        assert all(row["actor_uid"] == ADMIN for row in repaired)
        assert all(
            json.loads(row["payload_json"])["reason"] == "修复旧审批归属"
            for row in repaired
        )
    finally:
        conn.close()
