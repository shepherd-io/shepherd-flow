"""036 上线前补口：完成收口到 ``resolved``（工具层 + 命令层同一服务）。

覆盖卡片验收项：

1. **两条入口同一服务** —— ``story_flow(action='complete')`` 与 ``flow.commands.complete``
   都走 ``flow.completion.resolve_issue``；命令层不再自拼 ``UPDATE issues SET status='done'``。
2. **守卫无法绕过** —— Task 未完成 / 联调 Gate 缺结论 / Gate 最新结论为 ``rework``
   三种情形，两条入口都拒绝且**一行状态都不写**。
3. **落点是 resolved** —— Task 全完成 + Gate ``pass`` 时两条入口都写 ``resolved``
   （不是 ``done``），响应带「等待完成确认」的提示。
4. **无 Gate 空真放行** —— ``gate_mode='none'``，不伪造 ``pass``。
5. **历史 done 不改写** —— 老行原样保留，读侧仍当完成态。
6. **全仓没有新的 done 写入口** —— AST 级扫描 ``src/shepherd`` 里的 SQL 字面量。

机器约束：本文件是**定向**测试 —— 不跑全量、不起 gateway。
"""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
import re
import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, completion, gate, gate_results, subjects, templates
from shepherd.flow import db as flow_db
from shepherd.tools import issue_flow as story_flow_tool

PRJ = "prj-1"
OWNER = "human-h1"
DEV = "agent-a"
MAINTAINER = "agent-b"
INTEGRATOR = "agent-m"
GATE = "integration-acceptance"

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "shepherd"

