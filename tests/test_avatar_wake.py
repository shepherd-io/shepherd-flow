"""🔔 D1 · 具现模块「唤醒」入口 · 验收单测 · The wake primitive (single entry).

对应看板卡 ``t_xxxxxxxx`` 的 3 条验收标准：

1. ⭐ **AST 级 caller 断言**：生产代码里 **cron 路径真的调用 ``wake()``**
   （不是「函数存在」）—— 治「孤儿能力」的根治手段
2. 定时执行拿到的是**新现场 id + 新号数**（不再复用 ``cron:<job id>``）；
   且**两次运行的输入一致**（可复现原则：不含继承状态）
3. 回归：全量单测通过；未涉及路径行为不变

设计依据 · Design:
  ``设计文档「具现线程模型」``
  —— §一「🔑 定时器不自己造执行现场」+ §五 1 / 2
  ``设计文档「具现线程模型」`` §三 **D1**
  ``设计文档「具现术语表」``（**具现**，不写「具象」）
  前序卡：C1 · C2 · C3 · C4 · 开关

⚠️ 本文件第 1 条是重点：**「模块做完了、测试全绿、但没人调用」**已经出现过三次
（``bind_flow()`` / ``expire_stale_approvals()`` / avatar 四层）——所以调用点必须有
**断言**盯着，而不是靠人记得。
"""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd.core import kernel as _kernel
from shepherd.cron import executor as _executor
from shepherd.flow import avatar as AV
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_queue as AQ
from shepherd.flow import avatar_wake as W
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
EXECUTOR_PY = Path(_executor.__file__)
KERNEL_PY = Path(_kernel.__file__)
WAKE_PY = Path(W.__file__)

HOST = "agent-a"
FLAG = "flow.avatar.enabled"


# ── helpers ──────────────────────────────────────────────────────────

def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """显式上限（单测不依赖真实实例配置 · tests never touch the real instance）."""
    return AV.AvatarLimits(
        max_active_per_agent=per_agent,
        max_active_global=global_cap,
        max_suspended=suspended,
    )


