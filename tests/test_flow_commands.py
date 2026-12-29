"""``flow/commands.py`` 单测（批 2）。

覆盖卡片验收项：

1. **并发领取** —— 20 轮 × 2 进程同时 claim 同一任务，成功数恒为 1，另一个 409
   ``already_claimed``
2. **幂等重放** —— 同一 ``Idempotency-Key`` 重放 5 次，只产生 1 个 claim / 1 个 delivery
3. **旧 fence** —— 旧租约的写一律 409，新执行者状态不变
4. **验收独立性** —— A 交付、A 的另一个分身验收 ⇒ 403 ``self_acceptance_denied``
5. 每条成功命令写一条 ``domain_events``；冲突码可区分

机器约束（卡片评论）：本文件是**定向**测试，不起 gateway、不跑全量。
"""

from __future__ import annotations

import json
import multiprocessing as mp
import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, db as flow_db, events, gate_results, subjects
from shepherd.flow import lifecycle_actions as la

PRJ = "prj-1"
OWNER = "human-h1"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """一张小世界：一个项目 + 两个 owner 下的三个 agent。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-commands.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    # A 与 A2 同一个 owner（h1）—— 验收独立性的反例；B 属另一个 owner（h2）
    fx.add_account(conn, "agent-a", owner_uid=OWNER)
    fx.add_account(conn, "agent-a2", owner_uid=OWNER)
    fx.add_account(conn, "agent-b", owner_uid="human-h2")
    fx.add_account(conn, OWNER, kind="human")
    # #28 P1 · 归属绑定（owner 与 accounts.owner_uid 一致，版本 1 = 凭据版本）
    fx.bind_agent("agent-a", OWNER)
    fx.bind_agent("agent-a2", OWNER)
    fx.bind_agent("agent-b", "human-h2")
    fx.add_member(conn, "agent-a", "developer")
    fx.add_member(conn, "agent-a2", "maintainer")
    fx.add_member(conn, "agent-b", "maintainer")
    fx.add_member(conn, OWNER, "owner")
    yield SimpleWorld(conn, str(path))
    conn.close()


class SimpleWorld:
    """测试用世界：造 Story / Phase / Task，并提供三条主体的凭据。"""

    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            "agent-a": subjects.Credential(
                "agent-a",
                key_label="k-a",
                device_label="box-a",
                authz_revision=1,
                owner_uid=OWNER,
            ),
            "agent-a2": subjects.Credential(
                "agent-a2", key_label="k-a2", authz_revision=1, owner_uid=OWNER
            ),
            "agent-b": subjects.Credential(
                "agent-b", key_label="k-b", authz_revision=1, owner_uid="human-h2"
            ),
            OWNER: subjects.Credential(OWNER, key_label="k-h", verified=True),
        }
        self._phase_seq = 0

    # ── 造数据 ──────────────────────────────────────────────
    def story(self, title: str = "S") -> str:
        result = commands.create_story(
            self.cred["agent-a"], project_id=PRJ, title=title, content="c"
        )
        assert result.ok, result.to_dict()
        return result.data["story_id"]

    def task(self, story_id: str, *, assignee: str = "", title: str = "T") -> str:
        self._phase_seq += 1
        phase = flow_db.create_phase(story_id, f"P{self._phase_seq}", self._phase_seq)
        task = flow_db.create_task(
            phase.id, story_id, title, sequence=self._phase_seq, assignee=assignee
        )
        return task.id

    def claim(self, uid: str, task_id: str, **kwargs) -> commands.CommandResult:
        return commands.claim(self.cred[uid], task_id=task_id, lease_seconds=120, **kwargs)

    def lease_expiry(self, mode: str = "lazy") -> None:
        """项目级 claim_lease_expiry 开关（0.6.0 · #408：``off`` 默认 / ``lazy`` 懒清理）。"""
        self.conn.execute(
            "UPDATE projects SET claim_lease_expiry = ? WHERE id = ?", (mode, PRJ)
        )
        self.conn.commit()

    def start(self, story_id: str, *, uid: str = "agent-b") -> commands.CommandResult:
        """绑主 Flow 后把 Story 推进到 in_progress（#46 之后 complete 的前置）。"""
        bound = commands.bind_flow(
            self.cred["agent-a2"], issue_id=story_id, flow="coding-flow"
        )
        assert bound.ok, bound.to_dict()
        started = commands.start(self.cred[uid], story_id=story_id)
        assert started.ok, started.to_dict()
        return started

    def deliver(self, uid: str, task_id: str, fence: int, **kwargs) -> commands.CommandResult:
        return commands.submit_delivery(
            self.cred[uid],
            task_id=task_id,
            fence=fence,
            artifacts=[{"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}],
            **kwargs,
        )

    # ── 查数据 ──────────────────────────────────────────────
    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row:
        row = self.conn.execute(sql, params).fetchone()
        assert row is not None, sql
        return row

    def count(self, sql: str, params: tuple = ()) -> int:
        return int(self.conn.execute(sql, params).fetchone()[0])


# ── 七条命令：端到端 ────────────────────────────────────────────────────


def test_seven_commands_happy_path_and_events(world):
    story_id = world.story()
    world.start(story_id)
    task_id = world.task(story_id)

    dispatched = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="agent-a")
    assert dispatched.ok, dispatched.to_dict()
    assert dispatched.data["assignee"] == "agent-a"

    claimed = world.claim("agent-a", task_id)
    assert claimed.ok and claimed.http_status == 201
    fence = claimed.data["fence"]
    assert fence == 1
    assert world.one("SELECT status FROM flow_tasks WHERE id = ?", (task_id,))["status"] == "in_progress"

    delivered = world.deliver("agent-a", task_id, fence)
    assert delivered.ok and delivered.http_status == 201
    assert delivered.data["evidence_level"] == "verified"

    accepted = commands.accept(world.cred["agent-b"], delivery_id=delivered.data["delivery_id"])
    assert accepted.ok, accepted.to_dict()
    assert accepted.data["verdict"] == "pass"
    task_row = world.one("SELECT status, verified_delivery_id FROM flow_tasks WHERE id = ?", (task_id,))
    assert task_row["status"] == "resolved"  # 执行完成 = resolved（036 阶段 4）
    assert task_row["verified_delivery_id"] == delivered.data["delivery_id"]

    completed = commands.complete(world.cred["agent-b"], story_id=story_id)
    assert completed.ok, completed.to_dict()
    # 036 上线前补口：完成落点是 resolved（执行完成、等待完成确认），不再是 done。
    assert completed.data["status"] == "resolved"
    assert completed.data["changed"] is True
    assert "done" not in completed.data["status"]
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "resolved"

    archived = commands.archive(world.cred[OWNER], story_id=story_id, reason="验收通过")
    assert archived.ok, archived.to_dict()
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "archived"

    actions = [e.action for e in events.list_after(0, conn=world.conn)]
    assert actions == [
        "story.created",
        "issue.flow_bound",
        "issue.started",
        "task.dispatched",
        "task.claimed",
        # 0.4.0 First Owner：首次 claim 顺带把无经办人的 Issue 指派给领取者
        "issue.first_owner_set",
        "issue.assigned",
        "delivery.submitted",
        "acceptance.decided",
        # 0.4.0 门禁默认关：resolved 时补记 review/qa 两条跳过留痕
        "issue.gate_skipped",
        "issue.gate_skipped",
        "issue.resolved",
        "story.completed",  # deprecated alias（0.1.x 兼容期，0.2 删除）
        "story.archived",
    ]


def test_create_story_requires_project_membership(world):
    world.conn.execute("DELETE FROM project_members WHERE uid = 'agent-a2'")
    world.conn.commit()
    result = commands.create_story(world.cred["agent-a2"], project_id=PRJ, title="X")
    assert result.ok is False
    assert result.code == subjects.CODE_FORBIDDEN_PROJECT
    assert result.http_status == 403


def test_create_story_unknown_project_is_indistinguishable_from_forbidden(world):
    """不存在与无权限**不区分**（避免探测）：命令层一律 ``forbidden_project``，
    接口层再统一映射成 404（设计 §12「项目不可见与不存在统一 404」）。"""
    result = commands.create_story(world.cred["agent-a"], project_id="prj-missing", title="X")
    assert result.code == subjects.CODE_FORBIDDEN_PROJECT
    assert result.http_status == 403


def test_dispatch_rejects_unknown_target(world):
    story_id = world.story()
    task_id = world.task(story_id)
    result = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="ghost")
    assert result.code == commands.CODE_INVALID_ARGUMENT


