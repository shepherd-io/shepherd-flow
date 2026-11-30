"""批次 4 · 阻断态收口：四条归档路径 / 软删 / 人类覆盖 / 待收口交人工。

这一批把门禁从「只记录」切成「会阻断」，并补上最后几个旁路。本文件是**行为契约**：

1. 已开闸项目：四条归档路径（自动归档 / 待收口超时 / 智能体工具 / 飞书命令）都拦得住，
   **一行状态都不写**；未开闸项目行为与改动前逐字一致（回归对照）。
2. 人类覆盖不是绕过：``/archive <id> <原因>`` ⇒ 检查照跑、原因必填、token 带原因、
   ``domain_events`` 有 ``gate.override``、原因永久留在 Story 上。
3. 删除语义：已开闸项目软删（``deleted_at_ms`` + 关联行保留）；未开闸项目仍物理删；
   **有交付证据**时只允许归档 —— 物理删除抛 ``StoryDeleteRefused``（应用层提示）。
4. 待收口超时：已开闸项目**不自动归档**，改记一条 ``allowed=0`` 并退出队列（交人工）。

Design: docs/design/api-and-state-integrity.md §9.4 / §9.5 / §15
Contract: docs/contracts/release-gate.md §5
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import gate, human_archive, story_owner
from shepherd.migration_runner import MigrationRunner

REPO_ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "src" / "shepherd" / "migrations"
SQL_FILES = (
    "023_state_integrity.sql",
    "024_release_gate.sql",
    "026_soft_delete_and_override.sql",
)
BACKFILL = REPO_ROOT / "docs" / "contracts" / "state-integrity-schema.sql"


def _apply(path, tmp_path) -> None:
    """在既有库上装 023/024/026（真实文件，不手抄 DDL）。"""
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir(exist_ok=True)
    for name in SQL_FILES:
        shutil.copy(MIGRATIONS_DIR / name, mig_dir / name)
    MigrationRunner(db_path=str(path), migrations_dir=str(mig_dir)).run_all()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时 flow.db：存量 schema + 023/024/026（**不碰生产库**）。"""
    db_path = tmp_path / "flow.db"
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent.db"))
    flow_db.ensure_schema()
    _apply(db_path, tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield SimpleNamespace(path=str(db_path), conn=conn, db=flow_db, tmp=tmp_path)
    finally:
        conn.close()


def _project(env, project_id: str = "prj-gated") -> str:
    env.conn.execute(
        "INSERT OR IGNORE INTO projects (id, name, description, created_by, project_key) "
        "VALUES (?, ?, '', 'tester', 'GATED')",
        (project_id, f"name-{project_id}"),
    )
    env.conn.commit()
    return project_id


def _story(
    env,
    sid: str = "s1",
    *,
    status: str = "in_progress",
    project: str = "",
    age_minutes: int = 0,
) -> str:
    created = (
        datetime.now() - timedelta(minutes=age_minutes)
    ).strftime("%Y-%m-%d %H:%M:%S")
    env.conn.execute(
        "INSERT INTO issues (id, title, status, owner, created_at, updated_at) "
        "VALUES (?, ?, ?, 'agent-a', ?, ?)",
        (sid, f"story-{sid}", status, created, created),
    )
    if project:
        env.conn.execute(
            "UPDATE issues SET project_id = ? WHERE id = ?", (project, sid)
        )
    env.conn.commit()
    return sid


def _phase(env, sid: str, *, status: str = "open") -> None:
    env.conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence, status) "
        "VALUES (?, ?, 'P', 1, ?)",
        (f"ph-{sid}", sid, status),
    )
    env.conn.commit()


def _enforce(env, project_id: str = "", enforce: int = 1) -> None:
    env.conn.execute(
        "INSERT OR REPLACE INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
        "VALUES (?, ?, 1, 'tester')",
        (project_id, enforce),
    )
    env.conn.commit()


def _status(env, sid: str) -> str:
    row = env.conn.execute("SELECT status FROM issues WHERE id = ?", (sid,)).fetchone()
    return str(row[0]) if row else "<missing>"


