"""#141 · Issue 指派按 canonical UID 归一（profile ID / legacy human: / uid 等价）。

钉住验收标准：

1. profile ID 目标解析成 canonical UID 后落库（assignee / 事件 to_uid）；
2. UID 与 profile ID 等价：先按 profile 指派，再按 UID 指派 ⇒ changed=false；
3. 成员行存 legacy profile ID（或 ``human:<external_id>``）也能匹配 canonical UID；
4. 撤销成员 / 非成员仍拒（``invalid_argument``），与解析错误分开；
5. 未知 / 歧义 / 停用 / 损坏身份各自有明确错误码，且不写库；
6. 不产生重复 grant / 不自动补成员行；
7. tool 层 ``issue(action="assign", assignee=<profile ID>)`` 同路径成功。
"""

from __future__ import annotations

import json

import _flow_foundation_db as fx
import pytest

import shepherd.tools.issue as issue_mod
from shepherd.flow import commands, subjects
from shepherd.identity_store import IdentityStore

PRJ = "prj-141"
OWNER = "human-owner-141"
CALLER_PROFILE = "assigner-agent"
#: 合法 16 位 Crockford Base32（不含 I/L/O/U）
CALLER_UID = "AGENTA0000000001"
TARGET_UID = "AGENTB0000000001"
OTHER_UID = "AGENTC0000000001"
HUMAN_UID = "YE18CQTP5NK73TG1"