# ── ① 并发领取：20 轮 × 2 进程 ──────────────────────────────────────────


def _claim_worker(db_path: str, task_id: str, uid: str, barrier, queue) -> None:
    """子进程：连自己的连接 → 与对手同点起跑 → 领取 → 回传结果。"""
    conn = sqlite3.connect(
        f"file:{db_path}?mode=rw", uri=True, timeout=30.0, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    # 归属级要拿「凭据登记的 owner」跟绑定行比：两个竞争者的 owner 不同（夹具如此），
    # 所以这里按 uid 取，不要一律填 OWNER —— 否则先撞 owner_mismatch，验不到并发。
    owner = {"agent-a": OWNER, "agent-b": "human-h2"}[uid]
    try:
        barrier.wait(timeout=60)
        result = commands.claim(
            subjects.Credential(uid, authz_revision=1, owner_uid=owner),
            task_id=task_id,
            lease_seconds=120,
            conn=conn,
        )
        queue.put((uid, result.ok, result.code, result.http_status))
    finally:
        conn.close()


def test_concurrent_claim_only_one_wins(world):
    ctx = mp.get_context("fork")
    story_id = world.story("并发领取")
    rounds = 20
    for index in range(rounds):
        task_id = world.task(story_id, title=f"T{index}")
        barrier = ctx.Barrier(2)
        queue = ctx.Queue()
        procs = [
            ctx.Process(target=_claim_worker, args=(world.path, task_id, uid, barrier, queue))
            for uid in ("agent-a", "agent-b")
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=60)
            assert proc.exitcode == 0, f"round {index}: worker 崩了 exitcode={proc.exitcode}"
        results = [queue.get(timeout=30), queue.get(timeout=30)]

        winners = [item for item in results if item[1]]
        assert len(winners) == 1, f"round {index}: {results}"
        losers = [item for item in results if not item[1]]
        assert losers[0][2] == commands.CODE_ALREADY_CLAIMED, f"round {index}: {results}"
        assert losers[0][3] == 409

        assert world.count(
            "SELECT COUNT(*) FROM task_claims WHERE task_id = ? AND state = 'active'", (task_id,)
        ) == 1


# ── ② 幂等重放 ──────────────────────────────────────────────────────────


def test_idempotent_claim_replay_five_times(world):
    story_id = world.story("幂等")
    task_id = world.task(story_id)
    first = world.claim("agent-a", task_id, idempotency_key="idem-claim-fixed")
    assert first.ok and first.replayed is False
    keys = [first.data["claim_id"], first.data["fence"]]
    replays = [
        world.claim("agent-a", task_id, idempotency_key="idem-claim-fixed") for _ in range(4)
    ]
    for replay in replays:
        assert replay.ok is True
        assert replay.replayed is True
        assert replay.data["claim_id"] == first.data["claim_id"]
    assert world.count("SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (task_id,)) == 1
    assert world.count(
        "SELECT COUNT(*) FROM idempotency_keys WHERE key = 'idem-claim-fixed'"
    ) == 1
    assert keys[1] == 1


def test_idempotent_key_with_different_body_is_mismatch(world):
    story_id = world.story("幂等冲突")
    task_id = world.task(story_id)
    assert world.claim("agent-a", task_id, idempotency_key="idem-shared").ok
    other = commands.claim(
        world.cred["agent-a"],
        task_id=task_id,
        lease_seconds=300,  # 同一把键、不同请求体
        idempotency_key="idem-shared",
    )
    assert other.ok is False
    assert other.code == commands.CODE_IDEMPOTENCY_MISMATCH
    assert other.http_status == 409


def test_idempotent_delivery_replay_five_times(world):
    story_id = world.story("交付幂等")
    task_id = world.task(story_id)
    fence = world.claim("agent-a", task_id).data["fence"]
    first = world.deliver("agent-a", task_id, fence, idempotency_key="idem-delivery-fixed")
    assert first.ok
    for _ in range(4):
        replay = world.deliver("agent-a", task_id, fence, idempotency_key="idem-delivery-fixed")
        assert replay.ok is True
        assert replay.data["delivery_id"] == first.data["delivery_id"]
    assert world.count(
        "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (task_id,)
    ) == 1


# ── ③ 旧 fence ──────────────────────────────────────────────────────────


def test_old_fence_is_rejected_and_new_holder_untouched(world):
    # 0.6.0 · #408：本例断言「租约过期 ⇒ 换人领取时旧 claim 落 expired」的懒清理旧语义，
    # 现为显式 opt-in 的 claim_lease_expiry='lazy'（默认 off 见 tests/test_claim_lease_expiry.py）
    world.lease_expiry("lazy")
    story_id = world.story("旧 fence")
    task_id = world.task(story_id)
    t0 = 1_800_000_000_000
    first = world.claim("agent-a", task_id, now_ms=t0)
    assert first.ok and first.data["fence"] == 1

    # 租约过期后换人领取：fence 单调 +1，旧 claim 落 expired
    second = world.claim("agent-b", task_id, now_ms=t0 + 121_000)
    assert second.ok, second.to_dict()
    assert second.data["fence"] == 2
    assert world.one(
        "SELECT state FROM task_claims WHERE claim_id = ?", (first.data["claim_id"],)
    )["state"] == "expired"

    stale = world.deliver("agent-a", task_id, first.data["fence"], now_ms=t0 + 130_000)
    assert stale.ok is False
    assert stale.code == commands.CODE_STALE_FENCE, stale.to_dict()
    assert stale.http_status == 409

    assert world.count(
        "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (task_id,)
    ) == 0
    task_row = world.one("SELECT status, verified_delivery_id FROM flow_tasks WHERE id = ?", (task_id,))
    assert task_row["status"] == "in_progress"
    assert task_row["verified_delivery_id"] == ""
    assert world.one(
        "SELECT state FROM task_claims WHERE claim_id = ?", (second.data["claim_id"],)
    )["state"] == "active"


def test_expired_lease_blocks_delivery_and_reopens_task(world):
    # 0.6.0 · #408：本例断言「过租交付 409 lease_expired + 任务解锁」的懒清理旧语义，
    # 现为显式 opt-in 的 claim_lease_expiry='lazy'（默认 off 见 tests/test_claim_lease_expiry.py）
    world.lease_expiry("lazy")
    story_id = world.story("租约过期")
    task_id = world.task(story_id)
    t0 = 1_800_000_000_000
    claimed = world.claim("agent-a", task_id, now_ms=t0)
    late = world.deliver("agent-a", task_id, claimed.data["fence"], now_ms=t0 + 121_000)
    assert late.ok is False
    assert late.code == commands.CODE_LEASE_EXPIRED, late.to_dict()
    assert world.one(
        "SELECT state FROM task_claims WHERE claim_id = ?", (claimed.data["claim_id"],)
    )["state"] == "expired"
    assert world.one("SELECT status FROM flow_tasks WHERE id = ?", (task_id,))["status"] == "open"


def test_delivery_without_claim_is_no_active_claim(world):
    story_id = world.story("无领取")
    task_id = world.task(story_id, assignee="agent-a")
    result = world.deliver("agent-a", task_id, 1)
    assert result.code == commands.CODE_NO_ACTIVE_CLAIM
    assert result.http_status == 409


def test_delivery_requires_content_hash(world):
    story_id = world.story("无哈希")
    task_id = world.task(story_id)
    fence = world.claim("agent-a", task_id).data["fence"]
    result = commands.submit_delivery(
        world.cred["agent-a"],
        task_id=task_id,
        fence=fence,
        artifacts=[{"kind": "build", "uri": "s3://bucket/app.apk"}],
    )
    assert result.code == commands.CODE_INVALID_ARGUMENT


# ── ④ 验收独立性（owner 级）────────────────────────────────────────────


def test_self_acceptance_denied_across_incarnations(world):
    """A 交付、A 的另一个分身（同 owner）验收 ⇒ 403 self_acceptance_denied。"""
    story_id = world.story("自验")
    task_id = world.task(story_id)
    fence = world.claim("agent-a", task_id).data["fence"]
    delivery_id = world.deliver("agent-a", task_id, fence).data["delivery_id"]

    denied = commands.accept(world.cred["agent-a2"], delivery_id=delivery_id)
    assert denied.ok is False
    assert denied.code == commands.CODE_SELF_ACCEPTANCE_DENIED
    assert denied.http_status == 403
    assert world.count(
        "SELECT COUNT(*) FROM acceptance_tasks WHERE delivery_id = ?", (delivery_id,)
    ) == 0

    allowed = commands.accept(world.cred["agent-b"], delivery_id=delivery_id)
    assert allowed.ok is True
    assert allowed.data["verdict"] == "pass"


def test_acceptance_verdict_is_not_overwritable(world):
    story_id = world.story("结论不可覆盖")
    task_id = world.task(story_id)
    fence = world.claim("agent-a", task_id).data["fence"]
    delivery_id = world.deliver("agent-a", task_id, fence).data["delivery_id"]
    assert commands.accept(world.cred["agent-b"], delivery_id=delivery_id).ok
    again = commands.accept(world.cred["agent-b"], delivery_id=delivery_id, verdict="reject")
    assert again.code == commands.CODE_ACCEPTANCE_CLOSED
    assert again.http_status == 409


def test_reject_clears_verified_delivery(world):
    story_id = world.story("退回")
    task_id = world.task(story_id)
    fence = world.claim("agent-a", task_id).data["fence"]
    delivery_id = world.deliver("agent-a", task_id, fence).data["delivery_id"]
    rejected = commands.accept(world.cred["agent-b"], delivery_id=delivery_id, verdict="reject")
    assert rejected.ok is True
    assert world.one("SELECT state FROM delivery_manifests WHERE delivery_id = ?", (delivery_id,))[
        "state"
    ] == "rejected"
    assert world.one(
        "SELECT verified_delivery_id FROM flow_tasks WHERE id = ?", (task_id,)
    )["verified_delivery_id"] == ""


# ── 冲突码可分：依赖 / 版本 ─────────────────────────────────────────────


def test_dependency_unmet(world):
    story_id = world.story("依赖")
    upstream = world.task(story_id, title="upstream")
    downstream = world.task(story_id, title="downstream")
    world.conn.execute(
        "INSERT INTO task_dependencies (task_id, depends_on, created_at_ms) VALUES (?, ?, 1)",
        (downstream, upstream),
    )
    world.conn.commit()
    blocked = world.claim("agent-a", downstream)
    assert blocked.ok is False
    assert blocked.code == commands.CODE_DEPENDENCY_UNMET
    assert blocked.data["pending"] == [upstream]

    # 上游 done 之后可领
    world.conn.execute("UPDATE flow_tasks SET status = 'done' WHERE id = ?", (upstream,))
    world.conn.commit()
    assert world.claim("agent-a", downstream).ok is True


def test_version_conflict(world):
    story_id = world.story("版本")
    task_id = world.task(story_id)
    result = world.claim("agent-a", task_id, expected_revision=7)
    assert result.code == commands.CODE_VERSION_CONFLICT
    assert result.http_status == 409
    assert result.data["current_revision"] == 0


# ── 门禁：完成判定只问一次（关闭态放行 / 启用态拦）────────────────────


def test_complete_passes_when_gate_disabled(world):
    story_id = world.story("门禁关闭")
    world.start(story_id)
    task_id = world.task(story_id)
    # 执行侧先收口（Task 完成后守卫才放行进 resolved）
    world.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task_id,))
    world.conn.commit()
    result = commands.complete(world.cred["agent-b"], story_id=story_id)
    assert result.ok is True
    # 发布门禁关闭 ⇒ 空真放行；没有声明联调 Gate ⇒ gate_mode=none（不伪造 pass）
    assert result.data["gate_mode"] == "none"
    assert result.data["status"] == "resolved"


