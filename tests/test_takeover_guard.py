"""接管安全 · 定向测试（租约过期 ≠ 进程停止）。

真源三处：``docs/design/takeover.md``（协议与边界）、
``docs/contracts/api-v1.yaml``（``takeover_unconfirmed`` / ``workspace_id``）、
``src/shepherd/flow/commands.py::reassign``。

两段：

1. **命令层**（``CmdWorld``）—— 注入 ``now_ms`` 精确构造静默窗口两侧，验证
   ①心跳新鲜 ⇒ 409 ②静默超窗 ⇒ 200 且事件带 ``takeover_silent_for_ms``
   ③先 stop-confirm ⇒ 200 ④未过期 claim ⇒ 仍是 already_claimed
   ⑤没有 run / run 已结束 ⇒ 不拦；以及 env 覆盖与非法值退回默认。
2. **接口层**（``_api_world.World``）—— 真 app + 真凭据：错误信封带
   ``code=takeover_unconfirmed``、``details`` 三件齐；``workspace_id`` 能上报后读回；
   改派响应带 ``previous_workspace_id``。

机器约束（卡片）：定向测试，不起 gateway、不跑全量。
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd.flow import commands, db as flow_db, events, subjects

PRJ = "prj-1"
AGENT_A = "agent-a"
MAINT = "agent-m"
T0 = 1_900_000_000_000
LEASE_MS = 120_000


# ══════════════════════════════════════════════════════════════════════════
# 一、命令层：窗口两侧 + 三种放行路径
# ══════════════════════════════════════════════════════════════════════════


class CmdWorld:
    """一个项目 + 一个 Story/Phase/Task + 两个主体（执行者 / maintainer）。"""

    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            AGENT_A: subjects.Credential(
                AGENT_A,
                key_label="k-a",
                device_label="box-a",
                authz_revision=1,
                owner_uid="human-h1",
            ),
            MAINT: subjects.Credential(
                MAINT, key_label="k-m", authz_revision=1, owner_uid="human-h1"
            ),
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
        row = self.conn.execute(sql, params).fetchone()
        assert row is not None, f"没有查到行：{sql} {params}"
        return row

    def count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        return int(self.conn.execute(sql, params).fetchone()[0])

    def make_task(self) -> str:
        story = commands.create_story(
            self.cred[AGENT_A], project_id=PRJ, title="接管", content="c"
        )
        assert story.ok, story.to_dict()
        story_id = story.data["story_id"]
        phase = flow_db.create_phase(story_id, "P1", 1)
        task = flow_db.create_task(phase.id, story_id, "T", sequence=1)
        return task.id

    def claim(self, task_id: str, *, now_ms: int = T0):
        return commands.claim(
            self.cred[AGENT_A], task_id=task_id, lease_seconds=LEASE_MS // 1000,
            now_ms=now_ms,
        )

    def start(self, claim: str, fence: int, *, now_ms: int, workspace_id: str = ""):
        return commands.start_run(
            self.cred[AGENT_A],
            claim_id=claim,
            fence=fence,
            branch="task/x/r-run-1",
            workspace_id=workspace_id,
            now_ms=now_ms,
        )

    def reassign(self, task_id: str, *, now_ms: int, to_uid: str = "agent-b"):
        return commands.reassign(
            self.cred[MAINT], task_id=task_id, to_uid=to_uid, reason="接管", now_ms=now_ms
        )

    def started_claim(self, task_id: str) -> tuple[str, int, str]:
        """领 + 开跑：返回 ``(claim_id, fence, run_id)``，心跳时刻 = T0+1000。"""
        claimed = self.claim(task_id)
        assert claimed.ok, claimed.to_dict()
        started = self.start(claimed.data["claim_id"], claimed.data["fence"], now_ms=T0 + 1_000)
        assert started.ok, started.to_dict()
        return claimed.data["claim_id"], claimed.data["fence"], started.data["run_id"]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.delenv(commands.TAKEOVER_SILENCE_MS_ENV, raising=False)
    path = tmp_path / "takeover.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    # 0.6.0 · #408：本文件全部用例断言「租约过期 ⇒ 可接管」的旧语义 —— 现为显式 opt-in 的
    # claim_lease_expiry='lazy'；默认 off 下 claim 不因租约到期失效（见 test_claim_lease_expiry.py）
    conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    conn.commit()
    for uid in (AGENT_A, MAINT, "agent-b"):
        fx.add_account(conn, uid)
        fx.bind_agent(uid, "human-h1")  # #28 P1 · 归属绑定（版本 1）
    fx.add_member(conn, AGENT_A, "developer")
    fx.add_member(conn, MAINT, "maintainer")
    try:
        yield CmdWorld(conn, str(path))
    finally:
        conn.close()


def _reassigned_events(world: CmdWorld) -> list[events.DomainEvent]:
    return [
        event
        for event in events.list_after(0, conn=world.conn)
        if event.action == "task.reassigned"
    ]


def test_fresh_heartbeat_blocks_the_takeover(world: CmdWorld):
    """① 租约过期 + 心跳新鲜 ⇒ 409 takeover_unconfirmed，任务一个字节都没动。"""
    task_id = world.make_task()
    world.started_claim(task_id)
    before = world.one("SELECT assignee, revision FROM flow_tasks WHERE id = ?", (task_id,))

    # t0+1s 打过心跳；此刻 t0+200s：租约（t0+120s）已过期，但只静默 199s < 300s
    denied = world.reassign(task_id, now_ms=T0 + 200_000)

    assert denied.ok is False
    assert denied.code == commands.CODE_TAKEOVER_UNCONFIRMED
    assert denied.http_status == 409
    assert denied.data["silent_for_ms"] == 199_000
    assert denied.data["silence_window_ms"] == commands.TAKEOVER_SILENCE_MS_DEFAULT
    assert denied.data["run_id"]
    assert denied.data["hint"]
    after = world.one("SELECT assignee, revision FROM flow_tasks WHERE id = ?", (task_id,))
    # 过期落账会释放领取人（assignee 清空、revision +1）—— 那是「租约到期」这件事，
    # 不是接管；接管若发生还会有一次 +1 与一条 task.reassigned 事件。所以判据是：
    assert after["revision"] == int(before["revision"]) + 1
    assert after["assignee"] == ""
    assert _reassigned_events(world) == []


def test_silence_beyond_the_window_allows_the_takeover(world: CmdWorld):
    """② 心跳静默超窗（含边界等号）⇒ 200，事件记下「凭什么认为它停了」。"""
    task_id = world.make_task()
    world.started_claim(task_id)  # 心跳 = T0+1000

    allowed = world.reassign(task_id, now_ms=T0 + 1_000 + commands.TAKEOVER_SILENCE_MS_DEFAULT)

    assert allowed.ok, allowed.to_dict()
    assert allowed.http_status == 200
    payload = _reassigned_events(world)[-1].payload
    assert payload["takeover_silent_for_ms"] == commands.TAKEOVER_SILENCE_MS_DEFAULT
    assert payload["to_uid"] == "agent-b"


def test_stop_confirmed_run_does_not_block(world: CmdWorld):
    """③ 先 stop-confirm ⇒ 旧 run 进终止态，改派直接放行（且没有弱证据字段）。"""
    task_id = world.make_task()
    claim_id, fence, run_id = world.started_claim(task_id)
    stopped = commands.confirm_stop(
        world.cred[AGENT_A], run_id=run_id, fence=fence, now_ms=T0 + 2_000
    )
    assert stopped.ok, stopped.to_dict()

    allowed = world.reassign(task_id, now_ms=T0 + 200_000)

    assert allowed.ok, allowed.to_dict()
    payload = _reassigned_events(world)[-1].payload
    assert "takeover_silent_for_ms" not in payload
    assert world.one("SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))[
        "state"
    ] == "expired"


def test_unexpired_claim_is_still_already_claimed(world: CmdWorld):
    """④ 未过期 claim ⇒ 仍是 already_claimed（原行为不变，接管检查不抢它的判据）。"""
    task_id = world.make_task()
    world.started_claim(task_id)

    held = world.reassign(task_id, now_ms=T0 + 10_000)

    assert held.ok is False
    assert held.code == commands.CODE_ALREADY_CLAIMED
    assert held.http_status == 409


def test_no_run_at_all_does_not_block(world: CmdWorld):
    """⑤ 没有 run ⇒ 不拦（与加这道检查之前的改派行为一致）。"""
    task_id = world.make_task()
    claimed = world.claim(task_id)
    assert claimed.ok, claimed.to_dict()

    allowed = world.reassign(task_id, now_ms=T0 + 200_000)

    assert allowed.ok, allowed.to_dict()
    assert "takeover_silent_for_ms" not in _reassigned_events(world)[-1].payload


def test_finished_run_does_not_block(world: CmdWorld):
    """⑤ 续 run 已结束（stop-confirm + 放开领取）⇒ 不拦。"""
    task_id = world.make_task()
    claim_id, fence, run_id = world.started_claim(task_id)
    assert commands.confirm_stop(
        world.cred[AGENT_A], run_id=run_id, fence=fence, now_ms=T0 + 2_000
    ).ok
    assert commands.release_claim(
        world.cred[MAINT], claim_id=claim_id, reason="reassigned", now_ms=T0 + 3_000
    ).ok

    allowed = world.reassign(task_id, now_ms=T0 + 5_000)

    assert allowed.ok, allowed.to_dict()


def test_silence_window_env_override(world: CmdWorld, monkeypatch):
    """窗口配成 0 ⇒ 心跳新鲜也放行（紧急接管）；非法值退回默认（不放水、不炸）。"""
    task_id = world.make_task()
    world.started_claim(task_id)
    monkeypatch.setenv(commands.TAKEOVER_SILENCE_MS_ENV, "0")

    allowed = world.reassign(task_id, now_ms=T0 + 200_000)

    assert allowed.ok, allowed.to_dict()
    assert _reassigned_events(world)[-1].payload["takeover_silent_for_ms"] == 199_000


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, commands.TAKEOVER_SILENCE_MS_DEFAULT),
        ("", commands.TAKEOVER_SILENCE_MS_DEFAULT),
        ("60000", 60_000),
        ("0", 0),
        ("abc", commands.TAKEOVER_SILENCE_MS_DEFAULT),
        ("-5", commands.TAKEOVER_SILENCE_MS_DEFAULT),
    ],
)
def test_silence_window_parsing(monkeypatch, raw: str | None, expected: int):
    if raw is None:
        monkeypatch.delenv(commands.TAKEOVER_SILENCE_MS_ENV, raising=False)
    else:
        monkeypatch.setenv(commands.TAKEOVER_SILENCE_MS_ENV, raw)
    assert commands.takeover_silence_ms() == expected


# ── 工作区标识（规则②）───────────────────────────────────────────────────


def test_start_run_records_the_self_reported_workspace(world: CmdWorld):
    task_id = world.make_task()
    claim_id, fence, run_id = world.started_claim(task_id)

    again = world.start(claim_id, fence, now_ms=T0 + 1_500, workspace_id="/work/task-1/run-2")
    # fence 仍是当前租约 ⇒ 可以再登记一次执行（同一 claim 上多 run 是合法的）
    assert again.ok, again.to_dict()
    assert again.data["workspace_id"] == "/work/task-1/run-2"
    row = world.one("SELECT workspace_id FROM runs WHERE run_id = ?", (again.data["run_id"],))
    assert row["workspace_id"] == "/work/task-1/run-2"
    started_event = [
        event for event in events.list_after(0, conn=world.conn) if event.action == "run.started"
    ][-1]
    assert started_event.payload["workspace_id"] == "/work/task-1/run-2"
    # 第一条 run 没申报 ⇒ 空串，不猜
    assert world.one("SELECT workspace_id FROM runs WHERE run_id = ?", (run_id,))[
        "workspace_id"
    ] == ""


def test_reassign_reports_previous_workspace_id(world: CmdWorld):
    task_id = world.make_task()
    claimed = world.claim(task_id)
    assert claimed.ok
    started = world.start(
        claimed.data["claim_id"],
        claimed.data["fence"],
        now_ms=T0 + 1_000,
        workspace_id="/work/task-1/run-1",
    )
    assert started.ok

    allowed = world.reassign(task_id, now_ms=T0 + 1_000 + commands.TAKEOVER_SILENCE_MS_DEFAULT)

    assert allowed.ok, allowed.to_dict()
    assert allowed.data["previous_workspace_id"] == "/work/task-1/run-1"
    assert _reassigned_events(world)[-1].payload["previous_workspace_id"] == "/work/task-1/run-1"
    # 空串也如实回：没有 run 的任务
    other = world.make_task()
    withdrawn = commands.reassign(
        world.cred[MAINT], task_id=other, to_uid="", reason="回收", now_ms=T0 + 5_000
    )
    assert withdrawn.ok, withdrawn.to_dict()
    assert withdrawn.data["previous_workspace_id"] == ""


# ══════════════════════════════════════════════════════════════════════════
# 二、接口层：错误信封 + 契约字段
# ══════════════════════════════════════════════════════════════════════════

DEV = "uid-dev"
MAINTAINER = "uid-maint"
TARGET = "uid-target"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"


@pytest.fixture()
def api_world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.delenv(commands.TAKEOVER_SILENCE_MS_ENV, raising=False)
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _api_call(world: World, method: str, target: str, *, token: str, body: dict | None = None,
              key: str = "idem-1"):
    merged = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _api_one(world: World, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    assert rows, f"没有查到行：{sql} {params}"
    return rows[0]


def _api_project(world: World) -> str:
    world.add_project(PRJ)
    # 0.6.0 · #408：本文件「租约过期 ⇒ 可接管」的用例断言旧语义 = claim_lease_expiry='lazy'
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)
    dev = world.mint(DEV, label="box-dev")
    world.add_member(DEV, "developer", project_id=PRJ)
    maint = world.mint(MAINTAINER, label="box-maint")
    world.add_member(MAINTAINER, "maintainer", project_id=PRJ)
    world.mint(TARGET, label="box-target")
    world.add_member(TARGET, "developer", project_id=PRJ)
    return dev, maint


def _api_claim_and_run(world: World, dev: str, *, workspace_id: str = "") -> tuple[str, int]:
    claimed = _api_call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=dev,
        body={"lease_seconds": 120}, key="idem-claim-1",
    )
    assert claimed.status == 201, claimed.payload
    body: dict[str, Any] = {"fence": claimed.payload["fence"], "branch": "task/x/r-run-1"}
    if workspace_id:
        body["workspace_id"] = workspace_id
    started = _api_call(
        world, "POST", f"/v1/claims/{claimed.payload['claim_id']}/runs", token=dev,
        body=body, key="idem-run-1",
    )
    assert started.status == 201, started.payload
    return claimed.payload["claim_id"], claimed.payload["fence"]


def _api_reassign(world: World, maint: str, *, key: str = "idem-reassign-1"):
    return _api_call(
        world, "POST", f"/v1/tasks/{TASK}/reassign", token=maint,
        body={"to_uid": TARGET, "reason": "接管"}, key=key,
    )


def _expire_lease(world: World, claim_id: str) -> None:
    now = int(time.time() * 1000)
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE task_claims SET lease_expires_at_ms = ? WHERE claim_id = ?",
            (now - 1_000, claim_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_api_returns_409_takeover_unconfirmed_envelope(api_world: World):
    """接口层：错误码进契约 enum、进冲突码映射，details 三件齐。"""
    dev, maint = _api_project(api_world)
    claim_id, _fence = _api_claim_and_run(api_world, dev)  # 心跳 = 现在
    _expire_lease(api_world, claim_id)

    response = _api_reassign(api_world, maint)

    assert response.status == 409, response.payload
    assert response.payload["code"] == "takeover_unconfirmed"
    details = response.payload["details"]
    assert details["run_id"]
    assert details["silent_for_ms"] < commands.TAKEOVER_SILENCE_MS_DEFAULT
    assert details["silence_window_ms"] == commands.TAKEOVER_SILENCE_MS_DEFAULT
    assert details["hint"] == "先 stop-confirm 或等静默窗口"


def test_api_workspace_id_round_trip_and_previous_workspace(api_world: World):
    """接口层：``workspace_id`` 上报后能从响应与库里读回，改派回 ``previous_workspace_id``。"""
    dev, maint = _api_project(api_world)
    claim_id, _fence = _api_claim_and_run(api_world, dev, workspace_id="/work/task-1/run-1")
    _expire_lease(api_world, claim_id)
    # 把心跳推到窗口之外：静默超窗 ⇒ 允许接管
    conn = api_world.writer()
    try:
        conn.execute(
            "UPDATE runs SET heartbeat_at_ms = heartbeat_at_ms - ? WHERE task_id = ?",
            (commands.TAKEOVER_SILENCE_MS_DEFAULT + 1_000, TASK),
        )
        conn.commit()
    finally:
        conn.close()

    allowed = _api_reassign(api_world, maint)

    assert allowed.status == 200, allowed.payload
    assert allowed.payload["previous_workspace_id"] == "/work/task-1/run-1"
    assert set(allowed.payload) == {
        "inherited", "base_ref", "handoff_commit", "previous_workspace_id"
    }
    assert _api_one(api_world, "SELECT workspace_id FROM runs WHERE task_id = ?", (TASK,))[
        "workspace_id"
    ] == "/work/task-1/run-1"


def test_api_run_response_carries_the_workspace(api_world: World):
    """``Run`` 响应带 ``workspace_id``（契约字段，缺省是空串）。"""
    dev, _maint = _api_project(api_world)
    _api_claim_and_run(api_world, dev, workspace_id="/work/task-1/run-1")

    row = _api_one(api_world, "SELECT workspace_id FROM runs WHERE task_id = ?", (TASK,))
    assert row["workspace_id"] == "/work/task-1/run-1"