# ══════════════════════════════════════════════════════════════════════
# 一、四条归档路径：已开闸 ⇒ 拦得住；未开闸 ⇒ 行为不变
# ══════════════════════════════════════════════════════════════════════


class TestFourPathsRespectTheGate:
    def test_auto_archive_is_blocked_and_reports_empty(self, env):
        """①交付后自动归档：拦下 ⇒ 返回 ""、Story 不动（旁路被拦是常态，不是异常）。"""
        _story(env, "s-auto")
        env.conn.execute(
            "UPDATE issues SET created_by_incarnation='agent-a#1' WHERE id='s-auto'"
        )
        env.conn.commit()
        _phase(env, "s-auto", status="open")
        _enforce(env)

        assert env.db.auto_archive_delivered_story("s-auto", recurring=False) == ""
        assert _status(env, "s-auto") == "in_progress"
        # 没有发生归档 ⇒ 也没有残留 token
        assert env.conn.execute("SELECT COUNT(*) FROM gate_tokens").fetchone()[0] == 0

    def test_expire_awaiting_closure_marks_human_instead_of_archiving(self, env):
        """②待收口超时：已开闸 ⇒ 不归档，记一条 allowed=0 并**退出队列**。"""
        _story(env, "s-stale")
        _phase(env, "s-stale", status="open")
        _enforce(env)
        actor = story_owner.Actor(host="agent-a", channel="system")
        assert story_owner.mark_awaiting_closure("s-stale", actor=actor) is True
        assert [r["issue_id"] for r in story_owner.awaiting_closure(owner="agent-a")] == [
            "s-stale"
        ]

        later = datetime.now() + timedelta(hours=story_owner.AWAIT_CLOSURE_HOURS + 1)
        archived = story_owner.expire_awaiting_closure(
            owner="agent-a", now=later, actor=actor
        )

        assert archived == []
        assert _status(env, "s-stale") == "in_progress"
        rows = env.conn.execute(
            "SELECT action, allowed, reason FROM issue_owner_log "
            "WHERE issue_id='s-stale' AND action='expire'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["allowed"] == 0
        assert "待人工处理" in rows[0]["reason"]
        # 已退出自动队列（同一判据不会每轮重复标记）
        assert story_owner.awaiting_closure(owner="agent-a") == []

    def test_expire_awaiting_closure_ungated_keeps_old_behaviour(self, env):
        """回归对照：未开闸项目照旧「超时即归档」。"""
        _story(env, "s-stale2")
        _phase(env, "s-stale2", status="open")
        actor = story_owner.Actor(host="agent-a", channel="system")
        story_owner.mark_awaiting_closure("s-stale2", actor=actor)
        later = datetime.now() + timedelta(hours=story_owner.AWAIT_CLOSURE_HOURS + 1)

        assert story_owner.expire_awaiting_closure(
            owner="agent-a", now=later, actor=actor
        ) == ["s-stale2"]
        assert _status(env, "s-stale2") == "archived"

    def test_agent_tool_path_returns_blocked_without_override(self, env):
        """③智能体工具路径：不通过 ⇒ blocked，且**不给**覆盖口子（AI 不能自己放行）。

        走「已完成但未验收」这个真实形态：Story 是 done 且不是本会话新建，所以工具自身
        的**审批闸门**不拦（那是另一条判据），拦它的是发布门禁的 ``missing_evidence``。
        """
        import asyncio
        import json

        from shepherd.tools import story_archive as sa

        _story(env, "s-tool", status="done", age_minutes=180)
        env.conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence, status) "
            "VALUES ('ph-s-tool', 's-tool', 'P', 1, 'done')"
        )
        env.conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status) "
            "VALUES ('t-s-tool', 'ph-s-tool', 's-tool', 'T', 1, 'done')"
        )
        env.conn.commit()
        _enforce(env)

        raw = asyncio.run(sa.handler(story_id="s-tool", action="archive"))
        out = json.loads(raw)
        assert out["status"] == "blocked", out
        assert out["error"] == "gate_blocked"
        assert "missing_evidence" in out["blocker_codes"], out
        assert out["can_override"] is True          # 事实给出来（人类可以覆盖）
        assert _status(env, "s-tool") == "done"

    def test_human_command_reports_blockers_without_reason(self, env):
        """④飞书人类路径：第一次只回报清单，状态不动。"""
        _story(env, "s-human")
        _phase(env, "s-human", status="open")
        _enforce(env)

        result = human_archive.archive_as_human("s-human", issued_by="ou-human")
        assert result.status == human_archive.STATUS_BLOCKED
        assert result.blocker_codes == ("unfinished_phase",)
        assert result.detail["can_override"] is True
        assert _status(env, "s-human") == "in_progress"


