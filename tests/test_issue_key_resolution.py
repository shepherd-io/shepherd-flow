"""#319 · ``story_id`` 统一解析（内部 id 或 ``issue_key``）—— 定向回归。

钉住的判据：

1. 读路径：``story(action='view', story_id=KEY)`` 成功且阶段 / 范围都按规范内部 id 查到；
2. 写路径：``story(action='assign', story_id=KEY)`` 成功，落库与事件都指向内部 id；
3. **内部 id 优先**：同串既像 id 又像某条的 ``issue_key`` 时，id 命中即返回；
4. 错误 key ⇒ not-found，文案说明「按内部 id 与 issue_key 都找过」；
5. 历史行（无 ``issue_key``）仍按内部 id 工作；
6. 同一个 ``issue_key`` 命中多行（老库缺唯一索引）⇒ **fail closed**（不挑一条）；
7. 统一解析点：``flow.db.resolve_issue_ref`` 被 ``get_issue`` / ``get_issue_opt`` /
   ``commands`` 全部入口共用。

定向测试：不跑全量。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import _flow_foundation_db as fx
import pytest

import shepherd.tools.issue as issue_mod
from shepherd import identity_ownership as ownership
from shepherd.flow import commands, subjects
from shepherd.flow import db as flow_db

PRJ = "prj-319"
UID = "AGENTA0000000001"
TARGET = "AGENTB0000000001"
PROFILE = "storyprobe"
OWNER = "human-owner"


def _write_agent_json(root, profile_id: str, uid: str) -> None:
    path = root / profile_id / "agent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"uid": uid, "handle": profile_id, "agent_key": "shepk_test"}),
        encoding="utf-8",
    )


def _cred(uid: str = UID) -> subjects.Credential:
    return subjects.Credential(uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER)


def _acct(uid: str = UID) -> subjects.Account:
    return subjects.Account(uid=uid, kind="agent", status="active", source="tool")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """临时 flow 库 + 临时身份账本 + 一条带 ``issue_key`` 的 Issue。"""
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    _write_agent_json(profiles, PROFILE, UID)

    identity_db = tmp_path / "identity" / "identity.db"
    identity_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_db))
    with ownership.OwnershipStore():
        pass

    conn = fx.make_db(tmp_path / "t319.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, UID, owner_uid=OWNER)
    fx.add_account(conn, TARGET, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.bind_agent(UID, OWNER)
    fx.bind_agent(TARGET, OWNER)
    fx.add_member(conn, UID, "maintainer", project_id=PRJ)
    fx.add_member(conn, TARGET, "developer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)

    created = commands.create_issue(
        _cred(), project_id=PRJ, title="#319 测试需求", content="正文"
    )
    assert created.ok, created.to_dict()
    issue_id = str(created.data.get("issue_id") or created.data.get("story_id"))
    row = conn.execute("SELECT issue_key FROM issues WHERE id = ?", (issue_id,)).fetchone()
    key = str(row["issue_key"] or "")
    assert key, "夹具前提：Issue 必须已分配 issue_key"
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: PROFILE)
    yield SimpleNamespace(conn=conn, issue_id=issue_id, key=key)
    conn.close()


def _insert_legacy_row(conn, issue_id: str = "story-legacy01") -> str:
    """插一条「无 issue_key」的历史行（模拟未绑定项目的老数据）。"""
    conn.execute(
        "INSERT INTO issues (id, title, status, issue_key, project_id, revision)"
        " VALUES (?, '老数据', 'open', '', '', 0)",
        (issue_id,),
    )
    conn.commit()
    return issue_id


def _insert_duplicate_key_row(conn, src_id: str, new_id: str) -> None:
    """在缺唯一索引的老库上再造一条同 ``issue_key`` 的行（歧义夹具）。"""
    conn.execute("DROP INDEX IF EXISTS idx_issue_key")
    conn.execute(
        "INSERT INTO issues (id, title, status, issue_key, project_id, issue_number, revision)"
        " SELECT ?, title, status, issue_key, '', 0, revision FROM issues WHERE id = ?",
        (new_id, src_id),
    )
    conn.commit()


# ══════════════════════════════════════════════════════════════════════
# 1 · 统一解析点（db.resolve_issue_ref）
# ══════════════════════════════════════════════════════════════════════


class TestResolveIssueRef:
    def test_internal_id_wins_over_issue_key(self, world):
        """同串既是一个内部 id、又是另一条行的 issue_key ⇒ 内部 id 优先。"""
        other = "story-other01"
        world.conn.execute(
            "INSERT INTO issues (id, title, status, issue_key, project_id, revision)"
            " VALUES (?, '别的单', 'open', ?, '', 0)",
            (other, world.issue_id),
        )
        world.conn.commit()

        row, outcome = flow_db.resolve_issue_ref(world.conn, world.issue_id)
        assert outcome == flow_db.ISSUE_REF_ID
        assert str(row["id"]) == world.issue_id
        assert str(row["issue_key"]) == world.key

    def test_key_resolves_case_insensitively(self, world):
        row, outcome = flow_db.resolve_issue_ref(world.conn, world.key.lower())
        assert outcome == flow_db.ISSUE_REF_KEY
        assert str(row["id"]) == world.issue_id

    def test_missing_key_is_not_found_and_message_names_both_lookups(self, world):
        row, outcome = flow_db.resolve_issue_ref(world.conn, "ZZZ-999")
        assert row is None and outcome == flow_db.ISSUE_REF_NOT_FOUND
        detail = flow_db.issue_ref_missing_detail("ZZZ-999", outcome)
        assert "ZZZ-999" in detail
        assert "internal id" in detail and "issue_key" in detail

    def test_ambiguous_issue_key_fails_closed(self, world):
        _insert_duplicate_key_row(world.conn, world.issue_id, "story-dup00001")
        row, outcome = flow_db.resolve_issue_ref(world.conn, world.key)
        assert row is None, "重复 key 不得任选一条返回"
        assert outcome == flow_db.ISSUE_REF_AMBIGUOUS
        assert "ambiguous issue_key" in flow_db.issue_ref_missing_detail(world.key, outcome)

    def test_legacy_row_without_key_still_works_by_id(self, world):
        legacy = _insert_legacy_row(world.conn)
        row, outcome = flow_db.resolve_issue_ref(world.conn, legacy)
        assert row is not None and outcome == flow_db.ISSUE_REF_ID
        assert str(row["id"]) == legacy

    def test_empty_ref_is_not_found(self, world):
        assert flow_db.resolve_issue_ref(world.conn, "  ") == (None, flow_db.ISSUE_REF_NOT_FOUND)


class TestDbGetIssue:
    def test_get_issue_accepts_issue_key(self, world):
        issue = flow_db.get_issue(world.key)
        assert issue.id == world.issue_id
        assert issue.issue_key == world.key

    def test_get_issue_opt_accepts_issue_key(self, world):
        issue = flow_db.get_issue_opt(world.key.lower())
        assert issue is not None and issue.id == world.issue_id

    def test_get_issue_unknown_key_raises_with_detail(self, world):
        with pytest.raises(KeyError) as excinfo:
            flow_db.get_issue("ZZZ-999")
        msg = str(excinfo.value.args[0])
        assert msg.startswith("Story not found:")
        assert "internal id or issue_key" in msg

    def test_get_issue_legacy_row_without_key(self, world):
        legacy = _insert_legacy_row(world.conn)
        assert flow_db.get_issue(legacy).id == legacy


# ══════════════════════════════════════════════════════════════════════
# 2 · story 工具：view
# ══════════════════════════════════════════════════════════════════════


class TestStoryViewByKey:
    @pytest.mark.asyncio
    async def test_view_by_issue_key_finds_phases(self, world):
        phase = flow_db.create_phase(story_id=world.issue_id, title="阶段一", sequence=1)
        flow_db.create_task(phase_id=phase.id, story_id=world.issue_id, title="任务一")

        out = json.loads(await issue_mod.handler(action="view", story_id=world.key))
        assert out.get("id") == world.issue_id, out
        assert out["title"] == "#319 测试需求"
        assert len(out["phases"]) == 1, "按 key 查看时阶段也必须查到（按规范内部 id 查询）"
        assert out["phases"][0]["tasks"][0]["title"] == "任务一"
        assert "project_scope" in out

    @pytest.mark.asyncio
    async def test_view_lowercase_key_works(self, world):
        out = json.loads(await issue_mod.handler(action="view", story_id=world.key.lower()))
        assert out.get("id") == world.issue_id, out

    @pytest.mark.asyncio
    async def test_view_by_internal_id_still_works(self, world):
        out = json.loads(await issue_mod.handler(action="view", story_id=world.issue_id))
        assert out.get("id") == world.issue_id
        assert out.get("error") is None

    @pytest.mark.asyncio
    async def test_view_unknown_key_reports_both_lookups(self, world):
        out = json.loads(await issue_mod.handler(action="view", story_id="ZZZ-999"))
        assert "error" in out
        assert out["error"].startswith("Story not found:")
        assert "issue_key" in out["error"]
        assert "ZZZ-999" in out["error"]

    @pytest.mark.asyncio
    async def test_view_legacy_row_without_key_by_id(self, world):
        legacy = _insert_legacy_row(world.conn)
        out = json.loads(await issue_mod.handler(action="view", story_id=legacy))
        assert out.get("id") == legacy
        assert out.get("error") is None

    @pytest.mark.asyncio
    async def test_view_ambiguous_key_fails_closed(self, world):
        _insert_duplicate_key_row(world.conn, world.issue_id, "story-dup00001")
        out = json.loads(await issue_mod.handler(action="view", story_id=world.key))
        assert "error" in out and "ambiguous issue_key" in out["error"]


# ══════════════════════════════════════════════════════════════════════
# 3 · story 工具：assign / update（写路径）
# ══════════════════════════════════════════════════════════════════════


class TestStoryWritesByKey:
    @pytest.mark.asyncio
    async def test_assign_by_issue_key_lands_on_internal_id(self, world):
        out = json.loads(
            await issue_mod.handler(
                action="assign", story_id=world.key, assignee=TARGET, reason="#319"
            )
        )
        assert out.get("ok") is True, out
        assert out["issue_id"] == world.issue_id, "返回的应是规范内部 id"
        row = world.conn.execute(
            "SELECT assignee, assigner_uid FROM issues WHERE id = ?", (world.issue_id,)
        ).fetchone()
        assert row["assignee"] == TARGET
        assert row["assigner_uid"] == UID

    @pytest.mark.asyncio
    async def test_assign_unknown_key_is_not_found(self, world):
        out = json.loads(
            await issue_mod.handler(action="assign", story_id="ZZZ-999", assignee=TARGET)
        )
        assert out.get("error") == "story_not_found", out
        assert "issue_key" in json.dumps(out, ensure_ascii=False)

    @pytest.mark.asyncio
    async def test_assign_ambiguous_key_fails_closed(self, world):
        _insert_duplicate_key_row(world.conn, world.issue_id, "story-dup00001")
        out = json.loads(
            await issue_mod.handler(action="assign", story_id=world.key, assignee=TARGET)
        )
        assert out.get("error") == "story_not_found", out
        assert "ambiguous issue_key" in json.dumps(out, ensure_ascii=False)
        row = world.conn.execute(
            "SELECT assignee FROM issues WHERE id = ?", (world.issue_id,)
        ).fetchone()
        assert row["assignee"] == ""

    @pytest.mark.asyncio
    async def test_update_by_issue_key(self, world):
        out = json.loads(
            await issue_mod.handler(
                action="update", story_id=world.key, title="按 key 改标题", reason="#319"
            )
        )
        assert out.get("ok") is True, out
        assert out["issue_id"] == world.issue_id
        row = world.conn.execute(
            "SELECT title FROM issues WHERE id = ?", (world.issue_id,)
        ).fetchone()
        assert row["title"] == "按 key 改标题"

    @pytest.mark.asyncio
    async def test_create_phase_by_issue_key_hangs_on_internal_id(self, world, monkeypatch):
        # 这里只验「解析」：所有权闸单独有守卫用例，桩掉它免得测试环境 actor 不匹配。
        monkeypatch.setattr(issue_mod, "_create_owner_gate", lambda *a, **k: None)
        out = json.loads(
            await issue_mod.handler(
                action="create", entity="phase", story_id=world.key, title="阶段-key"
            )
        )
        assert out.get("created") == "phase", out
        assert out["story_id"] == world.issue_id, "阶段必须挂在内部 id 上，不是挂在 KEY 上"
        n = world.conn.execute(
            "SELECT COUNT(*) FROM flow_phases WHERE issue_id = ?", (world.issue_id,)
        ).fetchone()[0]
        assert n == 1

    def test_create_owner_gate_judges_canonical_id(self, world, monkeypatch):
        """所有权闸拿到的必须是规范内部 id —— 拿 KEY 去查所有者会永远判白名单外。"""
        from shepherd.flow import story_owner as owner_model

        seen: list[str] = []

        class _Judge:
            allowed = True

        monkeypatch.setattr(
            owner_model, "may_dispatch", lambda sid: seen.append(sid) or _Judge()
        )
        assert issue_mod._create_owner_gate("phase", world.key) is None
        assert seen == [world.issue_id]


# ══════════════════════════════════════════════════════════════════════
# 4 · 命令层：同一解析点覆盖命令入口
# ══════════════════════════════════════════════════════════════════════


class TestCommandsByKey:
    def test_start_by_issue_key_writes_internal_id(self, world):
        result = commands.start(_cred(), story_id=world.key, path=None)
        assert result.ok, result.to_dict()
        row = world.conn.execute(
            "SELECT status FROM issues WHERE id = ?", (world.issue_id,)
        ).fetchone()
        assert row["status"] == "in_progress"
        events = world.conn.execute(
            "SELECT resource_id FROM domain_events WHERE action = 'issue.started'"
        ).fetchall()
        assert events and all(str(e["resource_id"]) == world.issue_id for e in events)

    def test_assign_command_by_issue_key(self, world):
        result = commands.assign_issue(
            _cred(), issue_id=world.key, assignee_uid=TARGET, account=_acct()
        )
        assert result.ok, result.to_dict()
        assert result.data["issue_id"] == world.issue_id

    def test_missing_key_command_message_names_both_lookups(self, world):
        result = commands.assign_issue(
            _cred(), issue_id="ZZZ-999", assignee_uid=TARGET, account=_acct()
        )
        assert not result.ok
        assert result.code == commands.CODE_STORY_NOT_FOUND
        blob = json.dumps(result.to_dict(), ensure_ascii=False)
        assert "ZZZ-999" in blob and "issue_key" in blob
