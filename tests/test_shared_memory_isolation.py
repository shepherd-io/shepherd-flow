"""共享记忆隔离 + 启动绑定回归 · #15 (shared memory isolation & startup binding).

本文件钉死三件事：

1. **启动绑定真的通电了** —— 不手工注入、只走「后端构造 + ``set_backend`` +
   ``require_bound``」这条与网关装配**同形**的路径，``write_signal`` 就能落库，
   并且目标 profile 的上下文注入读得到它；
2. **定向信号不泄漏** —— A 写给 B 的信号，C 的上下文里零出现；
3. **去重键带 scope** —— 同一句话发给两个目标，``shared_memories`` 两行都在。

第 4 条（``set_backend`` 在非法后端 / 空 profile 上抛错）钉的是「fail fast」：
绑定缺失必须是**启动期**错误，而不是等到模型第一次调用工具。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.memory_backend import ImprintBackend
from shepherd.migration_runner import MigrationRunner
from shepherd.tools.registry import ToolRegistry
from shepherd.tools import write_signal as write_signal_tool
from shepherd.tools.write_signal import (
    WriteSignalNotBound,
    _handler as ws_handler,
    require_bound,
    set_backend,
)

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")


# ══════════════════════════════════════════════════════════════════════
# fixtures —— 全新实例（临时库，绝不碰生产 memory.db）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def memory_db(tmp_path, monkeypatch):
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    MigrationRunner(db_path=path, migrations_dir=MIGRATIONS_DIR).run_all()
    return path


@pytest.fixture
def started_gateway(memory_db):
    """模拟网关真实装配段：构造后端 → 绑定 → require_bound（与 run_feishu 同序）。

    这里**不**手工注入任何东西到工具里：被测的就是这条装配路径本身。
    """
    backend = ImprintBackend(db_path=memory_db)
    set_backend(backend, "agent-a")
    require_bound("test/startup")
    yield backend
    set_backend(None, "")


@pytest.fixture
def registry():
    reg = ToolRegistry()
    reg.register(write_signal_tool)
    return reg


def _rows(db_path: str, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


class _InjectShim:
    """只提供 ``db_path`` 的最小壳 —— 跑的是**真实的**注入实现，不是替身逻辑。"""

    from shepherd.context.builder import ContextBuilder as _CB

    _query_legacy_signals = _CB._query_legacy_signals
    _inject_shared_signals = _CB._inject_shared_signals

    def __init__(self, db_path: str):
        self.db_path = db_path


def _inject(db_path: str, agent_profile: str) -> str:
    """跑一次真实的上下文注入（等价于「这个 profile 下一轮看到了什么」）。"""
    return _InjectShim(db_path)._inject_shared_signals(agent_profile)


# ══════════════════════════════════════════════════════════════════════
# 一、启动绑定：write_signal 真的通电
# ══════════════════════════════════════════════════════════════════════


async def test_write_signal_lands_after_real_startup(started_gateway, memory_db, registry):
    """全新实例 + 正常装配 + 不手工注入 ⇒ 工具调用真的落库（且记成成功）。"""
    out = await registry.execute(
        "write_signal",
        {"signal_type": "shared_memory", "summary": "启动绑定回归：真的写进去了"},
    )

    assert out.startswith("✅"), out
    record = registry.get_tool_call_records()[-1]
    assert record.success is True, f"成功调用不应记成失败：{record.error!r}"

    signals = _rows(
        memory_db,
        "SELECT agent_profile, target_agent, layer FROM memories "
        "WHERE signal_type = 'shared_memory'",
    )
    assert len(signals) == 1, "信号本体必须落 memories(layer='shared')"
    assert signals[0]["agent_profile"] == "agent-a", "source_profile 必须来自装配时的绑定"
    assert signals[0]["layer"] == "shared"

    shared = _rows(
        memory_db,
        "SELECT scope, object FROM shared_memories WHERE predicate = 'shared_memory'",
    )
    assert len(shared) == 1, "v1.2 游标表也必须同步落行（否则其他 Agent 感知不到）"
    assert shared[0]["scope"] == "team"


async def test_target_profile_context_reads_the_signal(started_gateway, memory_db, registry):
    """写给 B 的信号，B 的上下文注入读得到（target_agent='agent-b'）。"""
    await registry.execute(
        "write_signal",
        {
            "signal_type": "shared_memory",
            "summary": "定向：给 B 的一条共享记忆",
            "target_agent": "agent-b",
        },
    )

    block = _inject(memory_db, "agent-b")
    assert "共享记忆（新信号）" in block
    assert "定向：给 B 的一条共享记忆" in block


async def test_binding_missing_is_reported_as_failure_not_silent_success(registry):
    """未绑定 ⇒ 工具返回错误串，且调用记录 ``success=False``（不再假成功）。"""
    set_backend(None, "")  # 显式解绑：模拟「装配段忘了接线」的进程
    out = await registry.execute(
        "write_signal", {"signal_type": "knock", "summary": "未绑定探针"}
    )

    assert out.startswith("Error:"), out
    assert "backend not initialized" in out
    record = registry.get_tool_call_records()[-1]
    assert record.success is False
    assert "backend not initialized" in record.error


def test_set_backend_rejects_backend_without_write_signal():
    """fail fast：后端没实现 ``write_signal`` ⇒ 装配期就抛，不留到调用期。"""

    class _NotABackend:
        pass

    with pytest.raises(WriteSignalNotBound):
        set_backend(_NotABackend(), "agent-a")


def test_set_backend_rejects_empty_profile():
    """fail fast：没有 profile 就记不下「谁写的」⇒ 装配期抛。"""

    class _Backend:
        async def write_signal(self, signal):  # pragma: no cover - 只验绑定
            return "1"

    with pytest.raises(WriteSignalNotBound):
        set_backend(_Backend(), "")


def test_require_bound_raises_before_startup():
    """绑定缺失必须是启动期错误（require_bound 是那条启动自检）。"""
    set_backend(None, "")
    with pytest.raises(WriteSignalNotBound):
        require_bound("test/startup")


# ══════════════════════════════════════════════════════════════════════
# 二、定向信号隔离：A → B 的信号不进 C 的上下文
# ══════════════════════════════════════════════════════════════════════


async def test_directed_signal_does_not_leak_to_third_profile(
    started_gateway, memory_db, registry
):
    """A 写给 B 的信号，C 的上下文里零出现（legacy 读路径必须按收件人过滤）。"""
    await registry.execute(
        "write_signal",
        {
            "signal_type": "shared_memory",
            "summary": "只给 B 的机密协作信号",
            "target_agent": "agent-b",
        },
    )

    assert "只给 B 的机密协作信号" in _inject(memory_db, "agent-b")
    leaked = _inject(memory_db, "agent-c")
    assert "只给 B 的机密协作信号" not in leaked, f"C 不该看到定向给 B 的信号：{leaked!r}"
    assert leaked == "", f"C 没有任何未读信号 ⇒ 注入块必须为空：{leaked!r}"


async def test_directed_signal_is_labelled_in_legacy_query(started_gateway, memory_db):
    """写入侧早已落 target_agent —— 读侧漏过滤是唯一的缺口（写侧不变，回归锚点）。"""
    await ws_handler(
        signal_type="shared_memory",
        summary="定向落库探针",
        target_agent="agent-b",
    )
    rows = _rows(
        memory_db,
        "SELECT target_agent FROM memories WHERE signal_type = 'shared_memory'",
    )
    assert [r["target_agent"] for r in rows] == ["agent-b"]


async def test_broadcast_signal_is_visible_to_everyone(started_gateway, memory_db, registry):
    """广播（无 target）不受隔离影响：B 和 C 都看得到 —— 隔离不是「只有自己能看」。"""
    await registry.execute(
        "write_signal",
        {"signal_type": "shared_memory", "summary": "广播：全员可见"},
    )

    assert "广播：全员可见" in _inject(memory_db, "agent-b")
    assert "广播：全员可见" in _inject(memory_db, "agent-c")


# ══════════════════════════════════════════════════════════════════════
# 三、去重键带 scope：同一句话发给两个目标 = 两行
# ══════════════════════════════════════════════════════════════════════


async def test_same_content_two_targets_writes_two_rows(started_gateway, memory_db):
    """同一 source/predicate/content 发给两个 target ⇒ 两条 shared_memories 都在。"""
    for target in ("agent-b", "agent-c"):
        out = await ws_handler(
            signal_type="shared_memory",
            summary="同一句话，两个收件人",
            target_agent=target,
        )
        assert out.startswith("✅"), f"{target} 的写入被误判重复：{out!r}"

    rows = _rows(
        memory_db,
        "SELECT scope FROM shared_memories WHERE predicate = 'shared_memory' "
        "ORDER BY scope",
    )
    assert [r["scope"] for r in rows] == ["agent:agent-b", "agent:agent-c"], (
        "去重判据缺 scope ⇒ 第二个目标的行永远不存在（#15 第 5 条）"
    )


async def test_same_content_same_target_is_still_idempotent(started_gateway, memory_db):
    """补 scope 不等于放弃去重：同目标重写仍是幂等（不新增行、仍报成功）。"""
    for _ in range(2):
        out = await ws_handler(
            signal_type="shared_memory",
            summary="重复写给同一个目标",
            target_agent="agent-b",
        )
        assert out.startswith("✅"), out

    rows = _rows(
        memory_db,
        "SELECT id FROM shared_memories WHERE predicate = 'shared_memory'",
    )
    assert len(rows) == 1
