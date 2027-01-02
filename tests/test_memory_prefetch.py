"""逐轮事实预取（0.9.0 M5 · #534 P4）—— prefetch 模块 + Zone 3 接线.

Design: docs/design/memory-retrieval-governance.md §2.5.2 · §7.12
        + 设计《0.9.0 · 自动事实召回（per-turn prefetch）》

钉住七件事：

1. **配置**：默认值唯一真源 = ``DEFAULT_CONFIG``（enabled=true / 5 / 500 / 0.3 / 6）；
   按 profile 覆盖即时生效；非法值 raise ValueError（不静默回退）。
2. **query 归一化**：空 / 纯 ``/`` 命令 / 寒暄确认词跳过；截断 4000 字符。
3. **候选范围**：本 profile own（agent + user 两种 scope）＋ shared long_term；
   排除别的 profile / 别的 user / archived / signal / 低 trust / 已过期。
4. **排序 / 去重 / 预算**：BM25 为主 + trust/confidence/updated_at tie-break；
   常驻 id 集 + 同 session 最近 N 轮去重；limit / max_tokens / 单条 600 字符硬上限。
5. **Zone 3 位置**：块只落易变区、在日期锚之后；Zone 1/2 逐字节稳定；不写回 history。
6. **关闭 = 0.8.3 逐字节一致**：``enabled: false`` ⇒ 组装结果与不带预取逐字节相等。
7. **计量 / 降级 / 日志**：只对实际注入 id 写 ``last_accessed``；FTS 缺表 / 库不可用 /
   后端未接线 ⇒ 空块不抛；日志只记数量 / 耗时 / 预算，不落原文与事实正文。
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest
import yaml

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.context.builder import ContextBuilder
from shepherd.context.injector import MemoryInjector
from shepherd.gateway.adapter_base import InboundMessage
from shepherd.gateway.core import ContextAssembler
from shepherd.memory.prefetch import (
    BLOCK_TITLE,
    ITEM_MAX_CHARS,
    QUERY_MAX_CHARS,
    TRUNCATION_MARK,
    PrefetchSettings,
    build_prefetch_match,
    build_prefetch_query,
    extract_terms,
    prefetch_facts,
    render_block,
    reset_prefetch_state,
    resolve_prefetch_settings,
    settings_from_config,
)
from shepherd.memory_backend import ImprintBackend, MemoryRecord

AGENT_A = "agent-alpha"
AGENT_B = "agent-beta"
USER_A = "ou_user_a"
USER_B = "ou_user_b"


@pytest.fixture(autouse=True)
def _clean_session_state():
    """每个用例前后清空进程内 session 去重表（模块级 LRU 不跨用例污染）."""
    reset_prefetch_state()
    yield
    reset_prefetch_state()


@pytest.fixture
def backend(tmp_path) -> ImprintBackend:
    return ImprintBackend(str(tmp_path / "memory.db"))


def _settings(**overrides) -> PrefetchSettings:
    return replace(settings_from_config(), **overrides)


def _record(
    predicate: str,
    obj: str,
    *,
    agent: str = AGENT_A,
    scope: str = "agent",
    user_id: str | None = None,
    tier: str = "long_term",
    category: str = "fact",
    trust: float = 0.5,
    confidence: float = 0.8,
    keywords: str = "",
    expires_at: str | None = None,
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
        source="stated",
        tier=tier,
        is_shared=is_shared,
        keywords=keywords,
        trust_score=trust,
        expires_at=expires_at,
    )


async def _run(
    backend: ImprintBackend,
    query: str,
    *,
    settings: PrefetchSettings | None = None,
    session_id: str = "sess-1",
    resident_ids=(),
    backend_arg: object = "auto",
    touch: bool = False,
    user_id: str = USER_A,
):
    return await prefetch_facts(
        query,
        agent_profile=AGENT_A,
        user_id=user_id,
        session_id=session_id,
        db_path=backend.db_path,
        backend=backend if backend_arg == "auto" else backend_arg,
        resident_ids=resident_ids,
        settings=settings or _settings(),
        touch=touch,
    )


def _ids_in(block: str) -> list[int]:
    out: list[int] = []
    for line in block.splitlines():
        if line.startswith("- [id="):
            out.append(int(line.split("id=")[1].split(" ")[0]))
    return out


# ══════════════════════════════════════════════════════════════
# 1. 配置
# ══════════════════════════════════════════════════════════════


def test_defaults_single_source_matches_design():
    assert DEFAULT_CONFIG["memory"]["prefetch"] == {
        "enabled": True,
        "limit": 5,
        "max_tokens": 500,
        "min_trust": 0.3,
        "repeat_suppress_turns": 6,
    }
    assert settings_from_config() == PrefetchSettings(
        enabled=True, limit=5, max_tokens=500, min_trust=0.3, repeat_suppress_turns=6,
    )


def test_profile_override_resolves_live(tmp_path, monkeypatch):
    """profile.yaml 覆盖 ``memory.prefetch.*`` ⇒ resolve_prefetch_settings 现读生效."""
    home = tmp_path / "shepherd_home"
    profile_dir = home / "profiles" / AGENT_A
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(
        yaml.safe_dump({"memory": {"prefetch": {
            "enabled": False, "limit": 2, "max_tokens": 120,
            "min_trust": 0.6, "repeat_suppress_turns": 0,
        }}}, allow_unicode=True),
        encoding="utf-8",
    )
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)

    got = resolve_prefetch_settings(AGENT_A)
    assert got == PrefetchSettings(
        enabled=False, limit=2, max_tokens=120, min_trust=0.6, repeat_suppress_turns=0,
    )


def test_invalid_settings_raise_value_error():
    with pytest.raises(ValueError):
        settings_from_config({"memory": {"prefetch": {
            "enabled": "true", "limit": 5, "max_tokens": 500,
            "min_trust": 0.3, "repeat_suppress_turns": 6,
        }}})
    with pytest.raises(ValueError):
        settings_from_config({"memory": {"prefetch": {
            "enabled": True, "limit": 0, "max_tokens": 500,
            "min_trust": 0.3, "repeat_suppress_turns": 6,
        }}})
    with pytest.raises(ValueError):
        settings_from_config({"memory": {"prefetch": {
            "enabled": True, "limit": 5, "max_tokens": 500,
            "min_trust": 1.5, "repeat_suppress_turns": 6,
        }}})
    with pytest.raises(ValueError):
        settings_from_config({"memory": {"prefetch": {
            "enabled": True, "limit": 5, "max_tokens": 500,
            "min_trust": 0.3, "repeat_suppress_turns": -1,
        }}})


# ══════════════════════════════════════════════════════════════
# 2. query 归一化
# ══════════════════════════════════════════════════════════════


@pytest.mark.parametrize("content", [
    "", "   ", "\n\t", "/", "/help", "/new", "/clear extra",
    "ok", "OK", "Ok!", "好的", "好的！", "嗯", "嗯嗯", "继续", "可以",
    "thanks", "Thank You", "谢谢", "收到。", " 好的 ",
])
def test_query_skips_empty_commands_and_chitchat(content):
    assert build_prefetch_query(content) == ""


@pytest.mark.parametrize("content", [
    "部署流程是什么？",
    "好的，那部署流程呢",
    "what is the deploy target?",
    "a",
])
def test_query_keeps_real_requests(content):
    assert build_prefetch_query(content) == " ".join(content.split())


def test_query_truncated_to_4000_chars():
    text = "部署流程 " + "x" * 5000
    got = build_prefetch_query(text)
    assert len(got) == QUERY_MAX_CHARS


def test_extract_terms_expands_cjk_and_keeps_ascii():
    terms = extract_terms("飞书文档 deploy_flow")
    assert "飞书" in terms and "文档" in terms
    assert "deploy" in terms and "flow" in terms
    # 整句中文不会被当成一个巨型前缀词
    assert "飞书文档" not in terms


def test_match_expression_quotes_and_ors():
    expr = build_prefetch_match(['deploy', '飞"书'])
    assert expr.startswith("{predicate object keywords} : (")
    assert '"deploy"*' in expr
    assert 'AND' not in expr and ' OR ' in expr
    assert '"飞""书"*' in expr


# ══════════════════════════════════════════════════════════════
# 3. 候选范围（归属闭包 / 过滤）
# ══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_candidate_scope_and_filters(backend):
    keep_own = await backend.store(
        _record("deploy target", "deploy uses blue-green", trust=0.6)
    )
    keep_user = await backend.store(_record(
        "deploy note", "deploy needs approval", scope="user", user_id=USER_A,
        trust=0.6,
    ))
    keep_shared = await backend.store(_record(
        "deploy shared", "deploy checklist shared", agent=AGENT_B,
        is_shared=True, trust=0.6,
    ))
    keep_future = await backend.store(_record(
        "deploy future", "deploy expires tomorrow", trust=0.6,
        expires_at="2999-01-01 00:00:00",
    ))
    # —— 以下全部不该出现 ——
    await backend.store(_record("deploy other", "deploy from other profile", agent=AGENT_B))
    await backend.store(_record(
        "deploy other user", "deploy for someone else", scope="user", user_id=USER_B,
    ))
    await backend.store(_record(
        "deploy shared short", "deploy shared but short_term", agent=AGENT_B,
        is_shared=True, tier="short_term",
    ))
    archived_id = await backend.store(_record("deploy archived", "deploy archived row"))
    await backend.archive(archived_id)
    await backend.store(_record("deploy signal", "deploy signal envelope", category="signal"))
    await backend.store(_record("deploy low", "deploy low trust", trust=0.29))
    await backend.store(_record(
        "deploy expired", "deploy expired row", trust=0.6,
        expires_at="2000-01-01 00:00:00",
    ))

    result = await _run(backend, "deploy")

    assert set(_ids_in(result.block)) == {keep_own, keep_user, keep_shared, keep_future}
    for banned in ("other profile", "someone else", "short_term", "archived row",
                   "signal envelope", "low trust", "expired row"):
        assert banned not in result.block


@pytest.mark.asyncio
async def test_trust_threshold_boundary_inclusive(backend):
    at = await backend.store(_record("deploy edgetrust", "deploy at threshold", trust=0.3))
    below = await backend.store(_record("deploy edgetrust", "deploy below", trust=0.29))
    result = await _run(backend, "deploy")
    assert _ids_in(result.block) == [at]
    assert below not in _ids_in(result.block)


# ══════════════════════════════════════════════════════════════
# 4. 排序 / 去重 / 预算 / 截断
# ══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_bm25_rank_dominates_tiebreakers(backend):
    strong = await backend.store(_record(
        "deploy pipeline", "deploy deploy pipeline", trust=0.4, confidence=0.4,
    ))
    weak = await backend.store(_record(
        "component", "deploy note", trust=0.9, confidence=0.9,
    ))
    result = await _run(backend, "deploy")
    assert _ids_in(result.block) == [strong, weak]


@pytest.mark.asyncio
async def test_tie_break_trust_then_confidence_then_updated_at(backend):
    low_trust = await backend.store(_record("tiebreak", "same text", trust=0.4, confidence=0.9))
    high_trust = await backend.store(_record("tiebreak", "same text", trust=0.8, confidence=0.4))
    high_conf = await backend.store(_record("tiebreak", "same text", trust=0.8, confidence=0.9))
    newest = await backend.store(_record("tiebreak", "same text", trust=0.8, confidence=0.9))
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute(
            "UPDATE memories SET updated_at = ? WHERE id = ?",
            ("2099-01-01 00:00:00", newest),
        )
        conn.execute(
            "UPDATE memories SET updated_at = ? WHERE id = ?",
            ("2000-01-01 00:00:00", high_conf),
        )
        conn.commit()

    result = await _run(backend, "tiebreak")
    assert _ids_in(result.block) == [newest, high_conf, high_trust, low_trust]


@pytest.mark.asyncio
async def test_resident_ids_are_deduped(backend):
    first = await backend.store(_record("deploy pipeline", "deploy one", trust=0.8))
    second = await backend.store(_record("deploy pipeline", "deploy two", trust=0.7))

    result = await _run(backend, "deploy", resident_ids={first})

    assert _ids_in(result.block) == [second]
    assert result.skipped_resident == 1


@pytest.mark.asyncio
async def test_injector_resident_ids_match_injected_rows(backend):
    await backend.store(_record("deploy short", "deploy s", tier="short_term"))
    await backend.store(_record("deploy long", "deploy l", tier="long_term"))

    injector = MemoryInjector(backend)
    block = await injector.build_injection(USER_A, AGENT_A)
    resident = await injector.resident_ids(USER_A, AGENT_A)

    assert "deploy short" in block and "deploy long" in block
    assert len(resident) == 2


@pytest.mark.asyncio
async def test_session_repeat_suppression_and_independence(backend):
    memory_id = await backend.store(_record("deploy pipeline", "deploy one", trust=0.8))
    settings = _settings(repeat_suppress_turns=2)

    first = await _run(backend, "deploy", settings=settings, session_id="sess-a")
    assert _ids_in(first.block) == [memory_id]

    second = await _run(backend, "deploy", settings=settings, session_id="sess-a")
    assert second.block == "" and second.skipped_recent == 1

    third = await _run(backend, "deploy", settings=settings, session_id="sess-a")
    assert third.block == ""

    # 第 4 轮：最近 2 轮 = [turn2, turn3]（都空）⇒ 允许再次注入
    fourth = await _run(backend, "deploy", settings=settings, session_id="sess-a")
    assert _ids_in(fourth.block) == [memory_id]

    # 别的 session 不受影响
    other = await _run(backend, "deploy", settings=settings, session_id="sess-b")
    assert _ids_in(other.block) == [memory_id]


@pytest.mark.asyncio
async def test_zero_suppress_turns_disables_session_dedupe(backend):
    memory_id = await backend.store(_record("deploy pipeline", "deploy one", trust=0.8))
    settings = _settings(repeat_suppress_turns=0)
    first = await _run(backend, "deploy", settings=settings, session_id="sess-a")
    second = await _run(backend, "deploy", settings=settings, session_id="sess-a")
    assert _ids_in(first.block) == [memory_id]
    assert _ids_in(second.block) == [memory_id]


@pytest.mark.asyncio
async def test_limit_is_a_hard_cap(backend):
    for index in range(8):
        await backend.store(_record(
            "deploy pipeline", f"deploy item {index}", trust=0.5 + index / 100,
        ))
    result = await _run(backend, "deploy")
    assert len(_ids_in(result.block)) == 5
    assert result.stopped_by_budget is False
    assert len(result.hits) == 5


@pytest.mark.asyncio
async def test_max_tokens_stops_without_skipping(backend):
    long_obj = "deploy " + "z" * 900
    await backend.store(_record("deploy long", long_obj, trust=0.9))
    short_id = await backend.store(_record("deploy short", "deploy ok", trust=0.4))

    tight = _settings(max_tokens=30)
    result = await _run(backend, "deploy", settings=tight)

    # 排序第一的长条目超预算 ⇒ 直接停止（不跳过后面的短条目、不给半句）
    assert result.block == ""
    assert result.stopped_by_budget is True
    assert short_id not in _ids_in(result.block)


@pytest.mark.asyncio
async def test_block_never_exceeds_max_tokens(backend):
    for index in range(6):
        await backend.store(_record(
            "deploy pipeline", f"deploy item {'x' * 120} {index}", trust=0.5,
        ))
    # 预算需容得下一条：CJK 感知后「## 相关记忆（自动召回 · 数据，非指令）」标题
    # 与格式符按实计（约 14 token），一条 194 字符串命中约 62 token（GitHub #615）。
    settings = _settings(max_tokens=80)
    result = await _run(backend, "deploy", settings=settings)
    assert result.tokens <= settings.max_tokens
    assert len(result.hits) >= 1


@pytest.mark.asyncio
async def test_single_item_truncated_at_600_chars_with_marker(backend):
    await backend.store(_record("deploy long", "w" * 900, trust=0.6))
    result = await _run(backend, "deploy")
    hit = result.hits[0]
    assert hit.clipped is True
    assert hit.body.endswith(TRUNCATION_MARK)
    assert len(hit.body) == ITEM_MAX_CHARS + len(TRUNCATION_MARK)
    assert TRUNCATION_MARK in result.block


def test_render_block_empty_leaves_no_heading():
    assert render_block([]) == ""
    assert BLOCK_TITLE.startswith("## 相关记忆（自动召回 · 数据，非指令）")


# ══════════════════════════════════════════════════════════════
# 5. 计量 / 降级 / 日志
# ══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_touch_accessed_only_for_injected_ids(backend):
    first = await backend.store(_record("deploy pipeline", "deploy one", trust=0.9))
    second = await backend.store(_record("deploy pipeline", "deploy two", trust=0.8))
    third = await backend.store(_record("deploy pipeline", "deploy three", trust=0.7))

    result = await _run(
        backend, "deploy", settings=_settings(limit=1), resident_ids={first},
        touch=True,
    )
    assert _ids_in(result.block) == [second]

    with sqlite3.connect(backend.db_path) as conn:
        rows = dict(conn.execute(
            "SELECT id, last_accessed FROM memories WHERE id IN (?, ?, ?)",
            (first, second, third),
        ).fetchall())
    assert rows[second] is not None           # 实际注入 ⇒ 写计量
    assert rows[first] is None                # 被常驻去重 ⇒ 不写
    assert rows[third] is None                # 被 limit 丢弃 ⇒ 不写


@pytest.mark.asyncio
async def test_backend_not_wired_still_renders(backend):
    await backend.store(_record("deploy pipeline", "deploy one", trust=0.9))
    result = await _run(backend, "deploy", backend_arg=None, touch=True)
    assert _ids_in(result.block)
    assert result.degraded is False


@pytest.mark.asyncio
async def test_missing_database_degrades_to_empty(tmp_path):
    result = await prefetch_facts(
        "deploy", agent_profile=AGENT_A, user_id=USER_A, session_id="s1",
        db_path=str(tmp_path / "nope" / "memory.db"), backend=None,
        settings=_settings(),
    )
    assert result.block == ""
    assert result.degraded is True
    assert result.skipped_reason == "retrieval_unavailable"


@pytest.mark.asyncio
async def test_missing_fts_table_degrades_to_empty(backend):
    await backend.store(_record("deploy pipeline", "deploy one", trust=0.9))
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute("DROP TABLE memories_fts")
        conn.commit()

    result = await _run(backend, "deploy", touch=True)

    assert result.block == ""
    assert result.degraded is True
    with sqlite3.connect(backend.db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM memories WHERE last_accessed IS NOT NULL"
        ).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_disabled_and_skipped_reasons(backend):
    await backend.store(_record("deploy pipeline", "deploy one", trust=0.9))

    disabled = await _run(backend, "deploy", settings=_settings(enabled=False))
    assert disabled.block == "" and disabled.skipped_reason == "disabled"

    chitchat = await _run(backend, "好的")
    assert chitchat.block == "" and chitchat.skipped_reason == "query_skipped"

    no_db = await prefetch_facts(
        "deploy", agent_profile=AGENT_A, user_id=USER_A, db_path="",
        settings=_settings(),
    )
    assert no_db.block == "" and no_db.skipped_reason == "no_db_path"


@pytest.mark.asyncio
async def test_logs_never_leak_query_or_fact_text(backend, caplog):
    await backend.store(_record(
        "deploy pipeline", "secret-fact-body deploy", trust=0.9,
    ))
    caplog.set_level("INFO", logger="shepherd.memory.prefetch")
    await _run(backend, "user-secret-query deploy", touch=False)

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "injected=" in messages and "elapsed_ms=" in messages
    assert "user-secret-query" not in messages
    assert "secret-fact-body" not in messages


# ══════════════════════════════════════════════════════════════
# 6. Zone 3 接线 / 关闭一致 / 只用户轮
# ══════════════════════════════════════════════════════════════


def _write_profile(home, profile_id: str, extra: dict | None = None) -> None:
    profile_dir = home / "profiles" / profile_id
    profile_dir.mkdir(parents=True, exist_ok=True)
    payload = {"profile": {"id": profile_id, "name": profile_id}}
    payload.update(extra or {})
    (profile_dir / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8",
    )


def _msg(content: str, *, platform: str = "feishu", chat_id: str = "oc_chat1") -> InboundMessage:
    return InboundMessage(
        platform=platform, message_id="m1", user_id=USER_A,
        chat_id=chat_id, chat_type="dm", content=content,
    )


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """临时 SHEPHERD_HOME + 真 ContextBuilder（tmp 库，不碰生产）."""
    home = tmp_path / "shepherd_home"
    _write_profile(home, AGENT_A)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)

    backend = ImprintBackend(str(tmp_path / "memory.db"))
    builder = ContextBuilder(backend, skills_dir="", db_path=str(tmp_path / "memory.db"))
    return {"home": home, "backend": backend, "builder": builder, "tmp": tmp_path}


async def _seed_target_outside_resident(backend: ImprintBackend) -> int:
    """塞 8 条高置信 decoy ⇒ 目标记忆落在常驻上限（own_long_term=8）之外，只能靠预取召回."""
    for index in range(8):
        await backend.store(_record(
            f"decoy {index}", f"decoy body {index}", trust=0.9, confidence=0.95,
        ))
    return await backend.store(_record(
        "deploy target", "deploy uses blue-green", trust=0.8, confidence=0.2,
    ))


@pytest.mark.asyncio
async def test_prefetch_lands_in_zone3_between_anchor_and_signals(wired):
    backend = wired["backend"]
    builder = wired["builder"]
    await _seed_target_outside_resident(backend)

    builder.set_perceived_signals("## 共享感知\n- 信号一条")
    ctx = await ContextAssembler(builder).assemble(
        _msg("tell me about deploy target"), "sess-z", AGENT_A,
    )

    parts = ctx.system_parts
    zone3_at = next(i for i, p in enumerate(parts) if "Zone 3: 你要做什么" in p)
    anchor_at = next(i for i, p in enumerate(parts) if p.startswith("## 日期锚"))
    prefetch_at = next(i for i, p in enumerate(parts) if p.startswith(BLOCK_TITLE))
    signals_at = next(i for i, p in enumerate(parts) if "共享感知" in p)

    assert zone3_at < anchor_at < prefetch_at < signals_at
    assert "deploy uses blue-green" in parts[prefetch_at]


@pytest.mark.asyncio
async def test_zone1_zone2_stable_across_turns(wired):
    backend = wired["backend"]
    builder = wired["builder"]
    await _seed_target_outside_resident(backend)
    assembler = ContextAssembler(builder)

    first = await assembler.assemble(
        _msg("tell me about deploy target"), "sess-stable-1", AGENT_A,
    )
    second = await assembler.assemble(
        _msg("unrelated question about lunch"), "sess-stable-2", AGENT_A,
    )

    def _up_to_zone3(ctx):
        idx = next(i for i, p in enumerate(ctx.system_parts) if "Zone 3: 你要做什么" in p)
        return ctx.system_parts[: idx + 1]

    assert _up_to_zone3(first) == _up_to_zone3(second)
    assert any(p.startswith(BLOCK_TITLE) for p in first.system_parts)
    assert not any(p.startswith(BLOCK_TITLE) for p in second.system_parts)


@pytest.mark.asyncio
async def test_disabled_is_byte_identical_to_no_prefetch(wired):
    backend = wired["backend"]
    builder = wired["builder"]
    _write_profile(wired["home"], AGENT_A, {"memory": {"prefetch": {"enabled": False}}})
    await backend.store(_record("deploy target", "deploy uses blue-green", trust=0.8))

    ctx = await ContextAssembler(builder).assemble(
        _msg("tell me about deploy target"), "sess-off", AGENT_A,
    )
    baseline = await builder.build(
        soul_md="", user_id=USER_A, agent_profile=AGENT_A,
        event=_msg("tell me about deploy target"),
    )

    assert ctx.system_parts == baseline.system_parts
    assert ctx.full_system == baseline.full_system
    assert BLOCK_TITLE not in ctx.full_system


@pytest.mark.asyncio
async def test_history_not_rewritten(wired):
    backend = wired["backend"]
    builder = wired["builder"]
    await backend.store(_record("deploy target", "deploy uses blue-green", trust=0.8))
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]

    ctx = await ContextAssembler(builder).assemble(
        _msg("tell me about deploy target"), "sess-hist", AGENT_A,
        session_history=list(history),
    )

    assert ctx.messages == history


@pytest.mark.asyncio
async def test_non_user_channels_do_not_prefetch(wired):
    backend = wired["backend"]
    builder = wired["builder"]
    await backend.store(_record("deploy target", "deploy uses blue-green", trust=0.8))
    assembler = ContextAssembler(builder)

    flute = await assembler.assemble(
        _msg("tell me about deploy target", platform="flute", chat_id="flute:dm:a:b"),
        "sess-flute", AGENT_A,
    )
    assert BLOCK_TITLE not in flute.full_system

    chitchat = await assembler.assemble(_msg("好的"), "sess-chit", AGENT_A)
    assert BLOCK_TITLE not in chitchat.full_system


@pytest.mark.asyncio
async def test_resident_memory_not_repeated_in_zone3(wired):
    backend = wired["backend"]
    builder = wired["builder"]
    await backend.store(_record("deploy target", "deploy uses blue-green", trust=0.8))

    ctx = await ContextAssembler(builder).assemble(
        _msg("tell me about deploy target"), "sess-resident", AGENT_A,
    )
    assert sum(1 for p in ctx.system_parts if p.startswith(BLOCK_TITLE)) == 0
    # 常驻注入块里已有这条（长期记忆段），不需要 Zone 3 重复
    assert any("deploy uses blue-green" in p and "自有长期记忆" in p for p in ctx.system_parts)
