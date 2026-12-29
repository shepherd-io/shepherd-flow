"""memory_search：调用者绑定、只读、有界输出的记忆检索 · Caller-bound memory search.

设计 · Design: docs/design/memory-retrieval-governance.md §2.2 / §8.1（#534）

本文件钉七类纪律：

① **参数契约** —— query 必填 / 长度 / 词数；scope / tier 枚举；limit 越界**报错不夹取**；
   ``scope=shared`` + 非 any/long_term 的 tier ⇒ 明确报错
② **可见范围** —— ``scope=own`` 只查调用者（``scope='user'`` 与 ``scope='agent'``
   两种行都算）；``scope=shared`` 只查 ``tier='long_term' AND is_shared=1 AND
   status='active'``；两个 scope 都排除 ``category='signal'`` 的信号行
③ **关键词** —— 多词 AND（跨 predicate / object）；ASCII 大小写不敏感；
   ``%`` / ``_`` / ``\\`` 按字面匹配；SQL 文本被闸门拒绝
④ **排序** —— 与注入器 ``retrieve_by_tier`` 同一个 ``MEMORY_ORDER_BY`` 常量
⑤ **裁剪** —— object ≤ 200 字符并标「已截断」；总输出 ≤ 4000 字符；
   命中数 > limit 时「另有 N 条命中未列出」
⑥ **记忆内容只读 + 使用计量写入** —— 命中后**只**把命中行的 ``last_accessed``
   写成当前时间；``predicate`` / ``object`` / ``updated_at`` / ``evidence_count`` /
   ``confidence`` / ``status`` 一个都不变；查询连接仍是 ``mode=ro``，计量走独立写连接；
   计量失败只记 warning，召回结果照常返回
⑦ **失败语义与装配** —— 后端不可用 ≠ 无命中；``sqlite3.Error`` 明确报错不崩；
   schema 无 ``agent_profile``；无归属不装；白名单未点名不装；``disabled_tools`` 可切；
   声明 ``conditional`` / 只读；``tool_policy.validate`` 不报漂移
"""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
from types import SimpleNamespace

import pytest

from shepherd.memory.signal_store import ContextSignal
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.tools import tool_policy as TP
from shepherd.tools.memory_search import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_OUTPUT_CHARS,
    OBJECT_LIMIT,
    QUERY_MAX_CHARS,
    create_memory_search_tool,
)

CALLER = "agent-alpha"
OTHER = "agent-beta"
USER = "ou_msearch_user"


# ── fixtures ────────────────────────────────────────────────────────────


@pytest.fixture
def backend(tmp_path) -> ImprintBackend:
    return ImprintBackend(str(tmp_path / "memory.db"))


def _record(
    predicate: str,
    obj: str,
    *,
    agent: str = CALLER,
    tier: str = "long_term",
    category: str = "fact",
    scope: str = "agent",
    user_id: str | None = None,
    confidence: float = 0.9,
    evidence: int = 1,
    is_shared: bool = False,
) -> MemoryRecord:
    return MemoryRecord(
        scope=scope,
        user_id=user_id,
        agent_profile=agent,
        category=category,
        predicate=predicate,
        object=obj,
        confidence=confidence,
        source="observed",
        evidence_count=evidence,
        tier=tier,
        is_shared=is_shared,
    )


def _tool(backend: ImprintBackend, caller: str = CALLER) -> dict:
    return create_memory_search_tool(lambda: backend, caller)


def _run(tool: dict, **kwargs) -> str:
    return asyncio.run(tool["handler"](**kwargs))


def _ids(output: str) -> list[int]:
    """从输出里按出现顺序抽出命中行的 ``id=`` · Extract hit ids in order."""
    import re

    return [int(m) for m in re.findall(r" id=(\d+)", output)]


# ── ① 参数契约 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_query_is_required_and_bounded(backend):
    tool = _tool(backend)

    assert "query 不能为空" in await tool["handler"]()
    assert "query 不能为空" in await tool["handler"](query="   ")
    too_long = await tool["handler"](query="x" * (QUERY_MAX_CHARS + 1))
    assert "过长" in too_long and str(QUERY_MAX_CHARS + 1) in too_long
    too_many = await tool["handler"](query=" ".join(f"w{i}" for i in range(9)))
    assert "上限 8" in too_many