def test_complete_blocked_when_gate_enforced(world):
    # ``gate_policy`` 由 024 的运行时落地（ensure_schema）建好 —— 空表 = 全关，
    # 所以「开闸」就是插一行 enforce=1。**不再自己拼一张简化表**：那张表与 024 的
    # 真实列（updated_at_ms / updated_by NOT NULL）打架，CREATE IF NOT EXISTS 会
    # 变成空操作，随后 INSERT 撞 NOT NULL。
    world.conn.execute(
        "INSERT INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
        "VALUES (?, 1, 1, 'tester')",
        (PRJ,),
    )
    world.conn.commit()
    story_id = world.story("门禁启用")
    world.start(story_id)
    task_id = world.task(story_id)
    # 执行侧先收口：resolved 守卫通过，剩下的唯一障碍是门禁自己的判定。
    # （守卫顺序见 ADR「完成守卫先判后签」：未完成的 Task 会先被
    #   ``require_resolution_ready`` 拦成 tasks_not_resolved，不再走到门禁。）
    world.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task_id,))
    world.conn.commit()
    result = commands.complete(world.cred["agent-b"], story_id=story_id)
    assert result.ok is False
    assert result.code == commands.CODE_GATE_BLOCKED
    assert result.http_status == 409
    # 已完成任务既无进度日志、也无交付 ⇒ 证据面 blocker
    assert "missing_evidence" in result.data["blocker_codes"]
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "in_progress"