_GATED_SKILL = """---
name: gated-flow
description: 声明一个联调 Gate 的测试 Flow
process_contract:
  generates_flow:
    version: "1.0"
  gates:
    - integration-acceptance
---
<!-- PROCESS_STEPS_BEGIN -->
### Step 1: Phase 1 — build
- **动作**：build
<!-- PROCESS_STEPS_END -->
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    skills = tmp_path / "skills"
    (skills / "gated-flow").mkdir(parents=True)
    (skills / "gated-flow" / "SKILL.md").write_text(_GATED_SKILL, encoding="utf-8")
    monkeypatch.setattr(templates, "FLOW_SKILL_DIRS", [str(skills), *templates.FLOW_SKILL_DIRS])

    path = tmp_path / "flow-completion.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    for uid in (DEV, MAINTAINER, INTEGRATOR):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)  # #28 P1 · 归属绑定（版本 1）
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer")
    fx.add_member(conn, MAINTAINER, "maintainer")
    fx.add_member(conn, INTEGRATOR, "maintainer")
    fx.add_member(conn, OWNER, "owner")
    yield Env(conn, str(path))
    conn.close()


class Env:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.dev = subjects.Credential(
            DEV, key_label="k-dev", authz_revision=1, owner_uid=OWNER
        )
        self.maintainer = subjects.Credential(
            MAINTAINER, key_label="k-mnt", authz_revision=1, owner_uid=OWNER
        )
        self.integrator = subjects.Credential(
            INTEGRATOR, key_label="k-int", authz_revision=1, owner_uid=OWNER
        )

    # ── 造数据 ──────────────────────────────────────────
    def create(self, *, flow: str, tasks: list[dict] | None = None) -> str:
        result = commands.create_issue(
            self.dev,
            project_id=PRJ,
            title="issue",
            content="c",
            flow=flow,
            phases=[
                {
                    "key": "build",
                    "title": "build",
                    "tasks": tasks or [{"title": "t1"}],
                }
            ],
        )
        assert result.ok, result.to_dict()
        issue_id = result.data["issue_id"]
        flow_db.update_story_status(issue_id, "in_progress")
        # 所有权：create_issue 把 owner 记成创建者；测试里把 owner 清空 ⇒
        # 本体（当前身份）可调度（``may_dispatch``：所有者未登记 ⇒ 放行本体）
        self.conn.execute("UPDATE issues SET owner = '' WHERE id = ?", (issue_id,))
        self.conn.commit()
        return issue_id

    def task_id(self, issue_id: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? ORDER BY id LIMIT 1", (issue_id,)
        ).fetchone()
        assert row is not None
        return str(row["id"])

    def set_task(self, task_id: str, status: str) -> None:
        self.conn.execute("UPDATE flow_tasks SET status = ? WHERE id = ?", (status, task_id))
        self.conn.commit()

    def binding_id(self, issue_id: str) -> int:
        row = self.conn.execute(
            "SELECT id FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def decide(self, issue_id: str, *, decision: str, targets: list[str] | None = None):
        return commands.record_gate_decision(
            self.integrator,
            issue_id=issue_id,
            binding_id=self.binding_id(issue_id),
            gate_key=GATE,
            decision=decision,
            reason="联调",
            rework_targets=targets or [],
        )

    def status(self, issue_id: str) -> str:
        row = self.conn.execute(
            "SELECT status FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()
        assert row is not None
        return str(row["status"])

    # ── 门禁开关 / 证据 ──────────────────────────────────
    def enable_gate(self, project_id: str = PRJ) -> None:
        """按项目开闸（数据行，与运维同一条写路径）。"""
        changed = gate.set_policy(
            project_id, enforce=True, updated_by="test", conn=self.conn
        )
        assert changed.changed, changed.to_dict()
        self.conn.commit()

    def set_phase(self, issue_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE flow_phases SET status = ? WHERE issue_id = ?", (status, issue_id)
        )
        self.conn.commit()

    def log_progress(self, issue_id: str, task_id: str) -> None:
        """给任务一条进度日志（旧发布门禁的 ``missing_evidence`` 要它）。"""
        self.conn.execute(
            "INSERT INTO flow_progress_log (issue_id, task_id, status, summary)"
            " VALUES (?, ?, 'done', 'done')",
            (issue_id, task_id),
        )
        self.conn.commit()

    def token_rows(self, issue_id: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT token, consumed_at_ms FROM gate_tokens WHERE issue_id = ?",
                (issue_id,),
            )
        )

    def dependency_of(self, issue_id: str) -> tuple[str, str]:
        row = self.conn.execute(
            "SELECT task_id, depends_on FROM task_dependencies WHERE task_id IN"
            " (SELECT id FROM flow_tasks WHERE issue_id = ?)",
            (issue_id,),
        ).fetchone()
        assert row is not None, "测试数据里应有任务依赖"
        return str(row["task_id"]), str(row["depends_on"])

    # ── 两条完成入口 ─────────────────────────────────────
    def complete(self, entry: str, issue_id: str):
        if entry == "command":
            return commands.complete(self.maintainer, story_id=issue_id)
        raw = asyncio.run(story_flow_tool.complete_handler(issue_id, "done"))
        return json.loads(raw)


ENTRIES = ("command", "tool")


def _ready(env: Env, *, flow: str = "gated-flow") -> str:
    """Task 已收口（resolved）的 Issue —— 守卫只剩 Gate 条件。"""
    issue_id = env.create(flow=flow)
    env.set_task(env.task_id(issue_id), "resolved")
    return issue_id


def _ready_for_gate(env: Env, *, flow: str = "gated-flow") -> str:
    """Task 收口 + 阶段已完成 + 有进度日志 —— 旧发布门禁只剩它自己的判定。"""
    issue_id = _ready(env, flow=flow)
    env.set_phase(issue_id, "done")
    env.log_progress(issue_id, env.task_id(issue_id))
    return issue_id


def _assert_rejected(env: Env, result, code: str) -> None:
    if isinstance(result, dict):
        assert result.get("completed") is not True, result
        assert result.get("error") == code or result.get("code") == code, result
    else:
        assert result.ok is False, result.to_dict()
        assert result.code == code, result.to_dict()


# ══════════════════════════════════════════════════════════════════════
# 一、三条拒绝：两条入口都拒绝，且一行状态都不写
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("entry", ENTRIES)
def test_rejects_when_task_not_resolved(env: Env, entry: str):
    issue_id = env.create(flow="gated-flow")  # Task 仍是 open
    result = env.complete(entry, issue_id)
    assert getattr(result, "ok", None) is not True
    assert env.status(issue_id) == "in_progress"

    if isinstance(result, dict):
        # 工具层自己的 L3 硬拦截（阶段/任务未完成）也在这条路上 —— 同样一行不写
        assert result.get("completed") is not True, result
    else:
        assert result.ok is False
        assert result.code in (
            gate_results.CODE_TASKS_NOT_RESOLVED,
            commands.CODE_GATE_BLOCKED,
        )
    assert "resolved" != env.status(issue_id)


@pytest.mark.parametrize("entry", ENTRIES)
def test_rejects_when_integration_gate_has_no_decision(env: Env, entry: str):
    issue_id = _ready(env)
    result = env.complete(entry, issue_id)
    _assert_rejected(env, result, gate_results.CODE_INTEGRATION_GATE_REQUIRED)
    assert env.status(issue_id) == "in_progress"


@pytest.mark.parametrize("entry", ENTRIES)
def test_rejects_when_latest_gate_decision_is_rework(env: Env, entry: str):
    issue_id = _ready(env)
    task = env.task_id(issue_id)
    decided = env.decide(issue_id, decision="rework", targets=[task])
    assert decided.ok, decided.to_dict()
    env.set_task(task, "resolved")  # 返工后重新收口，Issue 仍 in_progress

    result = env.complete(entry, issue_id)
    _assert_rejected(env, result, gate_results.CODE_INTEGRATION_GATE_FAILED)
    assert env.status(issue_id) == "in_progress"


# ══════════════════════════════════════════════════════════════════════
# 二、通过：两条入口都落到 resolved（不是 done）
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("entry", ENTRIES)
def test_both_entries_resolve_when_tasks_and_gate_pass(env: Env, entry: str):
    issue_id = _ready(env)
    decided = env.decide(issue_id, decision="pass")
    assert decided.ok, decided.to_dict()

    result = env.complete(entry, issue_id)

    assert env.status(issue_id) == "resolved"
    if entry == "command":
        assert result.ok is True, result.to_dict()
        assert result.data["status"] == "resolved"
        assert result.data["gate_mode"] == "required"
        assert "done" != result.data["status"]
        assert "等待验收" in result.data["note"]
    else:
        assert result["completed"] is True, result
        assert result["status"] == "resolved"
        assert result["gate_mode"] == "required"
        assert "等待验收" in result["note"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_flow_without_gates_resolves_vacuously(env: Env, entry: str):
    issue_id = _ready(env, flow="coding-flow")  # 模板没声明 gates
    result = env.complete(entry, issue_id)

    assert env.status(issue_id) == "resolved"
    if entry == "command":
        assert result.ok is True, result.to_dict()
        assert result.data["gate_mode"] == "none"
        assert result.data["gates"] == []
    else:
        assert result["completed"] is True, result
        assert result["gate_mode"] == "none"


# ══════════════════════════════════════════════════════════════════════
# 三、幂等 / 历史兼容 / 归档挡住
# ══════════════════════════════════════════════════════════════════════


def test_second_completion_is_idempotent(env: Env):
    issue_id = _ready(env, flow="coding-flow")
    first = completion.resolve_issue(issue_id)
    assert first["status"] == "resolved" and first["changed"] is True
    revision = first["revision"]

    second = completion.resolve_issue(issue_id)
    assert second["status"] == "resolved" and second["changed"] is False
    assert second["revision"] == revision, "幂等不得再推 revision"


def test_legacy_done_row_is_not_rewritten(env: Env):
    issue_id = env.create(flow="gated-flow")
    env.conn.execute("UPDATE issues SET status = 'done' WHERE id = ?", (issue_id,))
    env.conn.commit()

    result = completion.resolve_issue(issue_id)
    assert result["changed"] is False
    assert result["status"] == "done"
    assert result.get("legacy_done") is True
    assert env.status(issue_id) == "done", "历史 done 原样保留"


def test_archived_issue_cannot_be_completed(env: Env):
    issue_id = env.create(flow="gated-flow")
    env.conn.execute("UPDATE issues SET status = 'archived' WHERE id = ?", (issue_id,))
    env.conn.commit()

    with pytest.raises(flow_db.ResolutionBlocked) as caught:
        flow_db.update_story_status(issue_id, "done")
    assert caught.value.code == completion.CODE_ISSUE_ARCHIVED
    assert env.status(issue_id) == "archived"


def test_update_story_status_done_lands_resolved(env: Env):
    """老动作名 ``done`` 只当名字：落点仍是 resolved（不再有第二套 done 写入）。"""
    issue_id = _ready(env, flow="coding-flow")
    flow_db.update_story_status(issue_id, "done")
    assert env.status(issue_id) == "resolved"


# ══════════════════════════════════════════════════════════════════════
# 三·五、开闸后的两条边界：被拒不留凭证、通过恰好兑现一次、
#       以及「依赖任务 resolved」不再挡完成
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("entry", ENTRIES)
def test_rejected_completion_leaves_no_gate_token(env: Env, entry: str):
    """开闸 + 缺联调结论 ⇒ 完成被拒，且**一只 token 都不该签发**。

    回归点：旧顺序「先 release_gate（签发 token）再 require_resolution_ready」，
    拒绝路径上 token 已被消费并随事务提交 —— 库里出现一次没有对应完成的凭证。
    """
    env.enable_gate()
    issue_id = _ready_for_gate(env)  # Task 全 resolved，联调 Gate 无结论

    result = env.complete(entry, issue_id)

    _assert_rejected(env, result, gate_results.CODE_INTEGRATION_GATE_REQUIRED)
    assert env.status(issue_id) == "in_progress"
    assert env.token_rows(issue_id) == [], "被拒的完成不得留下任何 gate_token"


@pytest.mark.parametrize("entry", ENTRIES)
def test_successful_completion_consumes_gate_token_exactly_once(env: Env, entry: str):
    env.enable_gate()
    issue_id = _ready_for_gate(env)
    decided = env.decide(issue_id, decision="pass")
    assert decided.ok, decided.to_dict()

    result = env.complete(entry, issue_id)

    assert env.status(issue_id) == "resolved"
    rows = env.token_rows(issue_id)
    assert len(rows) == 1, rows
    assert rows[0]["consumed_at_ms"], "通过的完成必须把 token 兑现（一次性）"


@pytest.mark.parametrize("entry", ENTRIES)
def test_both_entries_resolve_when_dependency_is_resolved(env: Env, entry: str):
    """两个 Task 均 resolved + 依赖满足 + 开闸 ⇒ release_gate 不再报 dependency_unmet。

    回归点：``flow/gate.py::_dependency_unmet`` 曾写死 ``t2.status != 'done'``，
    而 036 起 Task 完成态是 ``resolved`` —— 依赖检查永久不过，两条入口都锁死。
    """
    env.enable_gate()
    issue_id = env.create(
        flow="coding-flow",  # 无联调 Gate：本条只考依赖判定
        tasks=[
            {"key": "first", "title": "first"},
            {"key": "second", "title": "second", "depends_on": ["first"]},
        ],
    )
    downstream, upstream = env.dependency_of(issue_id)
    assert downstream and upstream
    for task in (downstream, upstream):
        env.set_task(task, "resolved")
        env.log_progress(issue_id, task)
    env.set_phase(issue_id, "done")

    result = env.complete(entry, issue_id)

    assert env.status(issue_id) == "resolved", result
    if entry == "command":
        assert result.ok is True, result.to_dict()
    else:
        assert isinstance(result, dict)
        assert result["completed"] is True, result
    rows = env.token_rows(issue_id)
    assert len(rows) == 1 and rows[0]["consumed_at_ms"], rows


# ══════════════════════════════════════════════════════════════════════
# 四、全仓断言：没有新的「写 Issue done」路径
# ══════════════════════════════════════════════════════════════════════

_DONE_WRITE = re.compile(r"UPDATE\s+issues\b.*?\bstatus\s*=\s*'done'", re.I | re.S)

#: 037 卡 2：``done`` 的唯一写入者是生命周期确认服务（``resolved -> done``）。
#: 这张白名单只允许**一个文件、一处语句** —— 见下面 ``len(allowed) == 1``。
_DONE_WRITE_ALLOWED = {"flow/lifecycle_actions.py"}


def _sql_literals(path: pathlib.Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def test_no_new_path_writes_issue_status_done():
    """``UPDATE issues … 'done'`` 只允许出现在完成确认服务里，且只有一处。

    历史迁移文件是旧契约，不改写；其余任何模块出现这条语句都算「擅自开完成入口」。
    """
    hits: list[str] = []
    allowed: list[str] = []
    for path in SRC.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("migrations/"):
            continue  # 迁移文件是历史契约，不改写
        for sql in _sql_literals(path):
            # 只认**语句**（以 SQL 关键字开头），文档字符串里的举例不算
            if not sql.strip().upper().startswith(("UPDATE ", "INSERT ", "DELETE ")):
                continue
            if _DONE_WRITE.search(sql):
                entry = f"{rel}: {sql.strip()[:80]}"
                (allowed if rel in _DONE_WRITE_ALLOWED else hits).append(entry)
    assert hits == [], hits
    assert len(allowed) == 1, allowed


def test_completion_service_is_the_only_resolved_writer():
    """工具层 / 命令层都不自己写状态：它们只调 ``resolve_issue``。"""
    tools_src = (SRC / "tools" / "issue_flow.py").read_text(encoding="utf-8")
    commands_src = (SRC / "flow" / "commands.py").read_text(encoding="utf-8")
    assert "resolve_issue(" in tools_src
    assert "update_story_status(story_id, \"done\")" not in tools_src
    assert "resolve_issue(" in commands_src
    assert "UPDATE issues SET status = 'done'" not in commands_src
    assert "UPDATE issues SET status = 'resolved'" not in commands_src


# ══════════════════════════════════════════════════════════════════════
# 五、resolve 成功 ⇒ 自动释放当前会话焦点（0.4.1 / #305 根因修复）
# ══════════════════════════════════════════════════════════════════════
#
# 已交付（resolved）现在不走 story_archive 释放焦点 ⇒ 焦点必须由 resolve 自己解绑；
# 只解绑「当前会话焦点 == 该 Story」的那一条，不碰别人的焦点、不改 Story 状态。


def _tool_complete(env: Env, issue_id: str) -> dict:
    out = env.complete("tool", issue_id)
    assert isinstance(out, dict), out
    return out


class _FocusProbe:
    """焦点回调替身：记下 get/unbind 次数，可模拟 unbind 抛错."""

    def __init__(self, current: str | None = None, *, fail: bool = False) -> None:
        self.current = current
        self.fail = fail
        self.unbound = 0

    def get(self) -> str | None:
        return self.current

    def unbind(self) -> None:
        self.unbound += 1
        if self.fail:
            raise RuntimeError("binding store unavailable")
        self.current = None


def _wire_focus(monkeypatch, probe: _FocusProbe) -> None:
    monkeypatch.setattr(story_flow_tool, "_focus_get_fn", probe.get)
    monkeypatch.setattr(story_flow_tool, "_focus_unbind_fn", probe.unbind)


def test_resolve_releases_current_session_focus(env: Env, monkeypatch):
    issue_id = _ready(env, flow="coding-flow")
    probe = _FocusProbe(current=issue_id)
    _wire_focus(monkeypatch, probe)

    result = _tool_complete(env, issue_id)

    assert result["completed"] is True, result
    assert result["focus_unbound"] is True
    assert probe.unbound == 1
    assert probe.current is None
    # 解绑 ≠ 改 Story 状态
    assert env.status(issue_id) == "resolved"
    row = env.conn.execute(
        "SELECT archived_at FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    assert row is not None and not row["archived_at"]


def test_resolve_leaves_other_focus_untouched(env: Env, monkeypatch):
    issue_id = _ready(env, flow="coding-flow")
    probe = _FocusProbe(current="story-other-focus")
    _wire_focus(monkeypatch, probe)

    result = _tool_complete(env, issue_id)

    assert result["completed"] is True, result
    assert result["focus_unbound"] is False
    assert probe.unbound == 0, "焦点是别人的 Story ⇒ 不得解绑"
    assert probe.current == "story-other-focus"
    assert env.status(issue_id) == "resolved"


def test_resolve_succeeds_when_focus_unbind_raises(env: Env, monkeypatch):
    issue_id = _ready(env, flow="coding-flow")
    probe = _FocusProbe(current=issue_id, fail=True)
    _wire_focus(monkeypatch, probe)

    result = _tool_complete(env, issue_id)

    assert result["completed"] is True, "解绑失败不得阻断完成"
    assert result["focus_unbound"] is False
    assert probe.unbound == 1
    assert env.status(issue_id) == "resolved"


def test_resolve_without_focus_callbacks_is_noop(env: Env, monkeypatch):
    issue_id = _ready(env, flow="coding-flow")
    monkeypatch.setattr(story_flow_tool, "_focus_get_fn", None)
    monkeypatch.setattr(story_flow_tool, "_focus_unbind_fn", None)

    result = _tool_complete(env, issue_id)

    assert result["completed"] is True, result
    assert result["focus_unbound"] is False
    assert env.status(issue_id) == "resolved"


def test_rejected_completion_does_not_release_focus(env: Env, monkeypatch):
    issue_id = env.create(flow="gated-flow")  # Task 仍是 open ⇒ 完成被拒
    probe = _FocusProbe(current=issue_id)
    _wire_focus(monkeypatch, probe)

    result = _tool_complete(env, issue_id)

    assert result.get("completed") is not True, result
    assert probe.unbound == 0, "未成功 resolve ⇒ 不得解绑焦点"
    assert probe.current == issue_id
    assert env.status(issue_id) == "in_progress"

