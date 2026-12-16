"""``flow.commands.assign_issue`` 单测 —— 需求 / 缺陷的负责人。

背景（本卡要修的事实）：``issues`` 自 037 起就有 ``assignee`` / ``assigner_uid`` /
``assigned_at_ms`` 三列，读面也一直在返回 ``assignee``，但全仓没有任何写入口。
这组用例钉住「唯一入口」的四条边界：

1. maintainer 能指派，且三列 + revision 一次写对（另写一条 ``issue.assigned``）
2. developer 不能指派（``issue:assign`` = maintainer 档）
3. 目标不在账上 ⇒ 400；Issue 不存在 ⇒ 404
4. ``assignee_uid=""`` = 撤销（时间归零、assigner 留痕、事件换名）
5. 指派给同一个人 ⇒ ``changed=false``，不写库、不涨 revision、不写事件
6. 同一 Idempotency-Key 重放 ⇒ 只产生一条事件

定向测试：不起 gateway、不跑全量。
"""

from __future__ import annotations

import json

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, subjects

PRJ = "prj-assign"
OWNER = "human-h1"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "assign.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, "agent-a", owner_uid=OWNER)
    fx.add_account(conn, "agent-a2", owner_uid=OWNER)
    fx.add_account(conn, "agent-b", owner_uid="human-h2")
    fx.add_account(conn, OWNER, kind="human")
    # #28 P1 · 归属绑定（owner 与 accounts.owner_uid 一致，版本 1 = 凭据版本）
    fx.bind_agent("agent-a", OWNER)
    fx.bind_agent("agent-a2", OWNER)
    fx.bind_agent("agent-b", "human-h2")
    fx.add_member(conn, "agent-a", "developer", project_id=PRJ)
    fx.add_member(conn, "agent-a2", "maintainer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield World(conn, str(path))
    conn.close()


class World:
    def __init__(self, conn, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            "agent-a": subjects.Credential(
                "agent-a", key_label="k-a", authz_revision=1, owner_uid=OWNER
            ),
            "agent-a2": subjects.Credential(
                "agent-a2", key_label="k-a2", authz_revision=1, owner_uid=OWNER
            ),
            "agent-b": subjects.Credential(
                "agent-b", key_label="k-b", authz_revision=1, owner_uid="human-h2"
            ),
            OWNER: subjects.Credential(OWNER, key_label="k-h", verified=True),
        }

    def issue(self, title: str = "需求") -> str:
        result = commands.create_story(
            self.cred["agent-a"], project_id=PRJ, title=title, content="c"
        )
        assert result.ok, result.to_dict()
        return result.data["story_id"]

    def assign(self, uid: str, issue_id: str, target, **kwargs):
        return commands.assign_issue(
            self.cred[uid], issue_id=issue_id, assignee_uid=target, **kwargs
        )

    def row(self, issue_id: str):
        return self.conn.execute(
            "SELECT assignee, assigner_uid, assigned_at_ms, revision, owner "
            "FROM issues WHERE id = ?",
            (issue_id,),
        ).fetchone()

    def events(self, issue_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT action, payload_json FROM domain_events "
            "WHERE resource_type = 'issue' AND resource_id = ? ORDER BY rowid",
            (issue_id,),
        ).fetchall()
        return [{"action": r["action"], "payload": json.loads(r["payload_json"] or "{}")} for r in rows]


def test_maintainer_assigns_and_columns_are_written(world):
    issue_id = world.issue()
    before = world.row(issue_id)
    result = world.assign("agent-a2", issue_id, "agent-a", reason="归一只羊")
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == "agent-a"
    assert result.data["previous_assignee"] == ""
    assert result.data["changed"] is True
    assert result.data["revision"] == before["revision"] + 1

    row = world.row(issue_id)
    assert row["assignee"] == "agent-a"
    assert row["assigner_uid"] == "agent-a2", "谁指的必须留痕"
    assert row["assigned_at_ms"] > 0
    assert row["owner"] == before["owner"], "本命令不碰 owner"

    events = world.events(issue_id)
    assert [e["action"] for e in events].count("issue.assigned") == 1
    assigned = [e for e in events if e["action"] == "issue.assigned"][0]
    assert assigned["payload"]["to_uid"] == "agent-a"
    assert assigned["payload"]["from_uid"] == ""


def test_developer_cannot_assign(world):
    issue_id = world.issue()
    result = world.assign("agent-a", issue_id, "agent-a")
    assert not result.ok
    assert result.http_status == 403
    assert world.row(issue_id)["assignee"] == ""


def test_unknown_target_is_resolution_error(world):
    """未知目标 ⇒ 单独的身份解析错误码（不能和「不是项目成员」混成同一个）。"""
    issue_id = world.issue()
    result = world.assign("agent-a2", issue_id, "agent-ghost")
    assert not result.ok
    assert result.code == "identity_unknown"
    assert world.row(issue_id)["assignee"] == ""


def test_target_must_be_project_member(world):
    """目标在账上但**不是本项目成员** ⇒ 400：拿不到项目上下文的人，指派过去等于看不见。"""
    issue_id = world.issue()
    result = world.assign("agent-a2", issue_id, "agent-b")
    assert not result.ok
    assert result.code == "invalid_argument"
    assert world.row(issue_id)["assignee"] == ""


def test_unknown_issue_is_not_found(world):
    result = world.assign("agent-a2", "issue-ghost", "agent-a")
    assert not result.ok
    assert result.code == "story_not_found"


def test_unassign_clears_assignee_but_keeps_assigner(world):
    issue_id = world.issue()
    assert world.assign("agent-a2", issue_id, "agent-a").ok
    result = world.assign("agent-a2", issue_id, "")
    assert result.ok, result.to_dict()
    assert result.data["assignee"] == ""
    assert result.data["previous_assignee"] == "agent-a"

    row = world.row(issue_id)
    assert row["assignee"] == ""
    assert row["assigned_at_ms"] == 0, "撤销后时间归零"
    assert row["assigner_uid"] == "agent-a2", "撤销也是动作，留痕不删"
    actions = [e["action"] for e in world.events(issue_id)]
    assert "issue.unassigned" in actions


def test_assign_to_same_person_is_a_noop(world):
    issue_id = world.issue()
    assert world.assign("agent-a2", issue_id, "agent-a").ok
    rev = world.row(issue_id)["revision"]
    events_before = len(world.events(issue_id))

    again = world.assign("agent-a2", issue_id, "agent-a")
    assert again.ok and again.data["changed"] is False
    assert world.row(issue_id)["revision"] == rev, "无变化不涨版本"
    assert len(world.events(issue_id)) == events_before, "无变化不写事件"


def test_issue_without_project_is_refused(world):
    """没有项目 ⇒ 第 3 级角色判定会被整级跳过 ⇒ 必须 fail closed，不能默认放行。"""
    # 未挂项目的 Issue 只能来自历史行（create 已强制要求 project_id）⇒ 直接落一行
    world.conn.execute(
        "INSERT INTO issues (id, title, content, status, project_id) VALUES (?, ?, '', 'open', '')",
        ("issue-legacy-1", "未挂项目的需求"),
    )
    world.conn.commit()
    issue_id = "issue-legacy-1"

    out = world.assign("agent-a2", issue_id, "agent-a")
    assert not out.ok
    assert out.code == "invalid_argument"
    assert world.row(issue_id)["assignee"] == ""


def test_idempotent_replay_writes_one_event(world):
    issue_id = world.issue()
    first = world.assign("agent-a2", issue_id, "agent-a", idempotency_key="idem-1")
    assert first.ok, first.to_dict()
    for _ in range(3):
        replay = world.assign("agent-a2", issue_id, "agent-a", idempotency_key="idem-1")
        assert replay.ok
        assert replay.replayed is True
    actions = [e["action"] for e in world.events(issue_id)]
    assert actions.count("issue.assigned") == 1, "重放不得重复记账"
