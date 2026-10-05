"""write_signal 共享记忆落表回归 · write_signal → shared_memories.

背景（本卡修的缺陷）
--------------------
``src/shepherd/tools/write_signal.py::_sync_to_shared_memories`` 用了 ``os.path``
却**从未 ``import os``** ⇒ 每次调用抛 ``NameError``，又被 ``except Exception: pass``
静默吞掉。结果：

* 工具返回 ``✅ 信号已写入共享层``（**假成功**）；
* ``shared_memories`` 表**从未新增行** ⇒ 依赖游标的
  ``context/builder.py::_inject_shared_signals`` 永远读不到这条共享记忆。

本文件同时覆盖两族缺陷：

1. **用了未导入的名字**（NameError）——
   ``test_shared_memory_signal_lands_in_table`` / ``test_target_agent_scopes_to_agent``；
2. **静默吞异常 ⇒ 假成功** —— ``test_sync_failure_is_visible_not_swallowed``。

修前两条用例红、修后绿（对照见卡片「复现证据」一节）。
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

from shepherd.memory_backend import ImprintBackend
from shepherd.migration_runner import MigrationRunner
from shepherd.tools.write_signal import _handler as ws_handler
from shepherd.tools.write_signal import set_backend as ws_set_backend

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")


@pytest.fixture
def memory_db(tmp_path, monkeypatch):
    """临时 ``memory.db``（跑全量迁移 ⇒ 同时具备 memories 与 shared_memories 表）。

    路径经 ``SHEPHERD_DB_PATH`` 钉住 —— 被测函数改走
    ``paths.get_memory_db_path()`` 后，这里就是它该落的库；不会碰生产实例。
    """
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    MigrationRunner(db_path=path, migrations_dir=MIGRATIONS_DIR).run_all()
    return path


@pytest.fixture
def backend(memory_db):
    b = ImprintBackend(db_path=memory_db)
    ws_set_backend(b, "agent-a")
    yield b
    ws_set_backend(None, "")


def _rows(db_path: str, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


# ── 族 1：信号真的落到 shared_memories ─────────────────────────────


async def test_shared_memory_signal_lands_in_table(backend, memory_db):
    """``signal_type='shared_memory'`` 且无 target ⇒ 共享表真的出现该行，scope='team'。"""
    out = await ws_handler(signal_type="shared_memory", summary="回归：共享记忆应落表")

    rows = _rows(
        memory_db,
        "SELECT scope, predicate, object, source_agent FROM shared_memories "
        "WHERE predicate = 'shared_memory'",
    )
    assert len(rows) == 1, f"信号未落 shared_memories（假成功）：{out!r}"
    assert rows[0]["scope"] == "team"
    assert rows[0]["object"] == "回归：共享记忆应落表"
    assert rows[0]["source_agent"] == "agent-a"
    assert out.startswith("✅"), out


async def test_target_agent_scopes_to_agent(backend, memory_db):
    """有 ``target_agent`` ⇒ scope='agent:<id>'（DM 作用域，非 team 广播）。"""
    await ws_handler(
        signal_type="shared_memory",
        summary="回归：定向共享记忆",
        target_agent="agent-b",
    )

    rows = _rows(
        memory_db,
        "SELECT scope, object FROM shared_memories WHERE predicate = 'shared_memory'",
    )
    assert len(rows) == 1
    assert rows[0]["scope"] == "agent:agent-b"


async def test_duplicate_rewrite_is_idempotent(backend, memory_db):
    """同 source+predicate+object 重写 ⇒ 幂等（不新增行、不误报失败）。"""
    await ws_handler(signal_type="shared_memory", summary="回归：幂等")
    out = await ws_handler(signal_type="shared_memory", summary="回归：幂等")

    rows = _rows(
        memory_db,
        "SELECT id FROM shared_memories WHERE predicate = 'shared_memory'",
    )
    assert len(rows) == 1, "重复写入不该新增行"
    assert out.startswith("✅"), f"幂等重复不算失败，应仍回成功：{out!r}"


# ── 族 2：异常不再被静默吞掉（假成功收敛）──────────────────────────


async def test_sync_failure_is_visible_not_swallowed(
    backend, memory_db, monkeypatch, caplog
):
    """注入必然失败的 SharedMemoryManager ⇒ 有 WARNING 日志 + 返回值不再是「全成功」。

    修前：``except Exception: pass`` ⇒ 无任何日志、返回 ``✅``（假成功）。
    """

    class _BrokenSharedMemoryManager:
        def __init__(self, *_a, **_k):
            raise RuntimeError("injected: cannot open shared memory db")

    monkeypatch.setattr(
        "shepherd.memory.shared.SharedMemoryManager", _BrokenSharedMemoryManager
    )

    with caplog.at_level(logging.WARNING, logger="shepherd.tools.write_signal"):
        out = await ws_handler(signal_type="shared_memory", summary="回归：同步必失败")

    assert any("同步失败" in rec.getMessage() for rec in caplog.records), (
        f"同步失败必须留下 WARNING 日志（否则又是静默吞）:\n{caplog.text}"
    )
    assert out.startswith("⚠️"), f"同步失败时返回值必须如实告警，不能报全成功：{out!r}"

    # 主流程不被阻塞：信号本体仍写入 memories（layer='shared'）。
    signals = _rows(
        memory_db,
        "SELECT id FROM memories WHERE layer = 'shared' AND signal_type = 'shared_memory'",
    )
    assert len(signals) == 1