# ══════════════════════════════════════════════════════════════════════
# 二、人类覆盖：不是绕过（原因必填 + 永久留痕 + 审计）
# ══════════════════════════════════════════════════════════════════════


class TestHumanOverride:
    def test_reason_is_mandatory(self, env):
        _story(env, "s-why")
        _enforce(env)
        with pytest.raises(ValueError):
            gate.override_gate("s-why", gate.ACTION_ARCHIVE, reason="   ")

    def test_override_archives_and_leaves_a_permanent_trail(self, env):
        _story(env, "s-over")
        _phase(env, "s-over", status="open")
        _enforce(env)

        result = human_archive.archive_as_human(
            "s-over", reason="客户确认这版不再验收，先归档", issued_by="ou-human"
        )

        assert result.status == human_archive.STATUS_ARCHIVED_OVERRIDE
        assert result.overrode is True
        assert result.token.startswith(gate.TOKEN_PREFIX)
        assert _status(env, "s-over") == "archived"
        # 原因永久留在 Story 上（不是只说一次）
        row = env.conn.execute(
            "SELECT archived_override_reason FROM issues WHERE id='s-over'"
        ).fetchone()
        assert row[0] == "客户确认这版不再验收，先归档"
        # token 带原因 + 已被消费（一次性）
        tok = env.conn.execute(
            "SELECT override_reason, consumed_at_ms FROM gate_tokens WHERE token = ?",
            (result.token,),
        ).fetchone()
        assert tok["override_reason"] == "客户确认这版不再验收，先归档"
        assert tok["consumed_at_ms"] is not None
        # 审计事件可查（domain_events 只追加）
        ev = env.conn.execute(
            "SELECT action, payload_json FROM domain_events "
            "WHERE resource_id='s-over' AND action='gate.override'"
        ).fetchone()
        assert ev is not None
        assert "客户确认" in str(ev["payload_json"])

    def test_override_token_cannot_be_replayed(self, env):
        _story(env, "s-replay")
        _phase(env, "s-replay", status="open")
        _enforce(env)
        token = gate.override_gate(
            "s-replay", gate.ACTION_ARCHIVE, reason="一次性", issued_by="ou-human"
        ).token
        assert env.db.archive_story("s-replay", gate_token=token) is True
        # 同一条 token 再用一次 ⇒ 拒绝（不存在「一次票据两次推进」）
        with pytest.raises(ValueError):
            env.db.archive_story("s-replay", gate_token=token)

    def test_forged_token_is_rejected(self, env):
        _story(env, "s-forge")
        _phase(env, "s-forge", status="open")
        _enforce(env)
        with pytest.raises(ValueError):
            env.db.archive_story("s-forge", gate_token=gate.TOKEN_PREFIX + "forged")
        assert _status(env, "s-forge") == "in_progress"


# ══════════════════════════════════════════════════════════════════════
# 三、删除语义：软删（已开闸）/ 物理删（未开闸）/ 有交付只能归档
# ══════════════════════════════════════════════════════════════════════