@pytest.mark.asyncio
async def test_scope_tier_and_limit_are_rejected_not_clamped(backend):
    tool = _tool(backend)

    bad_scope = await tool["handler"](query="x", scope="global")
    assert "非法 scope" in bad_scope and "own/shared" in bad_scope
    bad_tier = await tool["handler"](query="x", tier="forever")
    assert "非法 tier" in bad_tier and "long_term" in bad_tier

    for bad_limit in (0, -1, MAX_LIMIT + 1):
        out = await tool["handler"](query="x", limit=bad_limit)
        assert "越界" in out and f"1..{MAX_LIMIT}" in out, (bad_limit, out)
    for bad_limit in (1.5, "abc", True, None):
        out = await tool["handler"](query="x", limit=bad_limit)
        assert "必须是整数" in out, (bad_limit, out)

    shared_short = await tool["handler"](query="x", scope="shared", tier="short_term")
    assert "scope=shared" in shared_short and "long_term" in shared_short


@pytest.mark.asyncio
async def test_default_limit_is_five_and_reports_exact_remainder(backend):
    for i in range(7):
        await backend.store(_record(f"deploy_p{i}", f"deploy value {i}", confidence=0.9 - i * 0.01))

    out = await _tool(backend)["handler"](query="deploy")

    assert DEFAULT_LIMIT == 5
    assert len(_ids(out)) == 5
    assert "另有 2 条命中未列出" in out


# ── ② 可见范围 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_own_scope_sees_only_the_caller(backend):
    await backend.store(_record("deploy_target", "alpha 生产走蓝绿", agent=CALLER))
    await backend.store(_record("deploy_target", "beta 的私有部署口令", agent=OTHER))
    await backend.store(_record(
        "release_checklist", "alpha 的短期偏好：先看预发", agent=CALLER,
        tier="short_term", scope="user", user_id=USER,
    ))

    tool = _tool(backend)
    out = await tool["handler"](query="deploy")
    assert "alpha 生产走蓝绿" in out
    assert "beta 的私有部署口令" not in out  # 阴性对照：别人的行查不到

    out_user_scope = await tool["handler"](query="预发")
    assert "先看预发" in out_user_scope      # scope='user' 行也算自有
    assert f"profile={CALLER}" in out_user_scope


@pytest.mark.asyncio
async def test_own_scope_excludes_signal_rows(backend):
    await backend.store(_record("deploy_target", "真实经验：生产走蓝绿", agent=CALLER))
    sig_id = await backend.write_signal(ContextSignal(
        type="deploy_ctx", source_profile=CALLER, summary="signal 信封 deploy 不该被召回",
    ))
    assert sig_id

    out = await _tool(backend)["handler"](query="deploy")

    assert "真实经验：生产走蓝绿" in out
    assert "signal 信封" not in out


@pytest.mark.asyncio
async def test_shared_scope_requires_long_term_shared_active_and_no_signal(backend):
    await backend.store(_record(
        "deploy_shared", "共享长期：生产走蓝绿", agent=OTHER,
        tier="long_term", is_shared=True,
    ))
    await backend.store(_record(
        "deploy_short", "beta 的短期共享（不该出现）", agent=OTHER,
        tier="short_term", is_shared=True,
    ))
    archived_id = await backend.store(_record(
        "deploy_archived", "已归档的共享长期（不该出现）", agent=OTHER,
        tier="long_term", is_shared=True,
    ))
    await backend.archive(archived_id)
    await backend.store(_record(
        "deploy_private", "别人的私有长期（不该出现）", agent=OTHER, tier="long_term",
    ))
    # 信号行即使 tier=long_term + is_shared=1 也绝不进 shared 结果
    sig_id = await backend.write_signal(ContextSignal(
        type="deploy_sig", source_profile=OTHER, summary="signal 信封 deploy",
    ))
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute(
            "UPDATE memories SET tier = 'long_term', is_shared = 1 WHERE id = ?",
            (int(sig_id),),
        )
        conn.commit()

    out = await _tool(backend)["handler"](query="deploy", scope="shared")

    assert "共享长期：生产走蓝绿" in out
    assert f"profile={OTHER}" in out          # 回答「谁写的」
    assert "beta 的短期共享" not in out
    assert "已归档的共享长期" not in out
    assert "别人的私有长期" not in out
    assert "signal 信封" not in out


