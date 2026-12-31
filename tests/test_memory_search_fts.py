"""memory_search · 0.9.0 M3：FTS5 主索引 + 归档检索入口 + trust/keywords/entities 输出。

设计 · Design: docs/design/memory-retrieval-governance.md §7.8（0.9.0 M3）/ §2.5.1

本文件钉六类纪律：

① **FTS 主索引** —— active 走 ``memories_fts MATCH``：多词 AND、词项引号转义 + 前缀通配、
   列过滤 ``{predicate object keywords}``（不命中 category / agent_profile 列）；
   已确认 keywords 可被召回（LIKE 找不到的命中面）。
② **FTS 与 LIKE 语义一致** —— 同一条 SQL 并上原 LIKE 保底：中文子串、词元中段子串、
   ASCII 大小写、``%`` / ``_`` / ``"`` 字面；对同一语料两种路径命中集合逐条相同。
③ **FTS 回退** —— FTS 表缺失 / MATCH 表达式解析失败 ⇒ 整段回退纯 LIKE（stderr 留痕），
   结果照常返回、不崩（archive 的 ``memory_archive_fts`` 同理）。
④ **归档检索入口** —— ``source=archive`` 走 ``memory_archive_fts``、只允许 own profile
   （``scope=shared`` 明确拒绝）；返回 ``original_id`` / ``archived_reason`` /
   ``archived_at``；不重新激活归档行（不改 ``memories`` / ``memory_archive`` 任何列）。
⑤ **使用计量只属于 active** —— ``source=archive`` 命中绝不调用 ``touch_accessed``，
   ``memories.last_accessed`` 一列不动；active 命中照旧（best-effort）。
⑥ **输出新字段** —— ``trust_score`` / ``keywords``（已确认）/ ``entities``（关联实体名）
   渲染；空列表显式写 ``-``；实体表缺失只 warning；limit / 4000 字符预算 / 截断标记不变。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3

import pytest

from shepherd.memory.signal_store import ContextSignal
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.tools import memory_search as MS
from shepherd.tools.memory_search import (
    MAX_LIMIT,
    MAX_OUTPUT_CHARS,
    build_fts_match_expression,
    build_search_sql,
    create_memory_search_tool,
)

CALLER = "agent-alpha"
OTHER = "agent-beta"


# ── fixtures / helpers ─────────────────────────────────────────────────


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
    confidence: float = 0.9,
    evidence: int = 1,
    is_shared: bool = False,
) -> MemoryRecord:
    return MemoryRecord(
        scope=scope,
        user_id=None,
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


def _tool(backend, caller: str = CALLER) -> dict:
    return create_memory_search_tool(lambda: backend, caller)


def _run(tool: dict, **kwargs) -> str:
    return asyncio.run(tool["handler"](**kwargs))


def _ids(output: str) -> list[int]:
    return [int(m) for m in re.findall(r" id=(\d+)", output)]


def _exec(backend: ImprintBackend, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute(sql, params)
        conn.commit()


def _set_keywords(backend: ImprintBackend, memory_id: int, keywords: str) -> None:
    _exec(backend, "UPDATE memories SET keywords = ? WHERE id = ?", (keywords, memory_id))


def _link_entity(backend: ImprintBackend, memory_id: int, name: str, *,
                 agent: str = CALLER) -> int:
    norm = name.strip().lower()
    with sqlite3.connect(backend.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO memory_entities (agent_profile, canonical_name, norm_name)"
            " VALUES (?, ?, ?)",
            (agent, name, norm),
        )
        entity_id = int(cur.lastrowid or 0)
        conn.execute(
            "INSERT INTO memory_entity_links (memory_id, entity_id) VALUES (?, ?)",
            (memory_id, entity_id),
        )
        conn.commit()
    return entity_id


def _like_only_ids(backend: ImprintBackend, query: str, **kwargs) -> list[int]:
    """基线：同一实现、强制 ``use_fts=False``（纯 LIKE = 0.8.x 语义）的命中 id."""
    terms = query.split()
    _, count_sql, rows_sql, params = build_search_sql(
        CALLER, scope=kwargs.get("scope", "own"), tier=kwargs.get("tier", "any"),
        terms=terms, limit=MAX_LIMIT, source=kwargs.get("source", "active"),
        use_fts=False,
    )
    _, rows = MS._fetch_sync(
        backend.db_path, count_sql, rows_sql, params, MAX_LIMIT,
        source=kwargs.get("source", "active"),
    )
    return [int(r["id"]) for r in rows]


# ── ① FTS 表达式：引号转义 / 列过滤 / 多词 AND ────────────────────────


def test_fts_match_expression_quotes_terms_and_restricts_columns():
    expr = build_fts_match_expression(["deploy", "蓝绿"])

    assert expr == '{predicate object keywords} : ("deploy"* AND "蓝绿"*)'
    assert "category" not in expr and "agent_profile" not in expr


def test_fts_match_expression_escapes_embedded_quotes():
    expr = build_fts_match_expression(['a"b'])

    # FTS5 字符串里 `"` 双写；转义后仍是合法表达式（解析不炸）
    assert expr == '{predicate object keywords} : ("a""b"*)'


def test_fts_match_expression_archive_columns_have_no_keywords():
    expr = build_fts_match_expression(["deploy"], MS.ARCHIVE_FTS_COLUMNS)

    assert expr == '{predicate object} : ("deploy"*)'


def test_fts_match_expression_rejects_empty_columns():
    with pytest.raises(ValueError):
        build_fts_match_expression(["x"], ())


# ── ② FTS 主索引：keywords 可召回 + 不改 LIKE 语义 ─────────────────────


@pytest.mark.asyncio
async def test_confirmed_keywords_are_searchable_only_via_fts(backend):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    _set_keywords(backend, rid, "kwalpha 回滚")

    out = await _tool(backend)["handler"](query="kwalpha")

    assert _ids(out) == [rid]
    assert "keywords: kwalpha、回滚" in out


@pytest.mark.asyncio
async def test_multiword_and_spans_predicate_and_keywords(backend):
    hit = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    _set_keywords(backend, hit, "发布")
    await backend.store(_record("deploy_target", "staging 走 k8s"))

    out = await _tool(backend)["handler"](query="deploy 发布")

    assert _ids(out) == [hit]


@pytest.mark.asyncio
async def test_fts_column_filter_never_matches_profile_or_category(backend):
    await backend.store(_record("plain_thing", "无关内容"))
    await backend.store(_record("plain_two", "另一个内容"))

    tool = _tool(backend)
    # 查 profile 名 / category 名：FTS 列过滤排除了这两列，LIKE 也只看 predicate/object
    assert "无命中" in await tool["handler"](query=CALLER)
    assert "无命中" in await tool["handler"](query="signal")


@pytest.mark.asyncio
async def test_fts_path_matches_like_path_on_the_same_corpus(backend):
    """同一语料，FTS 路径与纯 LIKE 基线命中集合逐条相同（子串 / 大小写 / 特殊字符）."""
    await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    await backend.store(_record("ops_notes", "mydeployment notes"))
    await backend.store(_record("ro_target", "只读验证 100% 完成"))
    await backend.store(_record("underthing", "字面下划线 a_b"))
    await backend.store(_record("cjk_phrase", "alpha 的短期偏好：先看预发"))
    await backend.store(_record("release_check", "Blue-Green Release"))
    await backend.store(_record("quote_row", 'say "hello" world'))

    tool = _tool(backend)
    queries = [
        "deploy",            # 前缀/子串（deploy_target 词元 + mydeployment 中段）
        "BLUE",              # ASCII 大小写
        "蓝绿",              # 中文词元中段子串
        "预发",              # 中文词元中段子串
        "只读验证",          # 中文整词元
        "100%",              # % 字面
        "%",                 # 只有通配符字符
        "_",                 # 只有通配符字符
        "a_b",               # 混合词元
        '"hello"',           # 引号字面
        "deploy 蓝绿",        # 多词 AND（跨 predicate / object）
        "deploy nothere",    # 多词 AND 未命中
    ]
    for query in queries:
        out = await tool["handler"](query=query, limit=MAX_LIMIT)
        assert _ids(out) == _like_only_ids(backend, query), query


@pytest.mark.asyncio
async def test_special_characters_stay_literal(backend):
    await backend.store(_record("pctmetric", "进度 100% 完成"))
    await backend.store(_record("underthing", "字面下划线 x_y"))
    await backend.store(_record("quote_row", 'say "hello" world'))
    await backend.store(_record("plainthing", "no symbols here"))

    tool = _tool(backend)
    assert "进度 100% 完成" in await tool["handler"](query="%")
    assert "字面下划线 x_y" in await tool["handler"](query="_")
    quoted = await tool["handler"](query='"hello"')
    assert "say" in quoted and "hello" in quoted
    assert "no symbols here" not in quoted


@pytest.mark.asyncio
async def test_fts_filters_by_profile_scope_status_before_match(backend):
    """FTS 分支先按 profile / scope / status / category≠signal 收窄，不跨 profile."""
    mine = await backend.store(_record("deploy_target", "我的生产发布"))
    await backend.store(_record("deploy_target", "别人的私有发布", agent=OTHER))
    await backend.store(_record("deploy_keywords", "别人的关键词", agent=OTHER))
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute(
            "UPDATE memories SET keywords = 'rollback'"
            " WHERE predicate = 'deploy_keywords' AND agent_profile = ?", (OTHER,))
        conn.execute(
            "UPDATE memories SET status = 'archived' WHERE agent_profile = ?", (CALLER,))
        conn.commit()

    out = await _tool(backend)["handler"](query="deploy")

    # own 的唯一那条已 archived ⇒ 不该出现；别人的行永不出现
    assert mine not in _ids(out)
    assert "别人" not in out
    assert "无命中" in out

    sig_id = await backend.write_signal(ContextSignal(
        type="deploy_sig", source_profile=CALLER, summary="signal deploy 信封",
    ))
    assert int(sig_id)
    out2 = await _tool(backend)["handler"](query="signal")
    assert "信封" not in out2


# ── ③ FTS 回退：无 FTS 表 / 解析失败 → 纯 LIKE + stderr 留痕 ───────────


@pytest.mark.asyncio
async def test_missing_fts_table_falls_back_to_like_and_logs(backend, capsys):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    _exec(backend, "DROP TABLE memories_fts")

    out = await _tool(backend)["handler"](query="蓝绿")

    assert _ids(out) == [rid]
    err = capsys.readouterr().err
    assert "FTS 查询失败" in err and "回退现有 LIKE" in err


@pytest.mark.asyncio
async def test_malformed_match_expression_falls_back_to_like(backend, capsys, monkeypatch):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    monkeypatch.setattr(MS, "build_fts_match_expression", lambda *a, **kw: '{"oops"')

    out = await _tool(backend)["handler"](query="deploy")

    assert _ids(out) == [rid]
    assert "回退现有 LIKE" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_schema_mismatch_still_reports_error(backend, tmp_path, capsys):
    """FTS 回退不能把真正的库结构错误吞成「无命中」."""
    empty_db = str(tmp_path / "empty.db")
    sqlite3.connect(empty_db).close()
    from types import SimpleNamespace

    tool = create_memory_search_tool(lambda: SimpleNamespace(db_path=empty_db), CALLER)  # type: ignore[arg-type]
    out = await tool["handler"](query="x")

    assert "记忆库不可用或结构不匹配" in out
    err = capsys.readouterr().err
    assert "memory-search" in err


# ── ④ 归档检索入口 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_archive_source_returns_archived_copy_with_provenance(backend):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    await backend.archive_to_external(rid, "capacity_overflow")

    tool = _tool(backend)
    assert "无命中" in await tool["handler"](query="deploy")   # active 里已经没有了
    out = await tool["handler"](query="deploy", source="archive")

    assert "source=archive" in out
    assert "original_id=" + str(rid) in out
    assert "archived_reason" not in out or "reason=capacity_overflow" in out
    assert "reason=capacity_overflow" in out
    assert re.search(r"archived \d{4}-\d{2}-\d{2}", out)


@pytest.mark.asyncio
async def test_archive_search_is_own_profile_only_and_shared_is_rejected(backend):
    rid = await backend.store(_record("deploy_target", "别人的归档发布", agent=OTHER))
    await backend.archive_to_external(rid, "manual")

    out = await _tool(backend)["handler"](query="deploy", source="archive")
    assert "无命中" in out and "别人的归档发布" not in out

    refused = await _tool(backend)["handler"](query="deploy", scope="shared", source="archive")
    assert "只允许 own profile" in refused and "source=archive" in refused


@pytest.mark.asyncio
async def test_archive_search_filters_tier_and_signal(backend):
    keep = await backend.store(_record("deploy_target", "长期归档命中"))
    await backend.archive_to_external(keep, "manual")
    short = await backend.store(_record("deploy_short", "短期归档不该出现", tier="short_term"))
    await backend.archive_to_external(short, "manual")
    sig = await backend.store(_record("deploy_sig", "signal 归档信封", category="signal"))
    await backend.archive_to_external(sig, "manual")

    tool = _tool(backend)
    all_archive = await tool["handler"](query="deploy", source="archive", limit=MAX_LIMIT)
    assert "长期归档命中" in all_archive
    assert "短期归档不该出现" in all_archive
    assert "signal 归档信封" not in all_archive

    long_only = await tool["handler"](
        query="deploy", source="archive", tier="long_term", limit=MAX_LIMIT,
    )
    assert "长期归档命中" in long_only
    assert "短期归档不该出现" not in long_only


@pytest.mark.asyncio
async def test_archive_search_uses_fts_for_token_and_like_for_substring(backend):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    await backend.archive_to_external(rid, "manual")

    tool = _tool(backend)
    token_hit = await tool["handler"](query="deploy", source="archive")
    assert "生产发布走蓝绿" in token_hit
    sub_hit = await tool["handler"](query="蓝绿", source="archive")
    assert "生产发布走蓝绿" in sub_hit


@pytest.mark.asyncio
async def test_archive_missing_fts_falls_back_to_like(backend, capsys):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    await backend.archive_to_external(rid, "manual")
    _exec(backend, "DROP TABLE memory_archive_fts")

    out = await _tool(backend)["handler"](query="deploy", source="archive")

    assert "生产发布走蓝绿" in out
    assert "回退现有 LIKE" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_archive_never_writes_metering_and_never_reactivates(backend):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    await backend.archive_to_external(rid, "manual")
    with sqlite3.connect(backend.db_path) as conn:
        conn.row_factory = sqlite3.Row
        before = [dict(r) for r in conn.execute("SELECT * FROM memory_archive")]
        mem_before = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]

    touched: list[list[int]] = []

    class _Spy:
        def __init__(self, inner):
            self._inner = inner
            self.db_path = inner.db_path

        async def touch_accessed(self, ids):
            touched.append(list(ids))
            return await self._inner.touch_accessed(ids)

    tool = create_memory_search_tool(lambda: _Spy(backend), CALLER)  # type: ignore[arg-type]
    out = await tool["handler"](query="deploy", source="archive")

    assert "生产发布走蓝绿" in out
    assert touched == []
    with sqlite3.connect(backend.db_path) as conn:
        conn.row_factory = sqlite3.Row
        after = [dict(r) for r in conn.execute("SELECT * FROM memory_archive")]
        mem_after = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    assert after == before
    assert mem_after == mem_before


@pytest.mark.asyncio
async def test_archive_output_budget_and_limit_are_enforced(backend):
    for i in range(20):
        rid = await backend.store(_record(f"deploy_{i}", "z" * 500, confidence=0.5))
        await backend.archive_to_external(rid, "capacity_overflow")

    tool = _tool(backend)
    capped = await tool["handler"](query="deploy", source="archive", limit=MAX_LIMIT)
    assert len(capped) <= MAX_OUTPUT_CHARS
    assert "output truncated" in capped

    limited = await tool["handler"](query="deploy", source="archive", limit=3)
    assert len(_ids(limited)) == 3
    assert "另有 17 条命中未列出" in limited

    assert "越界" in await tool["handler"](query="deploy", source="archive", limit=0)


@pytest.mark.asyncio
async def test_invalid_source_is_rejected(backend):
    out = await _tool(backend)["handler"](query="x", source="trash")

    assert "非法 source" in out and "active/archive" in out


# ── ⑤ 输出新字段：trust_score / keywords / entities ─────────────────────


@pytest.mark.asyncio
async def test_hit_renders_trust_keywords_and_entities(backend):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    _set_keywords(backend, rid, "rollback 回滚")
    _exec(backend, "UPDATE memories SET trust_score = 0.8 WHERE id = ?", (rid,))
    _link_entity(backend, rid, "k8s-prod")
    _link_entity(backend, rid, "蓝绿发布")

    out = await _tool(backend)["handler"](query="deploy")

    assert "trust 0.80" in out
    assert "keywords: rollback、回滚" in out
    assert "entities: k8s-prod、蓝绿发布" in out


@pytest.mark.asyncio
async def test_empty_keywords_and_entities_render_as_dash(backend):
    await backend.store(_record("plain_row", "没有关键词也没有实体"))

    out = await _tool(backend)["handler"](query="plain_row")

    assert "keywords: - · entities: -" in out


@pytest.mark.asyncio
async def test_missing_entity_tables_only_warn_and_keep_hits(backend, capsys):
    rid = await backend.store(_record("deploy_target", "生产发布走蓝绿"))
    _exec(backend, "DROP TABLE memory_entity_links")

    out = await _tool(backend)["handler"](query="deploy")

    assert _ids(out) == [rid]
    assert "关联实体读取失败" in capsys.readouterr().err


# ── ⑥ 工具定义 / schema 同步 ───────────────────────────────────────────


def test_schema_exposes_source_but_not_agent_profile():
    schema = MS.MEMORY_SEARCH_TOOL_DEF_TEMPLATE["input_schema"]

    assert schema["required"] == ["query"]
    assert schema["properties"]["source"]["enum"] == ["active", "archive"]
    assert schema["properties"]["source"]["default"] == "active"
    assert "agent_profile" not in schema["properties"]
    assert "source=archive" in MS.MEMORY_SEARCH_TOOL_DEF_TEMPLATE["description"]
    assert "trust_score" in MS.MEMORY_SEARCH_TOOL_DEF_TEMPLATE["description"]
    assert "original_id" in MS.MEMORY_SEARCH_TOOL_DEF_TEMPLATE["description"]