def test_complete_unfinished_task_comes_before_gate(world):
    """未完成的 Task 先撞 ``require_resolution_ready``，不签发/不消费门禁 token。"""
    world.conn.execute(
        "INSERT INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
        "VALUES (?, 1, 1, 'tester')",
        (PRJ,),
    )
    world.conn.commit()
    story_id = world.story("先判后签")
    world.start(story_id)
    world.task(story_id)  # 未完成
    result = commands.complete(world.cred["agent-b"], story_id=story_id)
    assert result.ok is False
    assert result.code == gate_results.CODE_TASKS_NOT_RESOLVED
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "in_progress"
    tokens = world.conn.execute(
        "SELECT COUNT(*) FROM gate_tokens WHERE issue_id = ?", (story_id,)
    ).fetchone()[0]
    assert tokens == 0, "被拒的完成不得签发 gate_token"


# ── 归档权限 ────────────────────────────────────────────────────────────


def test_archive_requires_maintainer_and_human_authorization(world):
    story_id = world.story("归档权限")
    # #110 起 story:archive 最低角色是 maintainer：developer（agent-a）仍 403。
    denied = commands.archive(world.cred["agent-a"], story_id=story_id)
    assert denied.code == subjects.CODE_FORBIDDEN_ROLE
    assert denied.http_status == 403
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "open"
    # 角色门过了之后，非终态提前归档仍必须由人类发起（agent-b 是 maintainer）。
    by_agent = commands.archive(world.cred["agent-b"], story_id=story_id)
    assert by_agent.code == la.CODE_HUMAN_AUTHORIZATION_REQUIRED
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "open"
    # 037 卡 2：归档 = 收纳，不代表完成 —— 非终态提前归档必须由人类发起；
    # 归档后 status 仍是 archived，archived_from_status 如实记录原状态。
    archived = commands.archive(world.cred[OWNER], story_id=story_id)
    assert archived.ok is True
    assert archived.data["archived_from_status"] == "open"
    assert world.one("SELECT status FROM issues WHERE id = ?", (story_id,))["status"] == "archived"


# ── 撤权：在途 claim 标 revoked ─────────────────────────────────────────


def test_revoke_claims_marks_in_flight_claims_revoked(world):
    story_id = world.story("撤权")
    task_one = world.task(story_id, title="T1")
    task_two = world.task(story_id, title="T2")
    assert world.claim("agent-a", task_one).ok
    assert world.claim("agent-a", task_two).ok

    result = commands.revoke_claims("agent-a", actor_uid="human-h1", note="账号停用")
    assert result.ok is True
    assert result.data["count"] == 2
    assert world.count(
        "SELECT COUNT(*) FROM task_claims WHERE uid = 'agent-a' AND state = 'revoked'"
    ) == 2
    assert world.count(
        "SELECT COUNT(*) FROM flow_tasks WHERE id IN (?, ?) AND status = 'open'",
        (task_one, task_two),
    ) == 2
    # 新执行者可以接手（撤权释放租约，不阻塞）
    assert world.claim("agent-b", task_one).ok is True