def _write_agent_json(root, profile_id: str, uid: str) -> None:
    path = root / profile_id / "agent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"uid": uid, "handle": profile_id, "agent_key": "shepk_test"}),
        encoding="utf-8",
    )


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(
        uid, key_label="k-141", authz_revision=1, owner_uid=OWNER
    )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    _write_agent_json(profiles, CALLER_PROFILE, CALLER_UID)
    _write_agent_json(profiles, "demo-agent", TARGET_UID)

    identity_db = tmp_path / "identity" / "identity.db"
    identity_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_db))

    path = tmp_path / "flow-141.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, OWNER, kind="human")
    for uid in (CALLER_UID, TARGET_UID, OTHER_UID):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER, revision=1)
    fx.add_member(conn, CALLER_UID, "maintainer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, TARGET_UID, "developer", project_id=PRJ)

    issue = commands.create_issue(
        subjects.build_credential(uid=CALLER_UID, owner_uid=OWNER, authz_revision=1),
        project_id=PRJ,
        title="141 测试需求",
        content="正文",
    )
    assert issue.ok, issue.to_dict()
    yield {
        "conn": conn,
        "path": str(path),
        "profiles": profiles,
        "identity_db": identity_db,
        "issue_id": issue.data["story_id"],
    }
    conn.close()


def _row(world):
    return world["conn"].execute(
        "SELECT assignee, assigner_uid, assigned_at_ms, revision FROM issues WHERE id = ?",
        (world["issue_id"],),
    ).fetchone()


def _assign(world, target: str, **kwargs):
    return commands.assign_issue(
        _cred(CALLER_UID), issue_id=world["issue_id"], assignee_uid=target, **kwargs
    )


def _member_rows(world, uid: str | None = None):
    if uid is None:
        sql, params = "SELECT uid, role, revoked_at_ms FROM project_members WHERE project_id = ?", (PRJ,)
    else:
        sql, params = (
            (
                "SELECT uid, role, revoked_at_ms FROM project_members "
                "WHERE project_id = ? AND uid = ?"
            ),
            (PRJ, uid),
        )
    return world["conn"].execute(sql, params).fetchall()


def test_profile_target_is_resolved_and_persisted_as_canonical_uid(world):
    before_members = len(_member_rows(world))
    result = _assign(world, "demo-agent", reason="profile 指派")
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == TARGET_UID
    assert result.data["changed"] is True
    assert _row(world)["assignee"] == TARGET_UID
    assert _row(world)["assigner_uid"] == CALLER_UID
    assigned = [
        json.loads(r["payload_json"])
        for r in world["conn"].execute(
            "SELECT payload_json FROM domain_events WHERE resource_type='issue'"
            " AND resource_id = ? AND action = 'issue.assigned'",
            (world["issue_id"],),
        ).fetchall()
    ]
    assert assigned[0]["to_uid"] == TARGET_UID
    # 只读解析：不得自动往 project_members 写新行
    assert len(_member_rows(world)) == before_members


def test_profile_and_uid_inputs_are_equivalent_and_idempotent(world):
    first = _assign(world, "demo-agent")
    assert first.ok and first.data["assignee"] == TARGET_UID
    rev = _row(world)["revision"]
    events_before = world["conn"].execute(
        "SELECT COUNT(*) FROM domain_events WHERE resource_type='issue' AND resource_id = ?",
        (world["issue_id"],),
    ).fetchone()[0]

    again = _assign(world, TARGET_UID)
    assert again.ok and again.data["changed"] is False
    assert _row(world)["revision"] == rev
    events_after = world["conn"].execute(
        "SELECT COUNT(*) FROM domain_events WHERE resource_type='issue' AND resource_id = ?",
        (world["issue_id"],),
    ).fetchone()[0]
    assert events_after == events_before


def test_legacy_shepherd_alias_still_resolves_to_canonical_uid(world):
    with IdentityStore() as store:
        store.upsert_identity(TARGET_UID, kind="agent", handle="alias-141")
        store.set_legacy_alias("shepherd", "demo-agent", TARGET_UID)
    resolved = subjects.resolve_identity("shepherd:demo-agent", conn=world["conn"])
    assert resolved.ok, resolved.to_dict()
    assert resolved.uid == TARGET_UID
    result = _assign(world, "shepherd:demo-agent")
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == TARGET_UID


@pytest.mark.parametrize(
    "bad",
    ["../escape", "a/b", "a:b", "a\\b", "shepherd:../escape", "shepherd:a/b"],
)
def test_invalid_profile_id_is_unknown_and_never_reads_profile_files(
    world, monkeypatch, bad
):
    from shepherd import identity

    # 逃逸目标处放一个会被读到的 agent.json；若命中说明触达了 profile 目录外
    escape = world["profiles"].parent / "escape" / "agent.json"
    escape.parent.mkdir(parents=True, exist_ok=True)
    escape.write_text(json.dumps({"uid": TARGET_UID}), encoding="utf-8")

    def _must_not_read(*args, **kwargs):
        raise AssertionError(f"不合法 profile ID 不应读 profile 文件：{bad!r}")

    monkeypatch.setattr(identity, "stored_uid", _must_not_read)
    monkeypatch.setattr(identity, "configured_agent_id", _must_not_read)

    resolved = subjects.resolve_identity(bad, conn=world["conn"])
    assert not resolved.ok
    assert resolved.code == "identity_unknown"
    assert resolved.status == "unknown"

    result = _assign(world, bad)
    assert not result.ok
    assert result.code == "identity_unknown"
    assert _row(world)["assignee"] == ""


def test_unassignment_by_empty_string_skips_target_resolution(world):
    assert _assign(world, "demo-agent").ok
    result = _assign(world, "")
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == ""
    assert result.data["previous_assignee"] == TARGET_UID
    row = _row(world)
    assert row["assignee"] == "" and row["assigned_at_ms"] == 0
    assert row["assigner_uid"] == CALLER_UID


def test_legacy_profile_member_row_matches_canonical_uid_without_duplicate_grant(world):
    conn = world["conn"]
    # 把 canonical 成员行拿掉，换成 legacy profile ID 成员行（历史数据形态）
    conn.execute(
        "DELETE FROM project_members WHERE project_id = ? AND uid = ?",
        (PRJ, TARGET_UID),
    )
    conn.commit()
    fx.add_member(conn, "demo-agent", "developer", project_id=PRJ)
    # 确认目标此前不是 canonical 成员；legacy 行是唯一授权
    assert conn.execute(
        "SELECT COUNT(*) FROM project_members WHERE project_id = ? AND uid = ?",
        (PRJ, TARGET_UID),
    ).fetchone()[0] == 0
    before = len(_member_rows(world))

    result = _assign(world, TARGET_UID)
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == TARGET_UID
    assert len(_member_rows(world)) == before, "读侧兼容不得自动插入 canonical 成员行"
    assert conn.execute(
        "SELECT COUNT(*) FROM project_members WHERE project_id = ? AND uid = ?",
        (PRJ, TARGET_UID),
    ).fetchone()[0] == 0


def test_human_legacy_member_row_maps_via_account_binding(world):
    with IdentityStore() as store:
        store.upsert_identity(HUMAN_UID, kind="human", handle="human-141", display_name="人")
        store.bind("feishu", "open_id", "ou_141_demo", HUMAN_UID)
    fx.add_account(world["conn"], HUMAN_UID, kind="human")
    fx.add_member(world["conn"], "human:ou_141_demo", "developer", project_id=PRJ)

    result = _assign(world, HUMAN_UID)
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == HUMAN_UID

    # 反向：legacy human: 标识也解析成同一 canonical UID
    resolved = subjects.resolve_identity("human:ou_141_demo", conn=world["conn"])
    assert resolved.ok and resolved.uid == HUMAN_UID


def test_revoked_membership_and_non_member_are_invalid_argument(world):
    conn = world["conn"]
    conn.execute(
        "UPDATE project_members SET revoked_at_ms = ? "
        "WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL",
        (1_700_000_001_000, PRJ, TARGET_UID),
    )
    conn.commit()
    revoked = _assign(world, "demo-agent")
    assert not revoked.ok
    assert revoked.code == "invalid_argument"
    assert _row(world)["assignee"] == ""

    non_member = _assign(world, OTHER_UID)
    assert not non_member.ok
    assert non_member.code == "invalid_argument"
    assert _row(world)["assignee"] == ""


def test_resolution_errors_are_distinct_from_absent_membership(world):
    unknown = _assign(world, "ghost-agent")
    assert not unknown.ok
    assert unknown.code == "identity_unknown"
    assert unknown.data["resolution_status"] == "unknown"
    assert _row(world)["assignee"] == ""

    # 歧义：agent.json 与 legacy 别名指向不同 uid
    with IdentityStore() as store:
        store.upsert_identity(OTHER_UID, kind="agent", handle="other-141")
        store.set_legacy_alias("shepherd", "demo-agent", OTHER_UID)
    ambiguous = _assign(world, "demo-agent")
    assert not ambiguous.ok
    assert ambiguous.code == "identity_ambiguous"
    assert _row(world)["assignee"] == ""


def test_disabled_identity_is_resolution_error(world):
    world["conn"].execute(
        "UPDATE accounts SET status = 'disabled' WHERE uid = ?", (TARGET_UID,)
    )
    world["conn"].commit()
    result = _assign(world, "demo-agent")
    assert not result.ok
    assert result.code == "identity_disabled"
    assert _row(world)["assignee"] == ""


def test_corrupt_agent_json_is_resolution_failed(world):
    bad = world["profiles"] / "broken-agent" / "agent.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not json", encoding="utf-8")
    result = _assign(world, "broken-agent")
    assert not result.ok
    assert result.code == "identity_resolution_failed"
    assert _row(world)["assignee"] == ""