def _raw(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _rows(db_path: str) -> list[sqlite3.Row]:
    return _raw(db_path, "SELECT * FROM avatar_incarnations ORDER BY number, id")


def _record(agent: str, number: int) -> AV.AvatarIncarnation:
    """取一条分身记录（不存在则 fail loudly —— 断言里不想写 Optional 噪音）."""
    incarnation = AV.get(agent, number)
    assert incarnation is not None, f"avatar {agent}#{number} not found"
    return incarnation


def _calls_inside(path: Path, func_name: str, attr_name: str) -> bool:
    """``func_name`` 的函数体内是否**真的调用了** ``attr_name``（AST 级断言）.

    比字符串 grep 强：不会被注释 / 文档串里的同名文字骗过去。
    同时认两种调用形态：``x.name(...)``（属性）与 ``name(...)``（本模块函数）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Call):
                continue
            func = inner.func
            if isinstance(func, ast.Attribute) and func.attr == attr_name:
                return True
            if isinstance(func, ast.Name) and func.id == attr_name:
                return True
    return False


def _kwarg_value(path: Path, func_name: str, callee: str, kwarg: str) -> ast.expr | None:
    """``func_name`` 体内对 ``callee(...)`` 的调用，``kwarg`` 关键字实参的 AST 节点."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Call):
                continue
            func = inner.func
            name = (
                func.attr if isinstance(func, ast.Attribute)
                else func.id if isinstance(func, ast.Name)
                else ""
            )
            if name != callee:
                continue
            for kw in inner.keywords:
                if kw.arg == kwarg:
                    return kw.value
    return None


def _job(**overrides) -> dict:
    """一个最小 agent 参与程度的定时任务定义（**不含**运行期字段）."""
    job = {
        "id": "job-777",
        "name": "daily check",
        "owner": HOST,
        "participation": "agent",
        "agent_segment": "归纳结论",
        "prompt": "go",
    }
    job.update(overrides)
    return job


def _fake_loop(seen: list[dict], text: str = "done"):
    """假 ``agent_loop``：把「**现场 id** 与**输入**」记下来（不改被测代码）."""
    async def _loop(prompt, config, **kwargs):
        seen.append({"prompt": prompt, "kwargs": kwargs})
        return text

    return _loop


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_toggle_freeze():
    """会话级开关冻结是**模块级全局** → 用例之间必须清空（否则污染下一个用例）."""
    AL.clear_toggle_freeze()
    yield
    AL.clear_toggle_freeze()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 临时**配置根**（不碰生产实例）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · ⭐ AST 级 caller 断言：生产代码的 cron 路径**真的调用** wake()
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1CronPathReallyWakes:

    def test_default_agent_runner_calls_wake(self):
        """⭐ 定时执行体**真的调用** ``avatar_wake.wake()`` —— 不是「函数存在」."""
        assert _calls_inside(EXECUTOR_PY, "default_agent_runner", "wake"), (
            "cron/executor.py::default_agent_runner 内没有对 wake() 的调用 —— "
            "这正是「孤儿能力」的形态：入口做完了但没人用"
        )

    def test_cron_path_no_longer_mints_its_own_scene_id(self):
        """自造现场 id 的字面量已消失（``cron:<job id>`` 是这次要消灭的越权）."""
        source = EXECUTOR_PY.read_text(encoding="utf-8")
        assert 'f"cron:{' not in source
        assert "cron:{job" not in source
        assert "cron:{job.get" not in source

    def test_session_id_passed_to_agent_loop_comes_from_the_wake(self):
        """⭐ 传给 ``agent_loop`` 的 ``session_id`` **来自唤醒结果**（AST 级）.

        三种坏形态都会被这一条挡住：写字面量、拼 f-string、调用方自己造 id。

        **契约变更（卡片：执行内核统一）**：模型那一轮已收敛到执行内核（``core/kernel.py``），
        ``agent_loop`` 的调用点从本模块搬进内核 ⇒ 断言由一跳改为**两跳**：
        ① 本模块把「唤醒结果的 ``.session_id``」原样**声明**进 ``ExecutionSpec``；
        ② 内核把「装配结果的 ``.session_id``」交给 ``agent_loop``
           （``assemble`` 由 ``spec.session_id`` 填它，另有内核用例钉住这条装配）。
        两跳合起来仍等价于「交给模型的现场 id 来自唤醒」；且**没有任何一跳**接受字面量 /
        f-string / 自己现造的 id —— 三种坏形态要在两处同时成立才可能漏网。
        """
        declared = _kwarg_value(
            EXECUTOR_PY, "default_agent_runner", "ExecutionSpec", "session_id"
        )
        assert declared is not None, "声明里没有 session_id 参数"
        assert isinstance(declared, ast.Attribute) and declared.attr == "session_id", (
            f"session_id 必须是「唤醒结果的 .session_id」，实际是 {ast.dump(declared)}"
        )
        assert not isinstance(declared, ast.JoinedStr)

        handed = _kwarg_value(KERNEL_PY, "_agent_loop_runner", "agent_loop", "session_id")
        assert handed is not None, "内核调用 agent_loop 时没有 session_id 关键字实参"
        assert isinstance(handed, ast.Attribute) and handed.attr == "session_id", (
            f"内核必须把「装配结果的 .session_id」交给模型，实际是 {ast.dump(handed)}"
        )
        assert not isinstance(handed, ast.JoinedStr)

    def test_deliver_is_the_matching_half_of_wake(self):
        """只唤醒不交付 = 额度永久泄漏 → 交付调用点同样必须有断言盯着."""
        assert _calls_inside(EXECUTOR_PY, "default_agent_runner", "deliver")


# ══════════════════════════════════════════════════════════════════════
# 验收 2a · 唤醒原语：现场 id + 号数 + 初始绑定（由具现模块生成）
# ══════════════════════════════════════════════════════════════════════

class TestWakePrimitive:

    def test_each_wake_mints_a_new_scene_id_and_a_new_number(self, env):
        """**一次唤醒 = 一个具现**：现场 id 与号数都全新（号数用完即弃）."""
        first = W.wake(W.WAKER_CRON, "job-777", agent=HOST, story_id="st-1")
        second = W.wake(W.WAKER_CRON, "job-777", agent=HOST, story_id="st-1")

        assert first.session_id and second.session_id
        assert first.session_id != second.session_id, "同一个 job 两次唤醒必须**两个现场**"
        assert first.number == 1 and second.number == 2, "号数单调递增、用完即弃"
        assert first.waker == W.WAKER_CRON
        assert first.incarnated and second.incarnated

    def test_scene_id_is_not_bound_to_a_specific_source(self, env):
        """🔴 现场 id **不绑定任何一次具体来源** —— 修前正是「一个 job 固定一个 id」."""
        first = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        second = W.wake(W.WAKER_CRON, "job-777", agent=HOST)

        assert "job-777" not in first.session_id
        assert "job-777" not in second.session_id
        assert first.session_id.startswith(f"{W.WAKER_CRON}{W.SCENE_ID_SEP}")
        assert first.source == "job-777", "来源仍**可追溯**（只是不参与现场 id 的生成）"

    def test_initial_binding_lands_in_attribution_and_is_queryable(self, env):
        """初始绑定（本体 + 脉络 + 现场）落库，且**可按现场 id 反查**（归属可查）."""
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST, story_id="st-1")

        record = _record(HOST, result.number)
        assert record.session_id == result.session_id
        assert record.story_id == "st-1"
        assert record.is_active() and record.ended_at == ""

        # 反查路径与 C4 结束路径同一口径（不需要额外映射表）
        assert [r.number for r in AL.open_incarnations(result.session_id, agent=HOST)] == [1]

    @pytest.mark.parametrize("waker", W.VALID_WAKERS)
    def test_all_glossary_wakers_are_accepted(self, env, waker):
        """唤醒源取值 = 术语表 §7 的封闭集合（``thread | cron | delegation | flute``）."""
        result = W.wake(waker, "src-1", agent=HOST)
        assert result.waker == waker
        assert result.session_id.startswith(f"{waker}:")

    def test_unknown_waker_fails_loudly(self, env):
        """未知唤醒源 → 报错（**不回退成默认值**：那会让审计链的断点查不出来）."""
        with pytest.raises(ValueError) as excinfo:
            W.wake("human", "chat-1", agent=HOST)
        assert "human" in str(excinfo.value)
        assert _rows(env.flow) == [], "报错前不得写下任何记录"

    def test_human_channel_is_not_a_waker(self, env):
        """术语表 §7：**人类通道不在唤醒源里**（唤醒模型 = 系统自我调度框架）."""
        assert "human" not in W.VALID_WAKERS
        assert set(W.VALID_WAKERS) == {"thread", "cron", "delegation", "flute"}

    def test_payload_is_carried_and_never_inherited(self, env):
        """载荷 = 唤醒源给的**确定输入**；返回值原样带回（本模块不改内容）."""
        payload = {"job": "job-777", "prompt": "go"}
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST, payload=payload)
        assert result.payload == payload

        unrelated = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        assert unrelated.payload == {}, "新现场**不继承**上一次的载荷"

    def test_gateway_session_id_is_persisted_when_known(self, env):
        """#461-A · 系统唤醒给出真实 runtime 会话 id ⇒ 落库到 ``gateway_session_id``.

        两个标识各归各位：``session_id`` 仍是现场 id（``flute:<uuid>``），
        ``gateway_session_id`` 是 ``sessions.id``（真实 runtime 会话）。
        """
        gateway_session = "5f2c4d8e-runtime-session"
        result = W.wake(
            W.WAKER_FLUTE, "conv-1", agent=HOST, scope=AV.SCOPE_FLUTE,
            gateway_session_id=gateway_session,
        )
        assert result.session_id.startswith("flute:")
        assert result.gateway_session_id == gateway_session
        assert result.incarnation is not None
        assert result.incarnation.gateway_session_id == gateway_session

        row = _rows(env.flow)[0]
        assert row["session_id"] == result.session_id
        assert row["gateway_session_id"] == gateway_session
        # 读面（AvatarIncarnation）也带得回来
        assert _record(HOST, 1).gateway_session_id == gateway_session
        assert result.to_dict()["gateway_session_id"] == gateway_session

    def test_gateway_session_id_is_empty_when_unknown(self, env):
        """未提供 ⇒ 空串 = 未知（不按时间窗口猜、不伪造）."""
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        assert result.gateway_session_id == ""
        assert _rows(env.flow)[0]["gateway_session_id"] == ""
        assert _record(HOST, 1).gateway_session_id == ""

    def test_gateway_session_id_can_come_from_payload(self, env):
        """网关的载荷口径 ``payload["gateway_session_id"]`` 也认（显式参数优先）."""
        result = W.wake(
            W.WAKER_FLUTE, "conv-2", agent=HOST, scope=AV.SCOPE_FLUTE,
            payload={"gateway_session_id": "from-payload"},
        )
        assert result.gateway_session_id == "from-payload"
        assert _rows(env.flow)[0]["gateway_session_id"] == "from-payload"

        explicit = W.wake(
            W.WAKER_FLUTE, "conv-3", agent=HOST, scope=AV.SCOPE_FLUTE,
            gateway_session_id="from-arg",
            payload={"gateway_session_id": "from-payload"},
        )
        assert explicit.gateway_session_id == "from-arg"