def test_release_claim_by_self_then_other_can_claim(world):
    story_id = world.story("释放")
    task_id = world.task(story_id)
    claim = world.claim("agent-a", task_id)
    released = commands.release_claim(
        world.cred["agent-a"], claim_id=claim.data["claim_id"], reason="released"
    )
    assert released.ok, released.to_dict()
    assert world.one("SELECT status FROM flow_tasks WHERE id = ?", (task_id,))["status"] == "open"
    assert world.claim("agent-b", task_id).data["fence"] == 2


def test_release_claim_by_other_subject_is_denied(world):
    story_id = world.story("代释放")
    task_id = world.task(story_id)
    claim = world.claim("agent-a", task_id)
    denied = commands.release_claim(
        world.cred["agent-b"], claim_id=claim.data["claim_id"], reason="released"
    )
    assert denied.ok is False
    assert denied.http_status in (403, 409)


# ── 迁移前置：缺表显式失败，不静默降级 ─────────────────────────────────


def test_missing_migration_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent.db"))
    conn = fx.make_db(tmp_path / "legacy.db")
    # ensure_schema 现在会**自己**落地契约层（023/025/026 的部署缺口修复，037 起
    # ``create_issue`` 无条件自愈）⇒ 「迁移未装」的老库形态得**关掉自愈**再拆表，
    # 否则缺表判据根本没机会触发（本用例守的是命令层前置检查，不是自愈）。
    monkeypatch.setattr(flow_db, "ensure_schema", lambda *a, **k: None)
    conn.executescript("DROP TABLE project_members; DROP TABLE domain_events;")
    conn.commit()
    result = commands.create_story(
        subjects.Credential("agent-a", authz_revision=1, owner_uid=OWNER),
        project_id=PRJ,
        title="X",
        conn=conn,
    )
    conn.close()
    assert result.ok is False
    assert result.code == commands.CODE_INTERNAL_ERROR
    assert "023" in result.data["message"]


# ── start_run：登记一次执行（只写 runs）────────────────────────────────


def test_start_run_registers_a_running_row_and_emits_event(world):
    story_id = world.story("开跑")
    task_id = world.task(story_id)
    t0 = 1_900_000_000_000
    claimed = world.claim("agent-a", task_id, now_ms=t0)
    assert claimed.ok, claimed.to_dict()
    fence = claimed.data["fence"]

    started = commands.start_run(
        world.cred["agent-a"],
        claim_id=claimed.data["claim_id"],
        fence=fence,
        branch="task/x/r-run-1",
        device_label="box-a",
        now_ms=t0 + 1_000,
    )

    assert started.ok, started.to_dict()
    assert started.http_status == 201
    row = world.one("SELECT * FROM runs WHERE run_id = ?", (started.data["run_id"],))
    assert row["task_id"] == task_id
    assert row["claim_id"] == claimed.data["claim_id"]
    assert row["fence"] == fence
    assert row["uid"] == "agent-a"
    assert row["branch"] == "task/x/r-run-1"
    assert row["device_label"] == "box-a"
    assert row["state"] == "running"
    # 服务端时间：开跑即打一次心跳，两者相等
    assert row["started_at_ms"] == row["heartbeat_at_ms"] == t0 + 1_000
    assert row["stop_confirmed_at_ms"] is None
    assert row["ended_at_ms"] is None

    actions = [event.action for event in events.list_after(0, conn=world.conn)]
    assert actions[-1] == "run.started"
    # 只写 runs：任务状态与 revision 归 claim 管，开跑不动它
    task_row = world.one("SELECT status, revision FROM flow_tasks WHERE id = ?", (task_id,))
    assert task_row["status"] == "in_progress"
    assert task_row["revision"] == 1


def test_start_run_with_stale_fence_writes_nothing(world):
    story_id = world.story("开跑旧 fence")
    task_id = world.task(story_id)
    first = world.claim("agent-a", task_id)
    assert first.ok

    stale = commands.start_run(
        world.cred["agent-a"],
        claim_id=first.data["claim_id"],
        fence=int(first.data["fence"]) + 1,
        branch="task/x/r-run-1",
    )
    assert stale.ok is False
    assert stale.code == commands.CODE_STALE_FENCE
    assert stale.http_status == 409
    assert world.count("SELECT COUNT(*) FROM runs") == 0


def test_start_run_after_lease_expiry_is_lease_expired(world):
    # 0.6.0 · #408：本例断言「租约过期 ⇒ start_run 409 lease_expired」的懒清理旧语义，
    # 现为显式 opt-in 的 claim_lease_expiry='lazy'（默认 off 见 tests/test_claim_lease_expiry.py）
    world.lease_expiry("lazy")
    story_id = world.story("开跑过期")
    task_id = world.task(story_id)
    t0 = 1_900_000_000_000
    claimed = world.claim("agent-a", task_id, now_ms=t0)

    late = commands.start_run(
        world.cred["agent-a"],
        claim_id=claimed.data["claim_id"],
        fence=claimed.data["fence"],
        branch="task/x/r-run-1",
        now_ms=t0 + 121_000,
    )
    assert late.ok is False
    assert late.code == commands.CODE_LEASE_EXPIRED
    assert late.http_status == 409
    assert world.count("SELECT COUNT(*) FROM runs") == 0
    assert world.one(
        "SELECT state FROM task_claims WHERE claim_id = ?", (claimed.data["claim_id"],)
    )["state"] == "expired"


def test_start_run_after_release_is_no_active_claim(world):
    story_id = world.story("开跑无领取")
    task_id = world.task(story_id)
    claimed = world.claim("agent-a", task_id)
    assert commands.release_claim(
        world.cred["agent-a"], claim_id=claimed.data["claim_id"], reason="released"
    ).ok

    result = commands.start_run(
        world.cred["agent-a"],
        claim_id=claimed.data["claim_id"],
        fence=claimed.data["fence"],
        branch="task/x/r-run-1",
    )
    assert result.code == commands.CODE_NO_ACTIVE_CLAIM
    assert result.http_status == 409
    assert world.count("SELECT COUNT(*) FROM runs") == 0