class TestDeleteSemantics:
    def test_gated_project_soft_deletes_and_keeps_relations(self, env):
        project = _project(env)
        _story(env, "s-del", project=project)
        _phase(env, "s-del", status="open")
        _enforce(env, project_id=project)

        assert env.db.delete_story("s-del") is True

        row = env.conn.execute(
            "SELECT deleted_at_ms, status FROM issues WHERE id='s-del'"
        ).fetchone()
        assert row["deleted_at_ms"] and row["deleted_at_ms"] > 0
        assert row["status"] == "deleted"
        # 关联行全部保留（审计要读得回）
        assert env.conn.execute(
            "SELECT COUNT(*) FROM flow_phases WHERE issue_id='s-del'"
        ).fetchone()[0] == 1
        # 读方口径：等同「不存在」
        assert env.db.get_story_opt("s-del") is None
        stories, _total = env.db.list_stories()
        assert all(s.id != "s-del" for s in stories)
        # 幂等：再删一次不报错、不重复写
        assert env.db.delete_story("s-del") is False

    def test_ungated_project_still_physically_deletes(self, env):
        """回归对照：没开闸的项目，删除行为与改动前逐字一致（物理删除 + 关联清理）。"""
        _story(env, "s-hard")
        _phase(env, "s-hard", status="open")

        assert env.db.delete_story("s-hard") is True
        assert env.conn.execute(
            "SELECT COUNT(*) FROM issues WHERE id='s-hard'"
        ).fetchone()[0] == 0
        assert env.conn.execute(
            "SELECT COUNT(*) FROM flow_phases WHERE issue_id='s-hard'"
        ).fetchone()[0] == 0

    def test_story_with_delivery_refuses_physical_delete_and_points_to_archive(self, env):
        _story(env, "s-evd")
        env.conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence, status) "
            "VALUES ('ph-evd', 's-evd', 'P', 1, 'done')"
        )
        env.conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status) "
            "VALUES ('t-evd', 'ph-evd', 's-evd', 'T', 1, 'done')"
        )
        env.conn.execute(
            "INSERT INTO delivery_manifests (delivery_id, task_id, run_id, claim_id, fence, "
            "artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state) "
            "VALUES ('d-evd','t-evd','r','c',1,'[]','digest','agent-a',1,'submitted')"
        )
        env.conn.commit()

        with pytest.raises(env.db.StoryDeleteRefused) as caught:
            env.db.delete_story("s-evd")
        assert caught.value.code == "task_has_delivery"
        assert "归档" in caught.value.hint
        # Story 还在（拒绝是**什么都不做**，不是删一半）
        assert _status(env, "s-evd") == "in_progress"

    def test_gated_project_with_delivery_may_soft_delete(self, env):
        """软删不删行 ⇒ 交付证据仍在，所以「有交付」不阻止软删（只阻止物理删）。"""
        project = _project(env, "prj-evd")
        _story(env, "s-evd2", project=project)
        env.conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence, status) "
            "VALUES ('ph-evd2', 's-evd2', 'P', 1, 'done')"
        )
        env.conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status) "
            "VALUES ('t-evd2', 'ph-evd2', 's-evd2', 'T', 1, 'done')"
        )
        env.conn.execute(
            "INSERT INTO delivery_manifests (delivery_id, task_id, run_id, claim_id, fence, "
            "artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state) "
            "VALUES ('d-evd2','t-evd2','r','c',1,'[]','digest','agent-a',1,'submitted')"
        )
        env.conn.commit()
        _enforce(env, project_id=project)

        assert env.db.delete_story("s-evd2") is True
        assert env.conn.execute(
            "SELECT COUNT(*) FROM delivery_manifests WHERE delivery_id='d-evd2'"
        ).fetchone()[0] == 1


# ══════════════════════════════════════════════════════════════════════
# 四、回滚：一行 SQL 就回到旧行为
# ══════════════════════════════════════════════════════════════════════


class TestRollback:
    def test_enforce_zero_restores_archiving(self, env):
        _story(env, "s-roll")
        _phase(env, "s-roll", status="open")
        _enforce(env)
        with pytest.raises(gate.GateBlocked):
            env.db.archive_story("s-roll")
        _enforce(env, enforce=0)
        assert env.db.archive_story("s-roll") is True
        assert _status(env, "s-roll") == "archived"