class TestWakeIsFailSoft:

    def test_deferred_wake_still_returns_a_scene_and_queues_the_task(self, env):
        """额度满 = **推迟**（不是拒绝）：现场照给、任务落持久队列（**不丢**）."""
        limits = _limits(per_agent=1)
        held = W.wake(W.WAKER_CRON, "job-1", agent=HOST, limits=limits)
        assert held.incarnated

        deferred = W.wake(W.WAKER_CRON, "job-2", agent=HOST, limits=limits)
        assert deferred.outcome == AL.START_DEFERRED
        assert deferred.number == 0, "推迟 = **不启动**（不分配号数）"
        assert deferred.session_id, "但现场 id 仍然给 —— 否则定时任务会静默不跑"
        assert deferred.session_id != held.session_id

        waiting = [e for e in AQ.list_entries(HOST) if e.session_id == deferred.session_id]
        assert waiting and waiting[0].state == AQ.QUEUE_WAITING, "任务在 flow.db 里活着"
        assert AV.count_active(HOST) == 1, "推迟不占额度"

    def test_disabled_governance_gives_a_scene_but_registers_nothing(self, env):
        """开关关 → 不登记（等于接线前）；**现场 id 照给**（定时任务照跑）."""
        (env.home).mkdir(parents=True, exist_ok=True)
        with open(env.home / "shared.yaml", "w") as fh:
            yaml.safe_dump({"flow": {"avatar": {"enabled": False}}}, fh)
        AL.clear_toggle_freeze()

        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        assert result.outcome == AL.START_DISABLED
        assert result.number == 0
        assert result.session_id, "关闭 ≠ 拿不到现场 id"
        assert _rows(env.flow) == [], "关闭 = 不写表 / 不分配号数 / 不占额度"
        assert AQ.list_entries(HOST) == []

    def test_wake_returns_a_usable_scene_even_if_registration_breaks(self, env, monkeypatch):
        """登记层炸了也**不阻断**（治理层坏了不能让定时任务变形）—— 但绝不静默."""
        def _boom(*args, **kwargs):
            raise sqlite3.OperationalError("flow.db unavailable")

        monkeypatch.setattr(AL, "on_session_start", _boom)
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        assert result.outcome == AL.START_ERROR
        assert result.session_id and result.number == 0

    def test_missing_identity_is_reported_not_silent(self, env):
        """缺身份（拿不到本体）→ ``skipped`` + 现场仍可用（上游据此记日志）."""
        result = W.wake(W.WAKER_CRON, "job-777", agent="")
        assert result.outcome == AL.START_SKIPPED
        assert result.session_id