# ── ③ 关键词语义 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_multiword_is_and_across_predicate_and_object(backend):
    await backend.store(_record("deploy_target", "生产发布走蓝绿", agent=CALLER))
    await backend.store(_record("deploy_target", "staging 走 k8s", agent=CALLER))

    tool = _tool(backend)
    hit = await tool["handler"](query="deploy 蓝绿")
    assert "生产发布走蓝绿" in hit
    assert "staging 走 k8s" not in hit

    miss = await tool["handler"](query="deploy 蓝绿 nothere")
    assert "无命中" in miss
    assert "换关键词" in miss and "scope=shared" in miss


@pytest.mark.asyncio
async def test_ascii_case_insensitive_and_like_wildcards_are_literal(backend):
    await backend.store(_record("deploytarget", "Blue-Green Release", agent=CALLER))
    await backend.store(_record("pctmetric", "进度 100% 完成", agent=CALLER))
    await backend.store(_record("underthing", "字面下划线 a_b", agent=CALLER))
    await backend.store(_record("plainthing", "no symbols here", agent=CALLER))

    tool = _tool(backend)
    assert "Blue-Green Release" in await tool["handler"](query="deploy")
    assert "Blue-Green Release" in await tool["handler"](query="BLUE")

    percent = await tool["handler"](query="%")
    assert "进度 100% 完成" in percent
    assert "Blue-Green Release" not in percent   # % 不是通配符
    assert "no symbols here" not in percent

    underscore = await tool["handler"](query="_")
    assert "字面下划线 a_b" in underscore
    assert "Blue-Green Release" not in underscore  # _ 不是单字符通配符
    assert "no symbols here" not in underscore


@pytest.mark.asyncio
async def test_sql_text_is_refused(backend):
    await backend.store(_record("keep_me", "表还在", agent=CALLER))

    out = await _tool(backend)["handler"](query="'; DROP TABLE memories; --")

    assert "不接受" in out
    rows = await backend.retrieve_by_tier(None, "long_term", agent_profile=CALLER, limit=5)
    assert [r.predicate for r in rows] == ["keep_me"]


# ── ④ 排序与注入器同源 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_order_matches_injector_retrieve_by_tier(backend):
    # 同 confidence / evidence / updated_at（同一秒写入）⇒ 由 id DESC 兜底
    for name in ("rank_a", "rank_b", "rank_c"):
        await backend.store(_record(name, f"{name} body", confidence=0.8))
    await backend.store(_record("rank_top", "confidence 更高", confidence=0.95))
    await backend.store(_record("rank_ev", "evidence 更高", confidence=0.8, evidence=4))

    injector_rows = await backend.retrieve_by_tier(
        None, "long_term", agent_profile=CALLER, limit=10,
    )
    expected = [r.id for r in injector_rows]

    out = await _tool(backend)["handler"](query="rank", limit=20)

    assert _ids(out) == expected
    assert expected.index(next(r.id for r in injector_rows if r.predicate == "rank_top")) == 0