def test_start_run_is_idempotent_on_the_same_key(world):
    story_id = world.story("开跑幂等")
    task_id = world.task(story_id)
    claimed = world.claim("agent-a", task_id)
    kwargs = {
        "claim_id": claimed.data["claim_id"],
        "fence": claimed.data["fence"],
        "branch": "task/x/r-run-1",
        "idempotency_key": "idem-run-fixed",
    }
    first = commands.start_run(world.cred["agent-a"], **kwargs)
    assert first.ok and first.replayed is False

    replay = commands.start_run(world.cred["agent-a"], **kwargs)
    assert replay.ok is True
    assert replay.replayed is True
    assert replay.data["run_id"] == first.data["run_id"]
    assert world.count("SELECT COUNT(*) FROM runs") == 1


def test_start_run_by_another_subject_is_denied(world):
    story_id = world.story("开跑越权")
    task_id = world.task(story_id)
    claimed = world.claim("agent-a", task_id)

    denied = commands.start_run(
        world.cred["agent-b"],
        claim_id=claimed.data["claim_id"],
        fence=claimed.data["fence"],
        branch="task/x/r-run-1",
    )
    assert denied.ok is False
    assert denied.code == subjects.CODE_NOT_TASK_RESPONSIBLE
    assert denied.http_status == 403
    assert world.count("SELECT COUNT(*) FROM runs") == 0


# ── 四态跟随 assignee（#539）：open → assigned / assigned → open / in_progress 不动 ──


def test_dispatch_moves_an_open_task_to_assigned_and_keeps_in_progress(world):
    story_id = world.story()
    world.start(story_id)
    task_id = world.task(story_id)

    dispatched = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="agent-a")
    assert dispatched.ok, dispatched.to_dict()
    assert dispatched.data["changed"] is True
    row = world.one("SELECT status, assignee FROM flow_tasks WHERE id = ?", (task_id,))
    assert (row["status"], row["assignee"]) == ("assigned", "agent-a")

    # 同一个人再派一次、状态已一致 ⇒ 幂等 no-op（不涨 revision）
    again = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="agent-a")
    assert again.ok and again.data["changed"] is False
    assert again.revision == dispatched.revision

    # in_progress：只换人，不推状态机
    world.conn.execute("UPDATE flow_tasks SET status = 'in_progress' WHERE id = ?", (task_id,))
    world.conn.commit()
    switched = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="agent-a2")
    assert switched.ok, switched.to_dict()
    row = world.one("SELECT status, assignee FROM flow_tasks WHERE id = ?", (task_id,))
    assert (row["status"], row["assignee"]) == ("in_progress", "agent-a2")


def test_dispatch_heals_a_legacy_open_task_that_already_has_an_assignee(world):
    """旧数据里 ``open + assignee`` 的不一致行：再派同一个人 ⇒ 扶正成 ``assigned``。"""
    story_id = world.story()
    world.start(story_id)
    task_id = world.task(story_id)
    world.conn.execute(
        "UPDATE flow_tasks SET status = 'open', assignee = 'agent-a' WHERE id = ?", (task_id,)
    )
    world.conn.commit()

    healed = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="agent-a")

    assert healed.ok and healed.data["changed"] is True
    row = world.one("SELECT status, assignee FROM flow_tasks WHERE id = ?", (task_id,))
    assert (row["status"], row["assignee"]) == ("assigned", "agent-a")


def test_decline_clears_an_assigned_task_back_to_open(world):
    story_id = world.story()
    world.start(story_id)
    task_id = world.task(story_id)
    dispatched = commands.dispatch(world.cred["agent-b"], task_id=task_id, to_uid="agent-a")
    assert dispatched.ok, dispatched.to_dict()

    declined = commands.decline(world.cred["agent-a"], task_id=task_id, reason="not mine")

    assert declined.ok, declined.to_dict()
    row = world.one("SELECT status, assignee FROM flow_tasks WHERE id = ?", (task_id,))
    assert (row["status"], row["assignee"]) == ("open", "")


def test_decline_on_an_in_progress_task_keeps_the_status(world):
    story_id = world.story()
    world.start(story_id)
    task_id = world.task(story_id)
    world.conn.execute(
        "UPDATE flow_tasks SET status = 'in_progress', assignee = 'agent-a' WHERE id = ?",
        (task_id,),
    )
    world.conn.commit()

    declined = commands.decline(world.cred["agent-a"], task_id=task_id, reason="not mine")

    assert declined.ok, declined.to_dict()
    row = world.one("SELECT status, assignee FROM flow_tasks WHERE id = ?", (task_id,))
    assert (row["status"], row["assignee"]) == ("in_progress", "")


# ── 0.8.2 · #540 · Issue 层 assigned 状态（投影写手 + 触发点）──────────────


def _mk_issue(world, tasks, **kwargs):
    """真实命令建 Issue + 一个 Phase + 若干 Task（tasks 形如 ``[(title, assignee)]``）。"""
    created = commands.create_issue(
        world.cred["agent-b"],
        project_id=PRJ,
        title="A",
        content="c",
        phases=[{"title": "P1", "tasks": [{"title": t, "assignee": a} for t, a in tasks]}],
        **kwargs,
    )
    assert created.ok, created.to_dict()
    iid = str(created.data["issue_id"])
    return created, iid, [str(row["task_id"]) for row in created.data["tasks"]]


def _issue_status(world, iid: str) -> str:
    return str(world.one("SELECT status FROM issues WHERE id = ?", (iid,))["status"])


def _task_status(world, tid: str) -> str:
    return str(world.one("SELECT status FROM flow_tasks WHERE id = ?", (tid,))["status"])


def _projected(world, iid: str) -> list[dict]:
    return [
        json.loads(row["payload_json"])
        for row in world.conn.execute(
            "SELECT payload_json FROM domain_events WHERE action = 'issue.status_projected'"
            " AND resource_id = ? ORDER BY id",
            (iid,),
        ).fetchall()
    ]


