"""0.6.0 · #407 M1b：状态迁移策略引擎 + Issue 角色判定（唯一判定面）。

口径（每条都是真实调用，不是文档）：

1. 默认策略（``workflow_policy_key`` 空值 / 缺列 ⇒ ``default``）逐项等于 0.5.4：
   ``actions_for_row`` == ``lifecycle_vocabulary.actions_for_status``。
2. Issue 角色解析：``issue_roles`` 优先，回落旧列（assignee / reviewer_uid / qa_uid /
   owner）；``handler`` 额外覆盖活跃 Task claim。
3. 角色矩阵：角色 OR 匹配；``allow_any_developer`` 放行但不越门禁；maintainer / owner
   永久旁路；``pm`` 确认不越闸；``reopen_accepted`` 固定原路径。
4. 自定义中间状态（``effect=normal`` 落到 ``builtin=0`` 状态）可校验、可读、可继续迁移。
5. 坏配置 fail closed：``workflow_config_invalid``，不回落更宽松的默认。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import sqlite3
import uuid

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, lifecycle_vocabulary, status_policy, subjects

PRJ = "prj-policy"
HUMAN = "human-1"
HUMAN2 = "human-2"
DEV = "agent-dev"        # developer；assignee / issues.owner
DEV2 = "agent-dev2"      # developer；没有任何 Issue 角色
REVIEWER = "agent-rev"   # developer
QA_DEV = "agent-qa"      # developer
PM_DEV = "agent-pm"      # developer；issue_roles 里的 pm
MAINT = "agent-maint"    # maintainer

_OWNER_OF = {
    DEV: HUMAN,
    DEV2: HUMAN,
    REVIEWER: HUMAN2,
    QA_DEV: HUMAN2,
    PM_DEV: HUMAN2,
    MAINT: HUMAN2,
}

DEFAULT_TRANSITIONS: tuple[tuple[str, str, str, str, int, int], ...] = (
    ("start_open", "open", "in_progress", "start", 0, 0),
    ("resolve_open", "open", "resolved", "resolve", 0, 0),
    ("resolve_in_progress", "in_progress", "resolved", "resolve", 0, 0),
    ("start_reopen", "reopen", "in_progress", "start", 0, 0),
    ("resolve_reopen", "reopen", "resolved", "resolve", 0, 0),
    ("review_resolved", "resolved", "reviewed", "review_pass", 0, 0),
    ("qa_resolved", "resolved", "accepted", "qa_pass", 0, 0),
    ("confirm_resolved", "resolved", "done", "confirm", 0, 0),
    ("reopen_resolved", "resolved", "reopen", "reopen", 0, 1),
    ("qa_reviewed", "reviewed", "accepted", "qa_pass", 0, 0),
    ("confirm_reviewed", "reviewed", "done", "confirm", 0, 0),
    ("reopen_reviewed", "reviewed", "reopen", "reopen", 0, 1),
    ("confirm_accepted", "accepted", "done", "confirm", 0, 0),
    ("reopen_accepted", "accepted", "reopen", "reopen", 0, 1),
)


class World:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.cred = {
            uid: subjects.Credential(uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=owner)
            for uid, owner in _OWNER_OF.items()
        }

    # ── 造策略 ────────────────────────────────────────────────
    def policy(
        self,
        key: str,
        transitions: tuple[tuple[str, str, str, str, int, int, tuple[str, ...]], ...],
        *,
        statuses: tuple[tuple[str, str, str, int], ...] = (),
    ) -> str:
        self.conn.execute(
            "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
            " VALUES (?, ?, 'open', 0, 1)",
            (key, key),
        )
        for skey, label, category, builtin in statuses:
            self.conn.execute(
                "INSERT INTO workflow_statuses (key, label, category, semantic, builtin, revision)"
                " VALUES (?, ?, ?, '', ?, 1)",
                (skey, label, category, builtin),
            )
        for tkey, src, dst, effect, any_dev, reason, roles in transitions:
            self.conn.execute(
                "INSERT INTO workflow_transitions"
                " (policy_key, transition_key, from_status, to_status, effect,"
                "  allow_any_developer, require_reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, tkey, src, dst, effect, any_dev, reason),
            )
            for role in roles:
                self.conn.execute(
                    "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
                    " VALUES (?, ?, ?)",
                    (key, tkey, role),
                )
        self.conn.commit()
        return key

    # ── 造 Issue ──────────────────────────────────────────────
    def issue(
        self,
        *,
        status: str = "open",
        assignee: str = DEV,
        owner: str = DEV,
        reviewer: str = "",
        qa: str = "",
        policy_key: str = "default",
        review_policy: str = "skip",
        qa_policy: str = "skip",
    ) -> str:
        iid = f"issue-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " completion_policy, verifier_uid, review_policy, qa_policy,"
            " reviewer_uid, qa_uid, revision, workflow_policy_key)"
            " VALUES (?, 'policy', ?, ?, ?, ?, '', '', ?, ?, ?, ?, 0, ?)",
            (iid, status, assignee, owner, PRJ, review_policy, qa_policy, reviewer, qa, policy_key),
        )
        self.conn.commit()
        return iid

    def raw(self, sql: str, params: tuple = ()) -> None:
        """写坏配置：关掉 FK 约束（真实库里 FK 存在，但坏配置来自旧版本 / 手工改库）。"""
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self.conn.execute(sql, params)
            self.conn.commit()
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")

    def set_role(self, issue_id: str, role_key: str, uid: str) -> None:
        self.conn.execute(
            "INSERT INTO issue_roles"
            " (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)"
            " VALUES (?, ?, ?, 'explicit', 'tester', 0)"
            " ON CONFLICT(issue_id, role_key) DO UPDATE SET assignee_uid = excluded.assignee_uid",
            (issue_id, role_key, uid),
        )
        self.conn.commit()

    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None
        return row

    def status(self, issue_id: str) -> str:
        return str(self.row(issue_id)["status"])

    # ── 走命令层 ──────────────────────────────────────────────
    def resolve(self, uid: str, issue_id: str):
        return commands.complete(self.cred[uid], story_id=issue_id)

    def review(self, uid: str, issue_id: str, decision: str = "pass"):
        return commands.gate_decision(
            self.cred[uid], story_id=issue_id, gate_key="review", decision=decision
        )

    def confirm(self, uid: str, issue_id: str, **kw):
        return commands.verify(
            self.cred[uid], story_id=issue_id, decision="pass", evidence={"cmd": "pytest"}, **kw
        )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    conn = fx.make_db(tmp_path / "status-policy.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, HUMAN2, kind="human")
    for uid, owner in _OWNER_OF.items():
        fx.add_account(conn, uid, owner_uid=owner)
        fx.bind_agent(uid, owner)
    for uid, role in (
        (DEV, "developer"),
        (DEV2, "developer"),
        (REVIEWER, "developer"),
        (QA_DEV, "developer"),
        (PM_DEV, "developer"),
        (MAINT, "maintainer"),
        (HUMAN, "owner"),
    ):
        fx.add_member(conn, uid, role, project_id=PRJ)
    yield World(conn)
    conn.close()


# ── ① 默认策略 == 0.5.4 词表 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "status",
    ["open", "assigned", "in_progress", "reopen", "resolved", "reviewed", "accepted", "done"],
)
def test_default_policy_actions_match_vocabulary(world: World, status: str):
    row = {"id": "i-x", "status": status, "workflow_policy_key": "default"}
    assert status_policy.actions_for_row(world.conn, row) == lifecycle_vocabulary.actions_for_status(
        status
    )


def test_policy_key_empty_falls_back_to_default():
    assert status_policy.policy_key_of({"status": "open"}) == "default"
    assert status_policy.policy_key_of({"workflow_policy_key": "  "}) == "default"
    assert status_policy.policy_key_of({"workflow_policy_key": "custom"}) == "custom"


def test_default_policy_has_sixteen_transitions(world: World):
    policy = status_policy.load_policy(world.conn, "default")
    assert policy.policy_key == "default"
    assert len(policy.transitions) == 16  # 062 的 14 + 073 的 start_assigned / resolve_assigned
    assert policy.for_effect(status_policy.EFFECT_REOPEN)[-1].roles == ()


def test_unknown_policy_key_fails_closed(world: World):
    with pytest.raises(status_policy.PolicyError) as excinfo:
        status_policy.load_policy(world.conn, "nope")
    assert excinfo.value.code == status_policy.CODE_WORKFLOW_CONFIG_INVALID
    assert excinfo.value.detail["reason"] == "policy_not_found"


# ── ② Issue 角色解析：issue_roles 优先 ────────────────────────────────────


def test_issue_roles_take_precedence_over_legacy_columns(world: World):
    iid = world.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    # issue_roles 里 reviewer 改成 QA_DEV ⇒ 旧列 reviewer_uid 不再生效
    world.set_role(iid, "reviewer", QA_DEV)

    denied = world.review(REVIEWER, iid)
    assert not denied.ok and denied.code == "forbidden_role", denied.to_dict()

    allowed = world.review(QA_DEV, iid)
    assert allowed.ok and allowed.data["status"] == "reviewed", allowed.to_dict()
    assert allowed.data["authz_action"] == "issue:review_own"


def test_legacy_columns_still_resolve_when_no_issue_roles_row(world: World):
    iid = world.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    # 夹具直接写列、不写 issue_roles ⇒ 回落到 reviewer_uid
    allowed = world.review(REVIEWER, iid)
    assert allowed.ok, allowed.to_dict()


# ── ③ 角色 OR：自定义策略让 pm 也能判 review ─────────────────────────────


def test_role_or_matrix_allows_configured_second_role(world: World):
    world.policy(
        "orpolicy",
        (
            ("start_open", "open", "in_progress", "start", 0, 0, ("handler",)),
            ("resolve_in_progress", "in_progress", "resolved", "resolve", 0, 0, ("handler",)),
            ("review_resolved", "resolved", "reviewed", "review_pass", 0, 0, ("reviewer", "pm")),
            ("confirm_reviewed", "reviewed", "done", "confirm", 0, 0, ("pm",)),
            ("reopen_resolved", "resolved", "reopen", "reopen", 0, 1, ("reviewer", "pm")),
        ),
    )
    iid = world.issue(status="resolved", reviewer=REVIEWER, review_policy="require", policy_key="orpolicy")
    world.set_role(iid, "pm", PM_DEV)

    # pm 是第二角色（OR）⇒ 可以判 review；qa_uid 的人没配置 ⇒ 不行
    result = world.review(PM_DEV, iid)
    assert result.ok, result.to_dict()
    assert result.data["status"] == "reviewed"
    assert result.data["authz_action"] == "workflow:review_pass:pm"

    other = world.issue(status="resolved", reviewer=REVIEWER, review_policy="require", policy_key="orpolicy")
    refused = world.review(QA_DEV, other)
    assert refused.code == "forbidden_role", refused.to_dict()


# ── ④ pm 确认不越闸 / 固定跨门禁路径只留 owner + maintainer ────────────────


def test_pm_confirm_works_only_from_ready_status(world: World):
    iid = world.issue(
        status="accepted",
        review_policy="require",
        qa_policy="require",
    )
    world.set_role(iid, "pm", PM_DEV)

    ok = world.confirm(PM_DEV, iid)
    assert ok.ok and ok.data["status"] == "done", ok.to_dict()
    assert ok.data["authz_action"] == "issue:confirm_pm"

    # 同一个人从 resolved（门禁要求先过 review/qa）确认 ⇒ 不越闸
    gated = world.issue(status="resolved", review_policy="require", qa_policy="require")
    world.set_role(gated, "pm", PM_DEV)
    blocked = world.confirm(PM_DEV, gated)
    assert not blocked.ok and blocked.code == "invalid_transition", blocked.to_dict()
    assert world.status(gated) == "resolved"


def test_owner_keeps_cross_gate_confirm(world: World):
    iid = world.issue(status="resolved", review_policy="require", qa_policy="require")
    result = world.confirm(DEV, iid)  # issues.owner == DEV
    assert result.ok and result.data["status"] == "done", result.to_dict()
    assert result.data["authz_action"] == "issue:confirm_owner"


def test_maintainer_bypass_keeps_cross_gate_confirm(world: World):
    iid = world.issue(status="resolved", review_policy="require", qa_policy="require")
    result = world.confirm(MAINT, iid)
    assert result.ok and result.data["authz_action"] == "issue:confirm_maintainer", result.to_dict()


# ── ⑤ allow_any_developer：放行但不越闸 ────────────────────────────────────


def _anydev_policy(world: World, key: str = "anydev") -> str:
    world.conn.execute(
        "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
        " VALUES (?, ?, 'open', 0, 1)",
        (key, key),
    )
    world.conn.execute(
        "INSERT INTO workflow_transitions"
        " (policy_key, transition_key, from_status, to_status, effect,"
        "  allow_any_developer, require_reason)"
        " SELECT ?, transition_key, from_status, to_status, effect,"
        "        CASE WHEN transition_key = 'resolve_open' OR transition_key LIKE 'confirm_%' THEN 1"
        "             ELSE allow_any_developer END,"
        "        require_reason"
        "   FROM workflow_transitions WHERE policy_key = 'default'",
        (key,),
    )
    world.conn.execute(
        "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
        " SELECT ?, transition_key, role_key FROM workflow_transition_roles"
        "  WHERE policy_key = 'default'",
        (key,),
    )
    world.conn.commit()
    return key


def test_allow_any_developer_permits_unrelated_developer_resolve(world: World):
    key = _anydev_policy(world)
    iid = world.issue(status="open", assignee=DEV, policy_key=key)

    denied_default = world.issue(status="open", assignee=DEV)
    assert world.resolve(DEV2, denied_default).code == "forbidden_role"

    result = world.resolve(DEV2, iid)
    assert result.ok and result.data["status"] == "resolved", result.to_dict()


def test_allow_any_developer_does_not_bypass_gates_on_confirm(world: World):
    key = _anydev_policy(world)
    iid = world.issue(
        status="resolved", assignee=DEV, owner=DEV, policy_key=key,
        review_policy="require", qa_policy="require",
    )
    blocked = world.confirm(DEV2, iid)
    assert not blocked.ok and blocked.code == "invalid_transition", blocked.to_dict()
    assert world.status(iid) == "resolved"

    # 门禁都过了的状态上，any_developer 可以确认（不是 owner / maintainer 也行）
    ready = world.issue(status="accepted", assignee=DEV, owner=DEV, policy_key=key)
    ok = world.confirm(DEV2, ready)
    assert ok.ok and ok.data["status"] == "done", ok.to_dict()
    assert ok.data["authz_action"] == "workflow:confirm:any_developer"


# ── ⑥ 自定义中间状态（effect=normal）────────────────────────────────────


def test_custom_intermediate_status_is_validated_and_usable(world: World):
    world.policy(
        "triaged-policy",
        (
            ("normal_triaged", "open", "triaged", "normal", 0, 0, ("handler",)),
            ("resolve_triaged", "triaged", "resolved", "resolve", 0, 0, ("handler",)),
            ("resolve_open", "open", "resolved", "resolve", 0, 0, ("handler",)),
            ("confirm_resolved", "resolved", "done", "confirm", 0, 0, ("issue_owner",)),
        ),
        statuses=(("triaged", "Triaged", "todo", 0),),
    )
    iid = world.issue(status="triaged", assignee=DEV, policy_key="triaged-policy")

    # 读面：只承诺有写入口的动作（normal 不出现）
    actions = status_policy.actions_for_row(world.conn, world.row(iid))
    assert [item["action"] for item in actions] == ["resolve"]

    result = world.resolve(DEV, iid)
    assert result.ok and result.data["status"] == "resolved", result.to_dict()


def test_normal_effect_cannot_target_builtin_status(world: World):
    world.policy(
        "bad-normal",
        (("normal_bad", "open", "in_progress", "normal", 0, 0, ("handler",)),),
    )
    bad = world.issue(status="open", policy_key="bad-normal")
    with pytest.raises(status_policy.PolicyError) as excinfo:
        status_policy.load_policy_for_row(world.conn, world.row(bad))
    assert excinfo.value.detail["reason"] == "normal_target_builtin"


# ── ⑦ 坏配置 fail closed ─────────────────────────────────────────────────


def _broken_policy(world: World, key: str = "broken") -> str:
    world.raw(
        "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
        " VALUES (?, ?, 'open', 0, 1)",
        (key, key),
    )
    world.raw(
        "INSERT INTO workflow_transitions"
        " (policy_key, transition_key, from_status, to_status, effect,"
        "  allow_any_developer, require_reason)"
        " VALUES (?, 'resolve_ghost', 'open', 'ghost', 'resolve', 0, 0)",
        (key,),
    )
    return key


def test_broken_policy_blocks_resolve_with_config_error(world: World):
    key = _broken_policy(world)
    iid = world.issue(status="open", assignee=DEV, policy_key=key)

    result = world.resolve(DEV, iid)
    assert not result.ok
    assert result.code == status_policy.CODE_WORKFLOW_CONFIG_INVALID
    assert result.http_status == 409
    assert world.status(iid) == "open"

    with pytest.raises(status_policy.PolicyError) as excinfo:
        status_policy.actions_for_row(world.conn, world.row(iid))
    assert excinfo.value.detail["reason"] == "unknown_to_status"


def test_dangling_role_reference_fails_closed(world: World):
    world.raw(
        "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
        " VALUES ('dangling', 'dangling', 'open', 0, 1)"
    )
    world.raw(
        "INSERT INTO workflow_transitions"
        " (policy_key, transition_key, from_status, to_status, effect,"
        "  allow_any_developer, require_reason)"
        " VALUES ('dangling', 'resolve_open', 'open', 'resolved', 'resolve', 0, 0)"
    )
    world.raw(
        "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
        " VALUES ('dangling', 'resolve_open', 'ghost_role')"
    )
    iid = world.issue(status="open", assignee=DEV, policy_key="dangling")
    with pytest.raises(status_policy.PolicyError) as excinfo:
        status_policy.load_policy_for_row(world.conn, world.row(iid))
    assert excinfo.value.detail["reason"] == "dangling_role"


def test_reopen_requires_reason_flag_in_config(world: World):
    world.policy(
        "bad-reopen",
        (
            ("resolve_open", "open", "resolved", "resolve", 0, 0, ("handler",)),
            ("reopen_resolved", "resolved", "reopen", "reopen", 0, 0, ("reviewer",)),
        ),
    )
    iid = world.issue(status="resolved", policy_key="bad-reopen")
    with pytest.raises(status_policy.PolicyError) as excinfo:
        status_policy.load_policy_for_row(world.conn, world.row(iid))
    assert excinfo.value.detail["reason"] == "reopen_require_reason"


# ── ⑧ 双写：assign / create 写 issue_roles ────────────────────────────────


def test_assign_dual_writes_handler_role(world: World):
    result = commands.assign_issue(
        world.cred[MAINT], issue_id=world.issue(status="open", assignee=""), assignee_uid=DEV2
    )
    assert result.ok, result.to_dict()
    iid = result.data["issue_id"]
    stored = world.conn.execute(
        "SELECT assignee_uid FROM issue_roles WHERE issue_id = ? AND role_key = 'handler'",
        (iid,),
    ).fetchone()
    assert stored is not None and stored[0] == DEV2


def test_create_issue_dual_writes_all_roles(world: World):
    result = commands.create_issue(
        world.cred[MAINT],
        project_id=PRJ,
        title="dual write",
        assignee=DEV,
        reviewer_uid=REVIEWER,
        qa_uid=QA_DEV,
    )
    assert result.ok, result.to_dict()
    iid = result.data["issue_id"]
    rows = dict(
        world.conn.execute(
            "SELECT role_key, assignee_uid FROM issue_roles WHERE issue_id = ?", (iid,)
        ).fetchall()
    )
    assert rows["handler"] == DEV
    assert rows["reviewer"] == REVIEWER
    assert rows["qa"] == QA_DEV
    assert rows["issue_owner"] == MAINT  # story_owner 缺省 = 创建者


# ── ⑨ 终态不可作为迁移源（0.6.1 · #436）────────────────────────────────────

#: 一份「合法 + 一条 done 出边」的存量坏策略：open→triaged→resolved→done，
#: 另有一条 done→triaged 的自定义边（写侧已拒，只有手工改库才塞得进来）。
_DONE_EDGE_TRANSITIONS: tuple[tuple[str, str, str, str, int, int, tuple[str, ...]], ...] = (
    ("to_triaged", "open", "triaged", "normal", 0, 0, ("handler",)),
    ("resolve_triaged", "triaged", "resolved", "resolve", 0, 0, ("handler",)),
    ("confirm_resolved", "resolved", "done", "confirm", 0, 0, ("issue_owner",)),
    ("done_back_to_triaged", "done", "triaged", "normal", 0, 0, ("handler",)),
)


def _done_edge_policy(world: World, key: str) -> str:
    return world.policy(
        key,
        _DONE_EDGE_TRANSITIONS,
        statuses=(("triaged", "Triaged", "todo", 0),),
    )


def test_terminal_from_status_edge_is_rejected_on_load(world: World):
    """读侧同源校验：库里有 `from_status=done` 的边 ⇒ `terminal_from_status`（fail closed）。"""
    key = _done_edge_policy(world, "done-edge")
    iid = world.issue(status="done", policy_key=key)
    with pytest.raises(status_policy.PolicyError) as excinfo:
        status_policy.load_policy_for_row(world.conn, world.row(iid))
    assert excinfo.value.code == status_policy.CODE_WORKFLOW_CONFIG_INVALID
    assert excinfo.value.detail["reason"] == "terminal_from_status"
    assert excinfo.value.detail["from_status"] == "done"


def test_normal_transition_from_done_is_already_terminal(world: World):
    """写路径守卫：存量坏策略在 `done` 上执行自定义迁移 ⇒ `already_terminal`（409）。

    先于策略查找判（坏策略也改不了答案），且早于任何写入：状态 / revision / 事件零变化。
    """
    key = _done_edge_policy(world, "done-edge-2")
    iid = world.issue(status="done", policy_key=key, assignee=DEV)
    before = world.row(iid)

    result = commands.normal_transition(
        world.cred[DEV], issue_id=iid, transition_key="done_back_to_triaged", reason="undo"
    )
    assert not result.ok, result.to_dict()
    assert result.code == "already_terminal"
    assert result.http_status == 409

    after = world.row(iid)
    assert after["status"] == "done"
    assert int(after["revision"]) == int(before["revision"])
    assert world.conn.execute("SELECT COUNT(*) FROM domain_events").fetchone()[0] == 0


def test_normal_transition_still_works_from_non_terminal_status(world: World):
    """守卫只挡终态：非终态上的自定义 `effect=normal` 迁移照旧可执行（不回归）。"""
    key = world.policy(
        "good-normal",
        (
            ("to_triaged", "open", "triaged", "normal", 0, 0, ("handler",)),
            ("resolve_triaged", "triaged", "resolved", "resolve", 0, 0, ("handler",)),
            ("confirm_resolved", "resolved", "done", "confirm", 0, 0, ("issue_owner",)),
        ),
        statuses=(("triaged", "Triaged", "todo", 0),),
    )
    iid = world.issue(status="open", policy_key=key, assignee=DEV)

    result = commands.normal_transition(
        world.cred[DEV], issue_id=iid, transition_key="to_triaged", reason="triage it"
    )
    assert result.ok, result.to_dict()
    assert result.data["status"] == "triaged"
    assert world.status(iid) == "triaged"