# ══════════════════════════════════════════════════════════════════════
# 五、单入口补丁：``update_story_status`` 不再是第二条终态写入路
# ══════════════════════════════════════════════════════════════════════


class TestUpdateStoryStatusRespectsTheGate:
    """``update_story_status(id, 'archived'|'done')`` 也必须被门禁拦得住。

    补丁前它自己写 ``UPDATE issues SET status='archived'``，门禁只能靠 024 触发器兜底；
    ``'done'`` 更是完全不受 ``gate_policy`` 约束。现在：archived 转发给唯一入口
    ``archive_story``，done 自己先问 ``ACTION_COMPLETE``。
    """

    def test_gated_project_blocks_archived(self, env):
        project = _project(env)
        _story(env, "s-status", project=project)
        _phase(env, "s-status", status="open")
        _enforce(env, project_id=project)

        with pytest.raises(gate.GateBlocked) as caught:
            env.db.update_story_status("s-status", "archived")

        assert caught.value.surface == "db.update_story_status"
        assert caught.value.result.action == "archive"
        assert caught.value.result.codes == ("unfinished_phase",)
        assert _status(env, "s-status") == "in_progress"
        # 一行归档痕迹都不该有（archived_at 逐个路径都要空）
        assert env.conn.execute(
            "SELECT archived_at FROM issues WHERE id='s-status'"
        ).fetchone()[0] is None

    def test_gated_project_blocks_done(self, env):
        project = _project(env)
        _story(env, "s-status-done", project=project)
        _phase(env, "s-status-done", status="open")
        _enforce(env, project_id=project)

        with pytest.raises(gate.GateBlocked) as caught:
            env.db.update_story_status("s-status-done", "done")

        assert caught.value.result.action == "complete"
        assert caught.value.result.codes == ("unfinished_phase",)
        assert _status(env, "s-status-done") == "in_progress"

    def test_ungated_project_keeps_old_behaviour(self, env):
        """未开闸 ⇒ 与改动前逐字一致（archived 仍写状态 + 归档时间）。"""
        _story(env, "s-status-open")
        env.db.update_story_status("s-status-open", "archived")
        assert _status(env, "s-status-open") == "archived"
        assert env.conn.execute(
            "SELECT archived_at FROM issues WHERE id='s-status-open'"
        ).fetchone()[0]

    def test_gated_project_passes_when_clean(self, env):
        """已开闸且没有 blocker ⇒ 照常推进（token 由门禁签发、应用层兑现）。

        ``issues.project_id`` 一并写上，让 024 的 ``trg_story_complete_gate`` 真的
        进入判定 —— 只写绑定表时触发器不触发，「token 有没有兑现」这条就验不到。
        036 上线前补口后完成落点是 ``resolved``（不再写 ``done``）；写 ``resolved``
        不触发那只只认 ``NEW.status='done'`` 的触发器，所以改由完成服务自己兑现 token。
        """
        project = _project(env)
        _story(env, "s-status-ok", project=project)
        env.conn.execute(
            "UPDATE issues SET project_id = ? WHERE id = 's-status-ok'", (project,)
        )
        _phase(env, "s-status-ok", status="done")
        env.conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status) "
            "VALUES ('t-ok', 'ph-s-status-ok', 's-status-ok', 'T', 1, 'done')"
        )
        env.conn.commit()
        env.conn.execute(
            "INSERT INTO flow_progress_log (report_id, issue_id, task_id, status) "
            "VALUES ('r-ok', 's-status-ok', 't-ok', 'done')"
        )
        env.conn.commit()
        _enforce(env, project_id=project)

        env.db.update_story_status("s-status-ok", "done")

        # 036 上线前补口：done 只当老动作名，落点是 resolved
        assert _status(env, "s-status-ok") == "resolved"
        # 完成服务兑现了那只 token ⇒ 没有未消费的残留
        assert env.conn.execute(
            "SELECT COUNT(*) FROM gate_tokens WHERE issue_id='s-status-ok'"
            " AND consumed_at_ms IS NULL"
        ).fetchone()[0] == 0