def test_540_create_issue_born_assigned_when_task_has_assignee(world):
    created, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    assert created.data["status"] == "assigned"
    assert _issue_status(world, iid) == "assigned"
    assert _task_status(world, tids[0]) == "assigned"
    assert created.data["tasks"][0]["status"] == "assigned"
    # 出生态直接按聚合算 ⇒ 不经过投影写手，不产生 issue.status_projected 事件
    assert _projected(world, iid) == []

    # issue 级 assignee 级联到任务 ⇒ 同样 born assigned
    created2 = commands.create_issue(
        world.cred["agent-b"],
        project_id=PRJ,
        title="B",
        content="c",
        assignee="agent-a",
        phases=[{"title": "P1", "tasks": [{"title": "T1"}]}],
    )
    assert created2.ok, created2.to_dict()
    assert created2.data["status"] == "assigned"
    assert _task_status(world, str(created2.data["tasks"][0]["task_id"])) == "assigned"


def test_540_create_issue_without_assignee_stays_open(world):
    created, iid, tids = _mk_issue(world, [("T1", "")])
    assert created.data["status"] == "open"
    assert _issue_status(world, iid) == "open"
    assert _task_status(world, tids[0]) == "open"


def test_540_append_task_with_assignee_projects_open_to_assigned(world):
    sid = world.story()
    r = commands.append_task(world.cred["agent-b"], issue_id=sid, title="T", assignee="agent-a")
    assert r.ok, r.to_dict()
    assert r.data["status"] == "assigned"
    assert r.data["issue_status"] == "assigned"
    assert _issue_status(world, sid) == "assigned"
    assert _projected(world, sid) == [
        {
            "trigger": "append_task",
            "from_status": "open",
            "to_status": "assigned",
            "task_id": r.data["task_id"],
            "task_key": r.data["task_key"],
        }
    ]

    sid2 = world.story()
    r2 = commands.append_task(world.cred["agent-b"], issue_id=sid2, title="T")
    assert r2.ok, r2.to_dict()
    assert r2.data["issue_status"] == "open"
    assert _issue_status(world, sid2) == "open"


def test_540_append_task_on_reopen_issue_keeps_reopen(world):
    sid = world.story()
    world.conn.execute("UPDATE issues SET status = 'reopen' WHERE id = ?", (sid,))
    world.conn.commit()
    r = commands.append_task(world.cred["agent-b"], issue_id=sid, title="T", assignee="agent-a")
    assert r.ok, r.to_dict()
    assert r.data["issue_status"] == "reopen"
    assert _issue_status(world, sid) == "reopen"
    assert _projected(world, sid) == []


def test_540_reassign_and_dispatch_project_open_to_assigned(world):
    sid = world.story()
    tid = world.task(sid)
    r = commands.reassign(world.cred["agent-b"], task_id=tid, to_uid="agent-a")
    assert r.ok, r.to_dict()
    assert _task_status(world, tid) == "assigned"
    assert _issue_status(world, sid) == "assigned"
    assert _projected(world, sid)[-1]["trigger"] == "reassign"

    sid2 = world.story()
    tid2 = world.task(sid2)
    d = commands.dispatch(world.cred["agent-b"], task_id=tid2, to_uid="agent-a")
    assert d.ok, d.to_dict()
    assert _task_status(world, tid2) == "assigned"
    assert _issue_status(world, sid2) == "assigned"
    assert _projected(world, sid2)[-1]["trigger"] == "dispatch"


def test_540_withdraw_and_decline_project_back_by_aggregate(world):
    _, iid, tids = _mk_issue(world, [("T1", "agent-a"), ("T2", "agent-a")])
    assert _issue_status(world, iid) == "assigned"

    # 撤回其中一个：还有另一个 assigned ⇒ issue 仍 assigned
    w = commands.reassign(world.cred["agent-b"], task_id=tids[0], to_uid="")
    assert w.ok, w.to_dict()
    assert _task_status(world, tids[0]) == "open"
    assert _issue_status(world, iid) == "assigned"

    # 剩余一个被 decline ⇒ issue 回 open
    d = commands.decline(world.cred["agent-a"], task_id=tids[1], reason="nope")
    assert d.ok, d.to_dict()
    assert _task_status(world, tids[1]) == "open"
    assert _issue_status(world, iid) == "open"
    last = _projected(world, iid)[-1]
    assert (last["trigger"], last["from_status"], last["to_status"]) == (
        "decline",
        "assigned",
        "open",
    )


def test_540_claim_projects_to_in_progress_from_open_and_assigned(world):
    sid = world.story()
    tid = world.task(sid)
    c = world.claim("agent-a", tid)
    assert c.ok, c.to_dict()
    assert _task_status(world, tid) == "in_progress"
    assert _issue_status(world, sid) == "in_progress"
    assert _projected(world, sid)[-1]["trigger"] == "claim"

    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    assert _issue_status(world, iid) == "assigned"
    c2 = world.claim("agent-a", tids[0])
    assert c2.ok, c2.to_dict()
    assert _issue_status(world, iid) == "in_progress"
    assert _projected(world, iid)[-1]["to_status"] == "in_progress"


def test_540_claim_on_reopen_issue_keeps_reopen(world):
    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    world.conn.execute("UPDATE issues SET status = 'reopen' WHERE id = ?", (iid,))
    world.conn.commit()
    c = world.claim("agent-a", tids[0])
    assert c.ok, c.to_dict()
    assert _task_status(world, tids[0]) == "in_progress"
    assert _issue_status(world, iid) == "reopen"
    assert _projected(world, iid) == []


def test_540_release_claim_projects_back_by_aggregate(world):
    # 唯一 claim ⇒ 回 open
    sid = world.story()
    tid = world.task(sid)
    c = world.claim("agent-a", tid)
    assert c.ok, c.to_dict()
    rel = commands.release_claim(world.cred["agent-a"], claim_id=c.data["claim_id"])
    assert rel.ok, rel.to_dict()
    assert _task_status(world, tid) == "open"
    assert _issue_status(world, sid) == "open"
    assert _projected(world, sid)[-1]["trigger"] == "release_claim"

    # 另有 assigned 任务 ⇒ 回 assigned
    _, iid, tids = _mk_issue(world, [("T1", "agent-a"), ("T2", "agent-b")])
    c2 = world.claim("agent-a", tids[0])
    assert c2.ok, c2.to_dict()
    assert _issue_status(world, iid) == "in_progress"
    rel2 = commands.release_claim(world.cred["agent-a"], claim_id=c2.data["claim_id"])
    assert rel2.ok, rel2.to_dict()
    assert _issue_status(world, iid) == "assigned"
    last = _projected(world, iid)[-1]
    assert (last["from_status"], last["to_status"]) == ("in_progress", "assigned")