# ══════════════════════════════════════════════════════════════════════
# 验收 2b · 交付：唤醒段的另一半（只唤醒不交付 = 额度永久泄漏）
# ══════════════════════════════════════════════════════════════════════

class TestDeliver:

    def test_deliver_closes_the_incarnation_and_releases_the_quota(self, env):
        """交付 = 唤醒段结束 → 记「止」+ 额度释放（否则系统静默停摆）."""
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        assert AV.count_active(HOST) == 1

        ended = W.deliver(result)
        assert ended, "交付必须真的走到结束路径"
        record = _record(HOST, result.number)
        assert record.ended_at and record.state == AV.STATE_RELEASED
        assert record.end_reason == AL.END_REASON_FINISHED
        assert AV.count_active(HOST) == 0
        assert AL.open_incarnations(result.session_id, agent=HOST) == []

    def test_failed_delivery_is_still_a_delivery(self, env):
        """**失败也是交付**（否则失败的唤醒永不结束）—— 且走 C4 失败回收语义."""
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        W.deliver(result, failed=True)

        record = _record(HOST, result.number)
        assert record.ended_at
        assert record.end_reason == AL.END_REASON_FAILED
        assert AV.count_active(HOST) == 0
        assert AV.count_suspended(HOST) == 0, "异常结束**不占挂起上限**（C4 硬边界）"

    def test_deliver_is_idempotent(self, env):
        """重复交付不重算、不报错（同一个现场只结束一次）."""
        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        assert W.deliver(result)
        assert W.deliver(result) == []
        assert _record(HOST, result.number).ended_at

    def test_deliver_cancels_the_stale_waiting_entry(self, env):
        """推迟的现场**已跑过** → 它的等待项是过期凭据，交付时取消（否则会拉起幽灵具现）."""
        limits = _limits(per_agent=1)
        W.wake(W.WAKER_CRON, "job-1", agent=HOST, limits=limits)
        deferred = W.wake(W.WAKER_CRON, "job-2", agent=HOST, limits=limits)
        assert deferred.queued is not None

        W.deliver(deferred)
        entry = AQ.get(int(deferred.queued.id))
        assert entry is not None, "队列项丢了 —— 那正是「静默丢任务」"
        assert entry.state == AQ.QUEUE_CANCELLED

    def test_deliver_never_raises_when_the_end_path_breaks(self, env, monkeypatch):
        """结束路径炸了 → 记 ERROR 并返回空（**不把业务失败再变形一次**）."""
        def _boom(*args, **kwargs):
            raise RuntimeError("end path exploded")

        result = W.wake(W.WAKER_CRON, "job-777", agent=HOST)
        monkeypatch.setattr(AL, "on_session_end", _boom)
        assert W.deliver(result) == []

    def test_deliver_without_a_scene_id_warns_and_returns(self, env):
        """没有现场 id = 无法收尾 → 明确告警（绝不静默当成「交付完了」）."""
        assert W.deliver("") == []
        assert W.deliver(W.WakeResult(session_id="", waker=W.WAKER_CRON)) == []


