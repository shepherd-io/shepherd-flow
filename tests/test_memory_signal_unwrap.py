"""记忆注入解包 ``write_signal`` 的 ``{"s", "p"}`` 信封（#626）。

钉住五件事：

1. ``unwrap_signal_object``：信封 ⇒ 摘要 ``s``；纯文本 / 非法 JSON / 非 dict /
   只有 ``p`` / ``s`` 非字符串 ⇒ 原样返回（**不丢数据**）；``s=""`` ⇒ 空串不抛；
   非字符串入参 ⇒ ``str(obj)``；幂等。
2. 两条注入路径（builder 的 ``_query_legacy_signals`` 与 injector 的
   ``_format_tier_block``）对同一行 ``write_signal`` 记录输出**同一摘要**，
   不再把 ``p`` 的转义 JSON 塞进提示词。
3. 含 ``p`` 的注入块较旧渲染**至少缩小 30%**（固定样例字符数断言）。
4. 渲染形状保持 ``- **predicate**: ...``。
5. ``write_signal`` 的写入结构不变（库里的 ``object`` 仍是信封）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shepherd.context.injector import MemoryInjector
from shepherd.context.signal_payload import unwrap_signal_object
from shepherd.memory.signal_store import ContextSignal
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")

SUMMARY = "部署完成：v0.6.1 已发布"
PAYLOAD = json.dumps(
    {"release": "v0.6.1", "files": ["a.py", "b.py", "c.py"], "notes": "x" * 120},
    ensure_ascii=False,
)
ENVELOPE = json.dumps({"s": SUMMARY, "p": PAYLOAD}, ensure_ascii=False)


@pytest.fixture
def memory_db(tmp_path, monkeypatch):
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    MigrationRunner(db_path=path, migrations_dir=MIGRATIONS_DIR).run_all()
    return path


@pytest.fixture
def backend(memory_db):
    return ImprintBackend(db_path=memory_db)


class _InjectShim:
    """只提供 ``db_path`` 的最小壳 —— 跑的是**真实的** builder 注入实现。"""

    from shepherd.context.builder import ContextBuilder as _CB

    _query_legacy_signals = _CB._query_legacy_signals
    _inject_shared_signals = _CB._inject_shared_signals

    def __init__(self, db_path: str):
        self.db_path = db_path


# ══════════════════════════════════════════════════════════════════════
# 一、纯函数
# ══════════════════════════════════════════════════════════════════════


class TestUnwrapSignalObject:
    def test_envelope_with_payload_returns_summary(self):
        assert unwrap_signal_object(ENVELOPE) == SUMMARY

    def test_envelope_without_payload_returns_summary(self):
        raw = json.dumps({"s": "只有摘要"}, ensure_ascii=False)
        assert unwrap_signal_object(raw) == "只有摘要"

    def test_plain_text_unchanged(self):
        assert unwrap_signal_object("纯文本摘要") == "纯文本摘要"

    def test_invalid_json_unchanged(self):
        raw = "{not json"
        assert unwrap_signal_object(raw) == raw

    @pytest.mark.parametrize("raw", ['["s"]', '"s"', "42", "null", "true"])
    def test_json_that_is_not_a_dict_unchanged(self, raw):
        assert unwrap_signal_object(raw) == raw

    def test_dict_with_only_p_is_not_dropped(self):
        raw = json.dumps({"p": '{"release": "v0.6.1"}'})
        assert unwrap_signal_object(raw) == raw

    def test_non_string_s_returns_original(self):
        raw = json.dumps({"s": 123, "p": "x"})
        assert unwrap_signal_object(raw) == raw

    def test_empty_s_returns_empty_string(self):
        raw = json.dumps({"s": "", "p": '{"release": "v0.6.1"}'})
        assert unwrap_signal_object(raw) == ""

    @pytest.mark.parametrize(
        ("obj", "expected"),
        [(None, "None"), (42, "42"), ({"s": "x"}, "{'s': 'x'}")],
    )
    def test_non_string_input_is_stringified(self, obj, expected):
        assert unwrap_signal_object(obj) == expected

    def test_idempotent(self):
        once = unwrap_signal_object(ENVELOPE)
        assert unwrap_signal_object(once) == once == SUMMARY
        assert unwrap_signal_object(unwrap_signal_object("纯文本")) == "纯文本"


# ══════════════════════════════════════════════════════════════════════
# 二、两条注入路径
# ══════════════════════════════════════════════════════════════════════


def _record(obj: str, predicate: str = "shared_memory") -> MemoryRecord:
    return MemoryRecord(
        scope="agent",
        user_id=None,
        agent_profile="agent-a",
        category="fact",
        predicate=predicate,
        object=obj,
        confidence=0.9,
        source="observed",
        tier="long_term",
    )


def _raw_object(memory_db: str) -> str:
    con = sqlite3.connect(memory_db)
    try:
        row = con.execute(
            "SELECT object FROM memories WHERE layer = 'shared' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        con.close()
    assert row is not None
    return row[0]


async def test_builder_and_injector_render_the_same_summary(memory_db, backend):
    """同一行 write_signal 记录：builder 与 injector 输出同一摘要，p 不进提示词。"""
    await backend.write_signal(
        ContextSignal(
            type="shared_memory",
            source_profile="agent-a",
            summary=SUMMARY,
            payload=PAYLOAD,
        )
    )
    raw = _raw_object(memory_db)
    assert json.loads(raw)["p"] == PAYLOAD, "write_signal 写入结构不该变（仍是信封）"

    shim = _InjectShim(memory_db)
    builder_block = shim._inject_shared_signals("agent-b")
    tier_block = MemoryInjector._format_tier_block("共享长期记忆", [_record(raw)])

    builder_line = next(
        ln for ln in builder_block.splitlines() if ln.startswith("- [agent-a] ")
    )
    tier_line = next(
        ln for ln in tier_block.splitlines() if ln.startswith("- **shared_memory**: ")
    )

    assert builder_line.endswith(f"**shared_memory**: {SUMMARY}")
    assert tier_line.startswith(f"- **shared_memory**: {SUMMARY} (置信度 0.9)")
    for block in (builder_block, tier_block):
        assert PAYLOAD not in block
        assert '"release"' not in block
        assert '"\\"release\\""' not in block


async def test_injector_line_keeps_shape_for_plain_and_edge_cases(memory_db):
    plain = MemoryInjector._format_tier_block("标题", [_record("纯文本摘要")])
    assert "- **shared_memory**: 纯文本摘要 (置信度 0.9)" in plain

    bad_json = "{not json"
    bad = MemoryInjector._format_tier_block("标题", [_record(bad_json)])
    assert f"- **shared_memory**: {bad_json} (置信度 0.9)" in bad

    only_p = json.dumps({"p": '{"release": "v0.6.1"}'})
    kept = MemoryInjector._format_tier_block("标题", [_record(only_p)])
    assert f"- **shared_memory**: {only_p} (置信度 0.9)" in kept

    empty_s = json.dumps({"s": "", "p": "x"})
    empty = MemoryInjector._format_tier_block("标题", [_record(empty_s)])
    assert "- **shared_memory**:  (置信度 0.9)" in empty


async def test_builder_keeps_only_p_rows(memory_db, backend):
    """只有 p 的旧行在 builder 路径原样注入（不丢数据）。"""
    only_p = json.dumps({"p": '{"release": "v0.6.1"}'})
    await backend.write_signal(
        ContextSignal(type="shared_memory", source_profile="agent-a", summary=only_p)
    )
    block = _InjectShim(memory_db)._inject_shared_signals("agent-b")
    assert only_p in block


def test_injection_block_shrinks_at_least_30_percent():
    """含 p 的固定样例：新渲染字符数 ≤ 旧渲染的 70%。"""
    old_line = f"- **shared_memory**: {ENVELOPE} (置信度 0.9)"
    new_block = MemoryInjector._format_tier_block("共享长期记忆", [_record(ENVELOPE)])
    new_line = next(ln for ln in new_block.splitlines() if ln.startswith("- **"))

    old_len, new_len = len(old_line), len(new_line)
    assert old_len > 0
    assert new_len <= old_len * 0.70, (
        f"缩量不足 30%：old={old_len} new={new_len} ({new_len / old_len:.1%})"
    )