@pytest.mark.asyncio
async def test_tie_break_uses_last_accessed_then_updated_at_then_id(backend):
    """同 confidence/evidence ⇒ ``COALESCE(last_accessed, updated_at) DESC`` 再 ``id DESC``.

    #535：``last_accessed`` 只做回退键 —— confidence / evidence 优先级不变；
    ``last_accessed`` 为 NULL 时回退到 ``updated_at``；两者都相同 ⇒ ``id`` 兜底。
    """
    # 构造四条同 confidence / 同 evidence 的行，再用 SQL 摆好时间戳（store 只能给 now）
    old_seen = await backend.store(_record("tie_old_seen", "被用过但更旧", confidence=0.8))
    mid_seen = await backend.store(_record("tie_mid_seen", "被用过", confidence=0.8))
    never_seen = await backend.store(_record("tie_never", "从未被用过但 updated_at 新", confidence=0.8))
    same_seen = await backend.store(_record("tie_same", "同一 last_accessed", confidence=0.8))
    with sqlite3.connect(backend.db_path) as conn:
        # last_accessed 旧于 updated_at ⇒ COALESCE 取 last_accessed（不看 updated_at）
        conn.execute(
            "UPDATE memories SET last_accessed = ?, updated_at = ? WHERE id = ?",
            ("2026-12-01 10:00:00", "2026-12-28 10:00:00", old_seen),
        )
        conn.execute(
            "UPDATE memories SET last_accessed = ?, updated_at = ? WHERE id = ?",
            ("2026-12-10 10:00:00", "2026-12-02 10:00:00", mid_seen),
        )
        # last_accessed 为 NULL ⇒ 回退 updated_at（12-25 最新 ⇒ 排第一）
        conn.execute(
            "UPDATE memories SET last_accessed = NULL, updated_at = ? WHERE id = ?",
            ("2026-12-25 10:00:00", never_seen),
        )
        conn.execute(
            "UPDATE memories SET last_accessed = ?, updated_at = ? WHERE id = ?",
            ("2026-12-10 10:00:00", "2026-12-02 10:00:00", same_seen),
        )
        conn.commit()

    expected = [never_seen, same_seen, mid_seen, old_seen]   # 同值时 id 大的在前

    tier_rows = await backend.retrieve_by_tier(None, "long_term", agent_profile=CALLER, limit=10)
    assert [r.id for r in tier_rows] == expected

    out = await _tool(backend)["handler"](query="tie_", limit=20)
    assert _ids(out) == expected


# ── ⑤ 输出裁剪 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_object_clipped_at_200_and_output_capped_at_4000(backend):
    await backend.store(_record("clip_target", "x" * 500, agent=CALLER))
    out = await _tool(backend)["handler"](query="clip")
    assert "（已截断）" in out
    assert "x" * (OBJECT_LIMIT + 1) not in out

    for i in range(20):
        await backend.store(_record(f"bulk_{i}", "y" * 500, agent=CALLER, confidence=0.5))
    capped = await _tool(backend)["handler"](query="bulk", limit=MAX_LIMIT)
    assert len(capped) <= MAX_OUTPUT_CHARS
    assert "output truncated" in capped

    # 无命中的文案明确（不是空串）
    empty = await _tool(backend)["handler"](query="绝对不存在的关键词zzz")
    assert "无命中" in empty and "❌" not in empty


# ── ⑥ 记忆内容只读 + 使用计量写入（#535）────────────────────────────────


@pytest.mark.asyncio
async def test_search_touches_only_last_accessed_on_hits(backend):
    """命中只写 ``last_accessed``；内容 / 证据 / 状态 / updated_at 一律不变."""
    hit_id = await backend.store(_record("ro_target", "只读验证", agent=CALLER, tier="short_term"))
    miss_id = await backend.store(_record("other_target", "别处的行", agent=CALLER, tier="short_term"))
    columns = (
        "predicate, object, tier, category, status, confidence, source,"
        " evidence_count, updated_at, last_accessed"
    )
    with sqlite3.connect(backend.db_path) as conn:
        conn.row_factory = sqlite3.Row
        before = {
            rid: dict(conn.execute(
                f"SELECT {columns} FROM memories WHERE id = ?", (rid,)).fetchone())
            for rid in (hit_id, miss_id)
        }
    assert before[hit_id]["last_accessed"] is None

    out = await _tool(backend)["handler"](query="只读验证")
    assert "只读验证" in out

    with sqlite3.connect(backend.db_path) as conn:
        conn.row_factory = sqlite3.Row
        after = {
            rid: dict(conn.execute(
                f"SELECT {columns} FROM memories WHERE id = ?", (rid,)).fetchone())
            for rid in (hit_id, miss_id)
        }

    # 命中行：只有 last_accessed 变（NULL → 时间戳），其余列逐字相等
    assert after[hit_id]["last_accessed"]
    for col in columns.split(", "):
        if col == "last_accessed":
            continue
        assert after[hit_id][col] == before[hit_id][col], col
    # 未命中行：一列都没动（连 last_accessed 仍是 NULL）
    assert after[miss_id] == before[miss_id]
    assert after[miss_id]["last_accessed"] is None