def test_540_expiry_and_revoke_project_back_like_release(world):
    world.lease_expiry("lazy")
    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    c = commands.claim(
        world.cred["agent-a"], task_id=tids[0], lease_seconds=60, now_ms=1_000_000
    )
    assert c.ok, c.to_dict()
    assert _issue_status(world, iid) == "in_progress"

    late = commands.claim(
        world.cred["agent-a"], task_id=tids[0], lease_seconds=60, now_ms=1_060_001
    )
    assert late.ok, late.to_dict()
    expired = [p for p in _projected(world, iid) if p["trigger"] == "expire_claims"]
    assert expired and (expired[-1]["from_status"], expired[-1]["to_status"]) == (
        "in_progress",
        "open",
    )
    assert _issue_status(world, iid) == "in_progress"

    rev = commands.revoke_claims(
        "agent-a", actor_uid="human-h1", note="bye", now_ms=1_120_000
    )
    assert rev.ok, rev.to_dict()
    assert _task_status(world, tids[0]) == "open"
    assert _issue_status(world, iid) == "open"
    revoked = [p for p in _projected(world, iid) if p["trigger"] == "revoke_claims"]
    assert revoked and (revoked[-1]["from_status"], revoked[-1]["to_status"]) == (
        "in_progress",
        "open",
    )


def test_540_cancel_refuse_aggregate_and_resolve_does_not_downgrade(world):
    # 取消最后一个任务（它正在执行）⇒ open
    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    c = world.claim("agent-a", tids[0])
    assert c.ok, c.to_dict()
    cancelled = commands.cancel_task(world.cred["agent-b"], task_id=tids[0], reason="no")
    assert cancelled.ok, cancelled.to_dict()
    assert _issue_status(world, iid) == "open"
    assert _projected(world, iid)[-1]["trigger"] == "cancel_task"

    # 两个任务：cancel 一个 ⇒ 仍 assigned；refuse 最后一个 ⇒ open
    _, iid2, tids2 = _mk_issue(world, [("T1", "agent-a"), ("T2", "agent-b")])
    ok1 = commands.cancel_task(world.cred["agent-b"], task_id=tids2[0], reason="no")
    assert ok1.ok, ok1.to_dict()
    assert _issue_status(world, iid2) == "assigned"
    ok2 = commands.refuse_task(world.cred["agent-b"], task_id=tids2[1], reason="no")
    assert ok2.ok, ok2.to_dict()
    assert _issue_status(world, iid2) == "open"
    assert _projected(world, iid2)[-1]["trigger"] == "refuse_task"

    # 任务被 resolve（issue 在 in_progress）⇒ **不**降级
    sid = world.story()
    tid = world.task(sid, assignee="agent-a")
    c2 = world.claim("agent-a", tid)
    assert c2.ok, c2.to_dict()
    assert _issue_status(world, sid) == "in_progress"
    out = commands.record_task_resolved(
        issue_id=sid, task_id=tid, actor_uid="agent-a", source="progress"
    )
    assert out["auto_resolved"] is False
    assert _issue_status(world, sid) == "in_progress"


def test_540_move_task_recomputes_source_and_target(world):
    _, src, tids = _mk_issue(world, [("T1", "agent-a")])
    dst = world.story()
    assert _issue_status(world, src) == "assigned"
    assert _issue_status(world, dst) == "open"

    moved = commands.move_task(world.cred["agent-b"], task_id=tids[0], issue_id=dst, reason="move")
    assert moved.ok, moved.to_dict()
    assert _issue_status(world, src) == "open"
    assert _issue_status(world, dst) == "assigned"
    assert [p["trigger"] for p in _projected(world, src)] == ["move_task_source"]
    assert [p["trigger"] for p in _projected(world, dst)] == ["move_task_target"]


@pytest.mark.parametrize(
    "protected", ["resolved", "reviewed", "accepted", "done", "archived", "reopen"]
)
def test_540_projection_never_touches_protected_statuses(world, protected):
    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    world.conn.execute("UPDATE issues SET status = ? WHERE id = ?", (protected, iid))
    world.conn.commit()
    d = commands.dispatch(world.cred["agent-b"], task_id=tids[0], to_uid="agent-b")
    assert d.ok, d.to_dict()
    assert _issue_status(world, iid) == protected
    assert _projected(world, iid) == []


def test_540_auto_resolve_works_on_assigned_issue(world):
    world.conn.execute(
        "UPDATE projects SET auto_resolve_on_last_task = 1 WHERE id = ?", (PRJ,)
    )
    world.conn.commit()
    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    assert _issue_status(world, iid) == "assigned"

    out = commands.record_task_resolved(
        issue_id=iid, task_id=tids[0], actor_uid="agent-a", source="progress"
    )
    assert out["auto_resolved"] is True, out
    assert _issue_status(world, iid) == "resolved"
    assert _task_status(world, tids[0]) == "resolved"


def test_540_failed_claim_leaves_no_projection(world):
    _, iid, tids = _mk_issue(world, [("T1", "agent-a")])
    rev_before = world.one("SELECT revision FROM issues WHERE id = ?", (iid,))["revision"]

    denied = world.claim("agent-b", tids[0])  # 任务属于 agent-a ⇒ 403
    assert not denied.ok
    assert _issue_status(world, iid) == "assigned"
    assert world.one("SELECT revision FROM issues WHERE id = ?", (iid,))["revision"] == rev_before
    assert _projected(world, iid) == []

    ok = world.claim("agent-a", tids[0])
    assert ok.ok, ok.to_dict()
    dup = world.claim("agent-a", tids[0])
    assert not dup.ok and dup.code == "already_claimed"
    assert _issue_status(world, iid) == "in_progress"
    assert len(_projected(world, iid)) == 1