@pytest.mark.asyncio
async def test_tool_assign_with_profile_id_resolves_to_canonical_uid(world, monkeypatch):
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: CALLER_PROFILE)
    out = json.loads(
        await issue_mod.handler(
            action="assign",
            story_id=world["issue_id"],
            assignee="demo-agent",
            reason="通过 profile id 指派",
        )
    )
    assert out.get("ok") is True, out
    assert out["assignee"] == TARGET_UID
    row = _row(world)
    assert row["assignee"] == TARGET_UID
    assert row["assigner_uid"] == CALLER_UID


@pytest.mark.asyncio
async def test_tool_assign_unknown_profile_returns_resolution_error(world, monkeypatch):
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: CALLER_PROFILE)
    out = json.loads(
        await issue_mod.handler(
            action="assign", story_id=world["issue_id"], assignee="ghost-agent"
        )
    )
    assert out.get("ok") is not True
    assert out["error"] == "identity_unknown"
    assert _row(world)["assignee"] == ""


@pytest.mark.asyncio
async def test_tool_update_with_profile_caller_keeps_canonical_uid(world, monkeypatch):
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: CALLER_PROFILE)
    out = json.loads(
        await issue_mod.handler(
            action="update",
            story_id=world["issue_id"],
            title="更新后的标题",
            reason="验证 caller 归一",
        )
    )
    assert out.get("ok") is True, out
    row = world["conn"].execute(
        "SELECT title FROM issues WHERE id = ?", (world["issue_id"],)
    ).fetchone()
    assert row["title"] == "更新后的标题"
    actors = [
        r[0]
        for r in world["conn"].execute(
            "SELECT actor_uid FROM domain_events WHERE resource_type='issue'"
            " AND resource_id = ? ORDER BY rowid",
            (world["issue_id"],),
        ).fetchall()
    ]
    assert actors and all(actor == CALLER_UID for actor in actors), actors
