"""B 类审批（人类决策）持久化 · 验收单测 · Class-B approval persistence tests.

对应看板卡 **t_xxxxxxxx** 的 7 条验收标准：

1. pending 落库；TTL = 72h；状态机 pending→approved / rejected / expired
2. B 类 TTL 与 ``APPROVAL_TTL_SECONDS`` **解耦**（断言不相等、不共用常量）
3. 批准后写 ``knock``
4. ⭐ **``knock`` 丢失时，游标仍能读到 approved** ← 本卡最关键的防丢断言
5. 任一会话读到 approved → 恢复执行；且**幂等**（同一 approval 只消费一次）
6. 回归：**A 类行为不变** —— ``story_delete`` / ``cron remove`` 仍 600s 同步挂起
7. 回归：现有单测全通过（本文件只做机制级断言，全量见 pytest tests/）

设计依据 · Design:
  ``设计文档「本体身份与号数」`` §六 + 决策记录 v2.2
  ``设计文档「审批与分身衔接」`` §四/§五
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import phase_approval as PA
from shepherd.memory.shared import SharedMemoryManager
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(PA.__file__).resolve().parents[3]


def _code_references(path: Path) -> set[str]:
    """收集源码里**可执行部分**引用的名字/字符串常量（排除 docstring 与注释）.

    用途：断言 B 类模块不引用 A 类常量/表名 —— 而模块文档里提到它们是正常的
    （文档要说清「与 A 类的区别」），所以只查代码，不查注释/文档串。
    """
    import ast

    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                doc_ids.add(id(body[0].value))
    refs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            refs.add(node.id)
        elif isinstance(node, ast.Attribute):
            refs.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in doc_ids:
                refs.add(node.value)
    return refs
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
DEFAULT_CURSOR = "1970-01-01 00:00:00"

AGENT = "agent-a"       # 分身所属 agent（本体与分身同一身份）
OTHER_AGENT = "agent-b"


# ── fixtures ──────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db（Story 库）+ 临时 memory.db（共享记忆库）——两库分离，不碰生产."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    flow_db.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, tmp=tmp_path)


@pytest.fixture
def story(env):
    """一个 3 阶段 Story（Phase 2 就是要请人类放行的那一段）."""
    st = flow_db.create_story(
        title="B 类审批 · Phase 2 请人类放行",
        content="分身执行到需要人类决策的阶段",
        assignee=AGENT,
    )
    phases = [
        flow_db.create_phase(story_id=st.id, title=t, sequence=i + 1)
        for i, t in enumerate(("Phase 1 — 对齐", "Phase 2 — 规划", "Phase 3 — 分解"))
    ]
    return SimpleNamespace(story=st, phases=phases, story_id=st.id, phase2=phases[1])


def _phase_status(phase_id: str) -> str:
    return flow_db.get_phase(phase_id).status


def _raw(env, sql: str, params: tuple = ()):
    conn = sqlite3.connect(env.flow)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _shares(env) -> SharedMemoryManager:
    return SharedMemoryManager(env.memory)


def _unread(env, agent: str = AGENT):
    """游标未读信号（等价于下一轮 context 注入读到的内容）."""
    return _shares(env).get_unread(agent, DEFAULT_CURSOR, limit=50)


def _approve(env, approval_id: str):
    return PA.decide_phase_approval(approval_id, "approve", decided_by="ou_human")


def _backdate(env, approval_id: str) -> None:
    """把 requested_at 回拨到 TTL 之外（模拟 72h 无人决策）· Simulate a timed-out request."""
    conn = sqlite3.connect(env.flow)
    conn.execute(
        "UPDATE issue_phase_approvals SET requested_at = "
        "datetime('now','localtime','-' || (ttl + 60) || ' seconds') WHERE approval_id = ?",
        (approval_id,),
    )
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · pending 落库 + TTL 72h + 状态机
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1PersistAndStateMachine:
    def test_request_persists_pending_with_72h_ttl(self, env, story):
        approval = PA.request_phase_approval(
            story.story_id, story.phase2.id,
            requested_by=f"agent:{AGENT}", target_agent=AGENT, resume_agent=AGENT,
            reason="PRD 需要人类审阅",
            payload={"prd_path": "/tmp/prd.md", "checkpoint": "Phase 2 放行"},
        )

        assert approval.status == PA.STATUS_PENDING
        assert approval.ttl == 72 * 60 * 60 == 259200 == PA.PHASE_APPROVAL_TTL_SECONDS
        assert approval.requested_at
        assert approval.approval_id.startswith("pha-")

        # 真的落库了（不是内存态）
        rows = _raw(env, "SELECT * FROM issue_phase_approvals WHERE approval_id = ?",
                    (approval.approval_id,))
        assert len(rows) == 1
        assert rows[0]["issue_id"] == story.story_id
        assert rows[0]["phase"] == story.phase2.id
        assert rows[0]["status"] == "pending"
        assert rows[0]["ttl"] == 259200

        # payload 可回读（恢复执行所需的一切）
        assert approval.payload_dict()["prd_path"] == "/tmp/prd.md"
        assert approval.expires_at() > approval.requested_at

    def test_request_marks_phase_awaiting_approval(self, env, story):
        """② 阶段标 awaiting_approval（挂起 = 一条记录，不是一个活着的进程）."""
        PA.request_phase_approval(story.story_id, story.phase2.id, requested_by=f"agent:{AGENT}")
        assert _phase_status(story.phase2.id) == PA.PHASE_STATUS_AWAITING

    def test_request_is_not_blocking(self, env, story):
        """② 不阻塞：request 是同步函数（没有 event.wait / 没有 600s 挂起）.

        对照 A 类 ``ApprovalEngine.request`` 是 ``async`` + ``event.wait(timeout)``。
        """
        assert not inspect.iscoroutinefunction(PA.request_phase_approval)
        assert not inspect.iscoroutinefunction(PA.decide_phase_approval)

        # 调用后立即返回，且记录留在 pending（不需要「等」到任何决策）
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        assert PA.get_phase_approval(approval.approval_id).is_pending()

    def test_state_machine_pending_to_approved(self, env, story):
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        decided = PA.decide_phase_approval(approval.approval_id, "approve", "ou_human")
        assert decided is not None
        assert decided.status == PA.STATUS_APPROVED
        assert decided.decided_by == "ou_human"
        assert decided.decided_at
        # 终态不可再迁移（第二次决策不改状态、返回 None）
        assert PA.decide_phase_approval(approval.approval_id, "reject", "someone") is None
        assert PA.get_phase_approval(approval.approval_id).status == PA.STATUS_APPROVED

    def test_state_machine_pending_to_rejected(self, env, story):
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        decided = PA.decide_phase_approval(approval.approval_id, "reject", "ou_human")
        assert decided.status == PA.STATUS_REJECTED
        assert decided.is_pending() is False

    def test_state_machine_pending_to_expired(self, env, story):
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        # 把 requested_at 回拨到 TTL 之外（模拟 72h 无人决策）
        conn = sqlite3.connect(env.flow)
        conn.execute(
            "UPDATE issue_phase_approvals "
            "SET requested_at = datetime('now','localtime','-' || (ttl + 60) || ' seconds') "
            "WHERE approval_id = ?",
            (approval.approval_id,),
        )
        conn.commit()
        conn.close()

        expired = PA.expire_stale_approvals()
        assert approval.approval_id in expired
        assert PA.get_phase_approval(approval.approval_id).status == PA.STATUS_EXPIRED
        # 过期也要解除等待态，避免阶段永久卡住
        assert _phase_status(story.phase2.id) == "in_progress"

    def test_expire_keeps_fresh_pending(self, env, story):
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        assert PA.expire_stale_approvals() == []
        assert PA.get_phase_approval(approval.approval_id).is_pending()

    def test_ttl_is_enforced_on_touch(self, env, story):
        """TTL 不是表上的装饰：任一入口触碰都先清扫（无调度器、无新通路）.

        否则「72h」只是个常量，过期 pending 会以僵尸态永远挂着 —— 正是本卡要修的
        「声明与事实不符」。
        """
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        _backdate(env, approval.approval_id)

        # list：显示的是事实状态（不是僵尸 pending），且等待态被解除
        listed = PA.list_phase_approvals(story_id=story.story_id)
        assert [a.status for a in listed] == [PA.STATUS_EXPIRED]
        assert _phase_status(story.phase2.id) == "in_progress"

        # resume：过期的绝不进恢复清单
        assert PA.resumable_approvals() == []

    def test_expired_pending_does_not_block_re_request(self, env, story):
        """过期后重申请：拿到**新**记录（旧 pending 已清扫，不再幂等命中）."""
        first = PA.request_phase_approval(story.story_id, story.phase2.id,
                                         requested_by=f"agent:{AGENT}")
        _backdate(env, first.approval_id)

        second = PA.request_phase_approval(story.story_id, story.phase2.id,
                                          requested_by=f"agent:{AGENT}")
        assert second.approval_id != first.approval_id
        assert second.is_pending()
        stale = PA.get_phase_approval(first.approval_id)
        assert stale is not None and stale.status == PA.STATUS_EXPIRED
        assert _phase_status(story.phase2.id) == PA.PHASE_STATUS_AWAITING

    def test_duplicate_request_returns_existing_pending(self, env, story):
        """防重复申请：同一 (story, phase, action) 已有 pending → 返回原记录."""
        first = PA.request_phase_approval(story.story_id, story.phase2.id,
                                         requested_by=f"agent:{AGENT}")
        second = PA.request_phase_approval(story.story_id, story.phase2.id,
                                          requested_by=f"agent:{AGENT}")
        assert first.approval_id == second.approval_id
        assert len(PA.list_phase_approvals(story_id=story.story_id, status="pending")) == 1

    def test_invalid_decision_rejected(self, env, story):
        approval = PA.request_phase_approval(story.story_id, story.phase2.id)
        with pytest.raises(ValueError):
            PA.decide_phase_approval(approval.approval_id, "maybe", "x")

    def test_zero_ttl_rejected(self, env, story):
        with pytest.raises(ValueError):
            PA.request_phase_approval(story.story_id, story.phase2.id, ttl=0)


# ══════════════════════════════════════════════════════════════════════
# 验收 2 · B 类 TTL 与 A 类 APPROVAL_TTL_SECONDS 解耦
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2TtlDecoupled:
    def test_ttl_values_are_different(self):
        from shepherd.tools.cron_tool import APPROVAL_TTL_SECONDS as CRON_TTL
        from shepherd.tools.issue_delete import APPROVAL_TTL_SECONDS as DELETE_TTL
        from shepherd.security.self_guard import APPROVAL_TTL_SECONDS as GUARD_TTL

        assert PA.PHASE_APPROVAL_TTL_SECONDS == 259200
        assert DELETE_TTL == CRON_TTL == GUARD_TTL == 600
        assert PA.PHASE_APPROVAL_TTL_SECONDS != DELETE_TTL

    def test_module_does_not_import_a_class_constant(self):
        """不共用常量（源码级断言）：B 类模块的**代码**不引用 APPROVAL_TTL_SECONDS."""
        assert not hasattr(PA, "APPROVAL_TTL_SECONDS")
        assert "APPROVAL_TTL_SECONDS" not in _code_references(Path(PA.__file__))

    def test_persisted_ttl_is_class_b_value(self, env, story):
        """落库的 ttl 是逐条的 B 类值（不是 A 类的 600）."""
        approval = PA.request_phase_approval(story.story_id, story.phase2.id)
        rows = _raw(env, "SELECT ttl FROM issue_phase_approvals WHERE approval_id = ?",
                    (approval.approval_id,))
        assert rows[0]["ttl"] == 259200
        assert rows[0]["ttl"] != 600

    def test_separate_table_from_a_class(self, env, story):
        """物理分表：B 类落 issue_phase_approvals，A 类落 approval_requests。

        ⚠️ 两张表**同库**：``approval/engine.py::default_db_path()`` 就是
        ``paths.get_flow_db_path()``（审批库与流程库是同一个文件），flow.db 的
        运行时自愈会把 ``approval_requests`` 一起建出来（空表）。
        所以「分表」的判据是**记录不混表**，不是「A 类表不在这个文件里」：
        B 类记录只在 ``issue_phase_approvals``，A 类表里一行都不许有。
        """
        approval = PA.request_phase_approval(story.story_id, story.phase2.id)
        names = {r["name"] for r in _raw(env, "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "issue_phase_approvals" in names
        assert "approval_requests" in names  # 同库：DDL 归 approval/engine.py 所有

        # 记录不混表：B 类在 B 表，A 表（approval_requests）零行
        assert _raw(env, "SELECT COUNT(*) AS n FROM approval_requests")[0]["n"] == 0
        assert _raw(
            env,
            "SELECT COUNT(*) AS n FROM issue_phase_approvals WHERE approval_id = ?",
            (approval.approval_id,),
        )[0]["n"] == 1

        # B 类代码里不碰 A 类的表（物理分表）
        code_strings = [s for s in _code_references(Path(PA.__file__)) if isinstance(s, str)]
        assert any("issue_phase_approvals" in s for s in code_strings)
        assert not any("approval_requests" in s for s in code_strings)


# ══════════════════════════════════════════════════════════════════════
# 验收 3 · 批准后写 knock（激活 · 加速）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion3KnockOnApproval:
    def test_approval_writes_knock_to_resume_agent(self, env, story):
        approval = PA.request_phase_approval(
            story.story_id, story.phase2.id,
            requested_by=f"agent:{AGENT}", target_agent=AGENT, resume_agent=AGENT,
        )
        _approve(env, approval.approval_id)

        knocks = [m for m in _unread(env, AGENT) if m.predicate == PA.PREDICATE_KNOCK]
        assert len(knocks) == 1
        knock = json.loads(knocks[0].object)
        assert knock["type"] == "knock"
        assert knock["event"] == "approval_decided"
        assert knock["approval_id"] == approval.approval_id
        assert knock["story_id"] == story.story_id
        assert knock["status"] == PA.STATUS_APPROVED

    def test_decision_also_writes_cursor_signal(self, env, story):
        """④ 通路（游标信号）+ 加速（knock）两条都写."""
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}", resume_agent=AGENT)
        _approve(env, approval.approval_id)
        decided = [m for m in _unread(env, AGENT) if m.predicate == PA.PREDICATE_APPROVAL_DECIDED]
        assert len(decided) == 1
        assert approval.approval_id in decided[0].object

    def test_request_signal_reaches_decider(self, env, story):
        """③ 申请本身就是一条给应决策方的共享记忆信号（传递）."""
        PA.request_phase_approval(
            story.story_id, story.phase2.id,
            requested_by=f"agent:{AGENT}", target_agent="muyangren",
            reason="需要放行",
        )
        reqs = [m for m in _unread(env, "muyangren")
                if m.predicate == PA.PREDICATE_APPROVAL_REQUEST]
        assert len(reqs) == 1
        assert "需要放行" in reqs[0].object

    def test_knock_not_written_when_no_agent(self, env, story):
        """没有 resume agent → 不发 knock（不猜目标）."""
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        _approve(env, approval.approval_id)
        assert [m for m in _unread(env, AGENT) if m.predicate == PA.PREDICATE_KNOCK] == []


# ══════════════════════════════════════════════════════════════════════
# 验收 4 · ⭐ knock 丢失时游标仍能读到 approved（防丢底线）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion4KnockLostStillRecoverable:
    def test_knock_lost_cursor_still_reads_approved(self, env, story, monkeypatch):
        """⭐ 最关键的断言：knock 丢了，下一轮 context 注入仍读得到 decided."""
        approval = PA.request_phase_approval(
            story.story_id, story.phase2.id,
            requested_by=f"agent:{AGENT}", target_agent=AGENT, resume_agent=AGENT,
        )
        # 模拟 knock 整条通路丢失
        monkeypatch.setattr(PA, "_emit_knock", lambda *a, **k: None)

        decided = _approve(env, approval.approval_id)
        assert decided.status == PA.STATUS_APPROVED

        # ① 真实注入路径（context builder 的「📨 共享记忆（新信号）」）仍能看到 decided
        from shepherd.context.builder import ContextBuilder

        class _Shim:
            """只提供 db_path 的最小壳：跑的是**真实的**注入实现（不是测试替身逻辑）."""

            _query_legacy_signals = ContextBuilder._query_legacy_signals

            def __init__(self, db_path):
                self.db_path = db_path

        block = ContextBuilder._inject_shared_signals(_Shim(env.memory), AGENT)
        assert "共享记忆（新信号）" in block
        assert approval.approval_id in block
        assert PA.STATUS_APPROVED in block

        # ② 持久对象兜底：即使信号也丢，恢复查询照样读得到
        monkeypatch.setattr(PA, "_emit_signal", lambda *a, **k: None)
        assert [a.approval_id for a in PA.resumable_approvals(AGENT)] == [approval.approval_id]

    def test_knock_write_failure_does_not_break_decision(self, env, story, monkeypatch):
        """knock 写失败只是加速失败 —— 决策本身必须成功（fail-open 于激活）. """
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}", resume_agent=AGENT)

        class _Boom:
            def __init__(self, *a, **k):
                pass

            def write(self, **k):
                raise RuntimeError("memory db down")

        monkeypatch.setattr(PA, "SharedMemoryManager", _Boom, raising=False)
        monkeypatch.setattr("shepherd.memory.shared.SharedMemoryManager", _Boom)

        decided = PA.decide_phase_approval(approval.approval_id, "approve", "ou_human")
        assert decided is not None and decided.approved()
        assert PA.resumable_approvals(AGENT)[0].approval_id == approval.approval_id


# ══════════════════════════════════════════════════════════════════════
# 验收 5 · 任一会话恢复执行 + 幂等（同一 approval 只消费一次）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion5ResumeAndIdempotency:
    def test_any_session_can_resume(self, env, story):
        """⑤ 不要求原会话存活：换一个具现（另一 agent 标识）照样能续."""
        approval = PA.request_phase_approval(
            story.story_id, story.phase2.id,
            requested_by=f"agent:{AGENT}", resume_agent=AGENT,
            payload={"story_id": story.story_id, "next": "把 PRD 交给人类审阅"},
        )
        _approve(env, approval.approval_id)

        resumable = PA.resumable_approvals()  # 不带 agent：任何具现
        assert [a.approval_id for a in resumable] == [approval.approval_id]

        consumed = PA.consume_phase_approval(approval.approval_id, consumed_by=OTHER_AGENT)
        assert consumed is not None
        assert consumed.consumed_by == OTHER_AGENT
        # 恢复执行所需的上下文原样带回
        assert consumed.payload_dict()["story_id"] == story.story_id
        assert consumed.payload_dict()["next"] == "把 PRD 交给人类审阅"

    def test_consume_is_idempotent(self, env, story):
        """⑤ 同一 approval 只消费一次（第二次返回 None，不重复施工）."""
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}", resume_agent=AGENT)
        _approve(env, approval.approval_id)

        assert PA.consume_phase_approval(approval.approval_id, "s1") is not None
        assert PA.consume_phase_approval(approval.approval_id, "s2") is None
        # 消费后不再出现在恢复清单
        assert PA.resumable_approvals() == []
        assert PA.get_phase_approval(approval.approval_id).consumed_at

    def test_pending_or_rejected_not_resumable(self, env, story):
        pending = PA.request_phase_approval(story.story_id, story.phase2.id,
                                           requested_by=f"agent:{AGENT}", resume_agent=AGENT)
        assert PA.resumable_approvals() == []          # 还没批
        assert PA.consume_phase_approval(pending.approval_id, "s1") is None  # 未批不能消费

        PA.decide_phase_approval(pending.approval_id, "reject", "ou_human")
        assert PA.resumable_approvals() == []          # 拒绝不可恢复

    def test_phase_released_after_decision(self, env, story):
        """批复后阶段回到执行现场（恢复不要求原会话）."""
        approval = PA.request_phase_approval(story.story_id, story.phase2.id,
                                            requested_by=f"agent:{AGENT}")
        assert _phase_status(story.phase2.id) == PA.PHASE_STATUS_AWAITING
        _approve(env, approval.approval_id)
        assert _phase_status(story.phase2.id) == "in_progress"
        PA.consume_phase_approval(approval.approval_id, AGENT)
        assert _phase_status(story.phase2.id) == "in_progress"


# ══════════════════════════════════════════════════════════════════════
# 验收 6 · 回归：A 类行为不变（600s 同步挂起）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion6AClassUnchanged:
    def test_approval_tools_semantics_unchanged(self):
        from shepherd.gateway.status import APPROVAL_TOOLS

        # 本集合是**追加式注册表**（status.py:34 注释即扩展点）：新增 A 类工具
        # （如 project_create · §13 裁定 2 的「建项目需人类授权」）时同步更新此处
        # —— 锁的是「有哪些 A 类」，语义（guard + 600s + fail-closed）由下一个用例锁。
        # 归档闸门卡（2026-09-19）：story_archive 追加 —— 目标未完成 / 本会话新建时，
        # 智能体发起的归档需人类授权（tools/story_archive.archive_gate）。
        # 2026-09-27：cron **移出** —— 它只有 remove 一个 action 需审批，放进本集合
        # 会让只读的 list / show 也自成一条消息 + 多一条完成行（force=True 的后果
        # 不止「不节流」）。remove 的审批由审批引擎独立发卡（600s + guard，见下一个
        # 用例），与状态层无关。
        assert APPROVAL_TOOLS == frozenset(
            {"story_delete", "project_create", "story_archive"}
        )
        assert "story_approval" not in APPROVAL_TOOLS  # B 类：登记即返回，不阻塞
        assert "project_list" not in APPROVAL_TOOLS    # 只读：无门禁

    def test_a_class_still_uses_600s_and_guard(self):
        """story_delete / cron remove 仍是 600s + approval_guard（同步挂起）."""
        delete_src = Path(
            __import__("shepherd.tools.issue_delete", fromlist=["x"]).__file__
        ).read_text(encoding="utf-8")
        cron_src = Path(
            __import__("shepherd.tools.cron_tool", fromlist=["x"]).__file__
        ).read_text(encoding="utf-8")

        assert "APPROVAL_TTL_SECONDS = 600" in delete_src
        assert "timeout=APPROVAL_TTL_SECONDS" in delete_src
        assert "approval_guard(" in delete_src
        assert "APPROVAL_TTL_SECONDS = 600" in cron_src
        assert "timeout=APPROVAL_TTL_SECONDS" in cron_src
        assert "approval_guard(" in cron_src

    def test_approval_engine_state_machine_unchanged(self, tmp_path):
        """A 类引擎状态机仍是 pending→approved/rejected/**timeout**（未动）."""
        from shepherd.approval.engine import ApprovalEngine, VALID_STATUSES

        assert VALID_STATUSES == ("pending", "approved", "rejected", "timeout")
        engine = ApprovalEngine(db_path=str(tmp_path / "a-class.db"))
        assert engine.list_pending() == []

    def test_refresh_phase_statuses_does_not_bypass_awaiting(self, env, story):
        """B 类保护：refresh_phase_statuses 不得把 awaiting_approval 刷成 done/in_progress.

        否则审批闸门会被绕过、下游阶段被提前解锁。
        """
        # Phase 2 的任务全部完成 —— 旧逻辑会立刻把它刷成 done 并解锁 Phase 3
        for i in range(2):
            t = flow_db.create_task(story.phase2.id, story.story_id, f"T{i}", i + 1, AGENT)
            flow_db.update_task_status(t.id, "done")

        PA.request_phase_approval(story.story_id, story.phase2.id, requested_by=f"agent:{AGENT}")
        flow_db.refresh_phase_statuses(story.story_id)

        assert _phase_status(story.phase2.id) == PA.PHASE_STATUS_AWAITING
        assert _phase_status(story.phases[2].id) == "open"  # 下一阶段未被解锁

    def test_story_complete_blocked_while_awaiting(self, env, story):
        """等待审批的阶段不算完成 → story_flow(action="complete") 依然被 L3 硬拦截."""
        for i in range(2):
            t = flow_db.create_task(story.phase2.id, story.story_id, f"T{i}", i + 1, AGENT)
            flow_db.update_task_status(t.id, "done")
        PA.request_phase_approval(story.story_id, story.phase2.id, requested_by=f"agent:{AGENT}")

        ok, reason, missing = flow_db.check_story_complete(story.story_id)
        assert ok is False
        assert any("awaiting_approval" in m for m in missing)

    def test_story_delete_cascades_approvals(self, env, story):
        """Story 删除时 B 类审查记录一并清理（不留孤儿）."""
        PA.request_phase_approval(story.story_id, story.phase2.id)
        assert flow_db.delete_story(story.story_id) is True
        assert _raw(env, "SELECT * FROM issue_phase_approvals WHERE issue_id = ?",
                    (story.story_id,)) == []


# ══════════════════════════════════════════════════════════════════════
# 工具层 · tools/story_approval.py（LLM 可见入口）
# ══════════════════════════════════════════════════════════════════════

class TestToolSurface:
    @pytest.fixture
    def tool(self, env, monkeypatch):
        from shepherd.tools import issue_approval as T

        monkeypatch.setenv("SHEPHERD_PROFILE", AGENT)
        return T

    async def test_tool_registered_for_llm(self):
        """工具必须同时出现在 tools/__init__ 与 core/loop 注册表（否则 LLM 看不到）."""
        from shepherd.core.loop import _build_registry
        from shepherd.tools import STORY_APPROVAL_TOOL_DEF

        assert STORY_APPROVAL_TOOL_DEF["name"] == "story_approval"
        names = {t["name"] for t in _build_registry().get_schemas()}
        assert "story_approval" in names
        assert "story_delete" in names  # A 类仍在

    async def test_tool_request_decide_resume_roundtrip(self, env, story, tool):
        raw = await tool.handler(action="request", story_id=story.story_id,
                                phase_id=story.phase2.id, reason="PRD 请审阅")
        out = json.loads(raw)
        assert out["status"] == "pending"
        assert out["blocking"] is False
        approval_id = out["approval_id"]
        assert _phase_status(story.phase2.id) == PA.PHASE_STATUS_AWAITING

        # 重复 request 不产生第二条
        again = json.loads(await tool.handler(action="request", story_id=story.story_id,
                                             phase_id=story.phase2.id))
        assert again["approval_id"] == approval_id

        decided = json.loads(await tool.handler(action="decide", approval_id=approval_id,
                                                decision="approve", decided_by="ou_human"))
        assert decided["status"] == PA.STATUS_APPROVED

        resumed = json.loads(await tool.handler(action="resume"))
        assert resumed["resumed"] == 1
        assert resumed["items"][0]["approval_id"] == approval_id
        assert resumed["items"][0]["payload"]["story_id"] == story.story_id

        # 幂等：再 resume 一次什么也不做
        assert json.loads(await tool.handler(action="resume"))["resumed"] == 0

        listed = json.loads(await tool.handler(action="list", story_id=story.story_id))
        assert listed["count"] == 1
        assert listed["items"][0]["consumed_by"] == AGENT

    async def test_tool_errors(self, env, tool):
        assert "error" in json.loads(await tool.handler(action="bogus"))
        assert "error" in json.loads(await tool.handler(action="request"))
        assert "error" in json.loads(await tool.handler(action="request", story_id="story-nope"))
        assert "error" in json.loads(await tool.handler(action="decide"))
        missing = json.loads(await tool.handler(action="decide", approval_id="pha-nope",
                                                decision="approve"))
        assert "error" in missing

    async def test_tool_resume_nothing(self, env, tool):
        out = json.loads(await tool.handler(action="resume"))
        assert out["resumed"] == 0