# ══════════════════════════════════════════════════════════════════════
# 验收 2c · 定时执行端到端：新现场 + 新号数 + 输入一致（可复现原则）
# ══════════════════════════════════════════════════════════════════════

class TestCronRunEndToEnd:

    async def _run(self, monkeypatch, seen: list[dict], job: dict | None = None, text="done"):
        import shepherd.core.loop as loop_mod

        monkeypatch.setattr(loop_mod, "agent_loop", _fake_loop(seen, text))
        owner_env = _executor.OwnerEnvironment(owner=HOST, config={"max_turns": 3})
        return await _executor.default_agent_runner(job or _job(), None, env=owner_env)

    async def test_two_runs_get_new_scene_new_number_and_identical_input(self, env, monkeypatch):
        """⭐ 两次运行：**现场 id 与号数都不同**，而**输入完全一致**.

        「可复现原则」（术语表 §13）：现场每次由确定的输入构造，**不含继承状态**。
        修前两次跑的是同一个 ``cron:job-777`` —— 同一个身份、同一条线。
        """
        seen: list[dict] = []
        text = await self._run(monkeypatch, seen)
        text2 = await self._run(monkeypatch, seen)
        assert text == text2 == "done"

        first, second = seen
        scene_ids = [first["kwargs"]["session_id"], second["kwargs"]["session_id"]]
        assert scene_ids[0] != scene_ids[1], "两次唤醒必须是**两个现场**"
        assert all(sid.startswith(f"{W.WAKER_CRON}:") for sid in scene_ids)
        assert not any(sid.startswith("cron:job-777") for sid in scene_ids), (
            "不再复用 cron:<job id>（一个 job 固定一个 id 是粒度错位）"
        )

        # 输入一致：同 prompt、无继承状态（不传 session_history）
        assert first["prompt"] == second["prompt"]
        assert "session_history" not in first["kwargs"]
        assert "session_history" not in second["kwargs"]
        assert first["kwargs"]["profile"] == second["kwargs"]["profile"] == HOST

        # 号数：两次运行两条记录，**各自独立**
        rows = _rows(env.flow)
        assert [int(r["number"]) for r in rows] == [1, 2]
        assert [r["session_id"] for r in rows] == scene_ids
        assert [r["issue_id"] for r in rows] == ["", ""]
        # #461-A · cron 通道没有真实 runtime session id ⇒ 留空 = 未知（不猜）
        assert [r["gateway_session_id"] for r in rows] == ["", ""]

        # 交付即收尾：跑完额度**不残留**（只唤醒不交付 = 永久泄漏）
        assert all(r["ended_at"] for r in rows)
        assert [r["end_reason"] for r in rows] == [
            AL.END_REASON_FINISHED, AL.END_REASON_FINISHED,
        ]
        assert AV.count_active(HOST) == 0

    async def test_run_carries_the_story_binding_into_the_incarnation(self, env, monkeypatch):
        """脉络（Story）作为**初始绑定**跟着唤醒走（绑定模式解析结果优先）."""
        seen: list[dict] = []
        job = _job(story_binding_resolved={"story_id": "st-9", "mode": "singleton"})
        await self._run(monkeypatch, seen, job=job)

        rows = _rows(env.flow)
        assert [r["issue_id"] for r in rows] == ["st-9"]

    async def test_payload_fingerprint_is_stable_across_runs(self, env, monkeypatch):
        """载荷（**确定输入**）的指纹两次一致 —— 「可复现」因此可事后核对."""
        job = _job()
        assert _executor._wake_payload(job, None) == _executor._wake_payload(job, None)
        first = W._payload_fingerprint(_executor._wake_payload(job, None))
        second = W._payload_fingerprint(_executor._wake_payload(job, None))
        assert first == second and first != "-"

        # 🔴 运行期字段不进载荷（每次都可能变 → 掺进去，「输入是否一致」永远答「否」）
        noisy = _job(run_marker="2026-09-14T09:00:00", last_run="2026-09-13T09:00:00")
        assert _executor._wake_payload(noisy, None) == _executor._wake_payload(job, None)

    async def test_failed_run_still_delivers_and_leaves_no_leak(self, env, monkeypatch):
        """异常跑完也算**交付**：额度释放、原因记为 ``failed`` —— 且异常照常上抛."""
        import shepherd.core.loop as loop_mod

        async def _boom(prompt, config, **kwargs):
            raise RuntimeError("agent exploded")

        monkeypatch.setattr(loop_mod, "agent_loop", _boom)
        owner_env = _executor.OwnerEnvironment(owner=HOST, config={"max_turns": 3})
        with pytest.raises(RuntimeError):
            await _executor.default_agent_runner(_job(), None, env=owner_env)

        rows = _rows(env.flow)
        assert len(rows) == 1
        assert rows[0]["ended_at"] and rows[0]["end_reason"] == AL.END_REASON_FAILED
        assert AV.count_active(HOST) == 0

    async def test_cron_context_marker_still_set_around_the_run(self, env, monkeypatch):
        """回归：递归防护的执行前提（``CRON_CONTEXT_ENV``）在唤醒改动后仍然生效."""
        import os

        seen: list[dict] = []

        async def _loop(prompt, config, **kwargs):
            seen.append({"marker": os.environ.get(_executor.CRON_CONTEXT_ENV, "")})
            return "done"

        import shepherd.core.loop as loop_mod

        monkeypatch.setattr(loop_mod, "agent_loop", _loop)
        owner_env = _executor.OwnerEnvironment(owner=HOST, config={"max_turns": 3})
        await _executor.default_agent_runner(_job(), None, env=owner_env)

        assert seen[0]["marker"] == "job-777"
        assert _executor.CRON_CONTEXT_ENV not in os.environ

    async def test_disabled_governance_still_runs_the_scheduled_job(self, env, monkeypatch):
        """开关关 → **定时任务照跑**（只是不产生具现记录）.

        「丢任务」比「超限」更重的病：治理关闭不得让定时执行静默停摆。
        """
        with open(env.home / "shared.yaml", "w") as fh:
            yaml.safe_dump({"flow": {"avatar": {"enabled": False}}}, fh)
        AL.clear_toggle_freeze()

        seen: list[dict] = []
        await self._run(monkeypatch, seen)

        assert seen[0]["kwargs"]["session_id"], "现场 id 仍然必须有"
        assert seen[0]["prompt"]
        assert _rows(env.flow) == [], "关闭 = 不写表 / 不分配号数 / 不占额度"
        assert AQ.list_entries(HOST) == []