@pytest.mark.asyncio
async def test_query_connection_is_read_only_and_metering_opens_its_own(backend, monkeypatch):
    """查询连接仍是 ``mode=ro``；使用计量另开独立写连接（不写只读连接）."""
    await backend.store(_record("conn_target", "连接验证", agent=CALLER))

    real_connect = sqlite3.connect
    seen: list[tuple] = []

    def _recording_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        seen.append((args, kwargs))
        return conn

    monkeypatch.setattr("shepherd.tools.memory_search.sqlite3.connect", _recording_connect)
    out = await _tool(backend)["handler"](query="连接验证")
    assert "连接验证" in out

    def _is_ro(args, kwargs) -> bool:
        return bool(kwargs.get("uri")) and "mode=ro" in str(args[0] if args else kwargs.get("database"))

    ro = [c for c in seen if _is_ro(*c)]
    rw = [c for c in seen if not _is_ro(*c)]
    assert len(ro) == 1, ro            # 查询连接：一条，且是只读 URI
    assert rw, "使用计量必须另开写连接（不碰 mode=ro 查询连接）"


@pytest.mark.asyncio
async def test_touch_failure_keeps_hits_and_logs_warning(backend, capsys):
    """计量写入失败只记 warning —— 召回结果照常返回（best-effort）."""
    await backend.store(_record("soft_fail", "计量挂了也要有结果", agent=CALLER))

    class _TouchBoom:
        def __init__(self, inner):
            self._inner = inner
            self.db_path = inner.db_path

        async def touch_accessed(self, ids):
            raise sqlite3.OperationalError("database is locked")

    tool = create_memory_search_tool(lambda: _TouchBoom(backend), CALLER)  # type: ignore[arg-type]
    out = await tool["handler"](query="计量挂了")

    assert "计量挂了也要有结果" in out
    assert "命中 1 条" in out
    assert "使用计量写入失败" in capsys.readouterr().err


# ── ⑦ 失败语义与装配 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_backend_is_an_error_not_no_match():
    out = await create_memory_search_tool(lambda: None, CALLER)["handler"](query="x")

    assert "后端不可用" in out and "backend not initialized" in out
    assert "无命中" not in out


@pytest.mark.asyncio
async def test_sqlite_error_is_reported_and_stderr_logs(backend, tmp_path, capsys):
    empty_db = str(tmp_path / "empty.db")
    sqlite3.connect(empty_db).close()
    tool = create_memory_search_tool(lambda: SimpleNamespace(db_path=empty_db), CALLER)

    out = await tool["handler"](query="x")

    assert "记忆库不可用或结构不匹配" in out
    assert "memory-search" in capsys.readouterr().err


def _registry(config: dict, profile: str | None = CALLER):
    loop = importlib.import_module("shepherd.core.loop")
    return loop._apply_allowed_tools(loop.build_registry(), config, profile=profile)


def _names(registry) -> set[str]:
    return {str(t["name"]) for t in registry.tool_defs()}


def test_assembly_binds_caller_outside_schema(capsys):
    reg = _registry({})
    assert "memory_search" in _names(reg)

    schema = next(
        t for t in reg.tool_defs() if t["name"] == "memory_search"
    )["input_schema"]
    assert "agent_profile" not in schema["properties"]
    assert schema["required"] == ["query"]
    assert "memory_search" in {
        str(s["name"]) for s in reg.get_schemas()
    }

    # 没有归属 ⇒ 不装 + 吭声
    assert "memory_search" not in _names(_registry({}, profile=None))
    assert "memory_search" not in _names(_registry({}, profile="   "))
    assert "[memory-search]" in capsys.readouterr().err


def test_allowlist_and_blacklist_control_visibility():
    assert "memory_search" not in _names(
        _registry({"capabilities": {"allowed_tools": ["read_file"]}})
    )
    assert "memory_search" in _names(
        _registry({"capabilities": {"allowed_tools": ["read_file", "memory_search"]}})
    )
    assert "memory_search" not in _names(
        _registry({"capabilities": {"disabled_tools": ["memory_search"]}})
    )


def test_declaration_is_conditional_read_only_and_clean():
    decl = TP.declaration("memory_search")
    assert decl is not None
    assert decl.get("conditional") is True
    assert decl["actions"]["*"]["risk"] == "read_only"
    assert decl["actions"]["*"]["summary_turn"] is True

    reg = _registry({})
    base = importlib.import_module("shepherd.core.loop").build_registry()
    assert TP.validate(list(base.tool_defs()) + list(reg.tool_defs())) == []
