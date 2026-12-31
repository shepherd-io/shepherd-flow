"""fact_store · 0.9.0 M4：检索 / 探测 / 关系 / 历史 / 实体 / 反馈 / 关键词 + 委托 remember.

设计 · Design: docs/design/memory-retrieval-governance.md §7.10（0.9.0 M4）

本文件钉七类纪律：

① **caller-bound + 按 Profile 装配** —— ``agent_profile`` 不进 ``input_schema``；
   装配绑定归属，基座注册表没有它，白名单可摘掉；policy 逐动作（只读 / 安全写）与
   ``TOOL_ICONS`` / locale 同增同减。
② **只读动作零写入** —— search / probe / related / history / entities 跑完，
   ``memories`` / ``memory_archive`` / Fact Store 旁表逐行不变（连 ``last_accessed`` 都不写）。
③ **敏感边界** —— 仅本 profile own 与 ``is_shared=1 AND tier='long_term'`` 的 shared；
   不返回 ``category='signal'``；别的 profile 的行 / 实体 / 归档副本一律不可见。
④ **feedback** —— 只改 ``trust_score``（±0.1，clamp [0,1]）并追加 ``memory_feedback``
   一行；``confidence`` / ``evidence_count`` / ``status`` / ``updated_at`` 不动。
⑤ **keywords** —— 显式 add 立即生效（写 ``memories.keywords`` + 候选行 explicit/promoted=1，
   立刻可被 search 命中）；remove 立即生效（候选行 promoted=0，行保留）。
⑥ **add / update / forget 委托 remember** —— 同一写路径：与 remember 写同一形状的行、
   同一归档；update 同 predicate 替换（旧条 archived + supersedes 边）；不复制 SQL。
⑦ **entity** —— 规范名 / 别名 ``norm`` 精确匹配（大小写 / 空白变体同实体）；
   实体按 profile 隔离；归档 / 删除不碰实体表。
"""

from __future__ import annotations

import importlib
import re
import sqlite3

import pytest

from shepherd.gateway.status import TOOL_ICONS
from shepherd.locales import LocaleManager
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.tools import fact_store as FS
from shepherd.tools import tool_policy as TP
from shepherd.tools.fact_store import (
    ACTIONS,
    ENTITIES_MAX_LIMIT,
    PROBE_MAX_LIMIT,
    RELATED_MAX_LIMIT,
    READ_ACTIONS,
    WRITE_ACTIONS,
    create_fact_store_tool,
)
from shepherd.tools.remember import create_remember_tool

AGENT_A = "agent-alpha"
AGENT_B = "agent-beta"

_TABLES = (
    "memories", "memory_archive", "memory_entities", "memory_entity_aliases",
    "memory_entity_links", "memory_links", "memory_feedback", "memory_keyword_candidates",
)


# ── fixtures / helpers ──────────────────────────────────────────────────


@pytest.fixture
def backend(tmp_path) -> ImprintBackend:
    return ImprintBackend(str(tmp_path / "memory.db"))


def _tool(backend: ImprintBackend, caller: str = AGENT_A) -> dict:
    return create_fact_store_tool(lambda: backend, caller)


async def _call(tool: dict, **kwargs) -> str:
    return await tool["handler"](**kwargs)


def _ids(output: str) -> list[int]:
    return [int(m) for m in re.findall(r"\[id=(\d+)", output)]


async def _add(
    backend: ImprintBackend,
    *,
    predicate: str,
    obj: str,
    agent: str = AGENT_A,
    category: str = "fact",
    tier: str = "long_term",
    scope: str = "agent",
    is_shared: bool = False,
    confidence: float = 0.8,
    evidence_count: int = 1,
    keywords: str = "",
    trust_score: float = 0.5,
    entities: tuple[str, ...] = (),
    archived: bool = False,
) -> int:
    record = MemoryRecord(
        scope=scope,
        user_id=None,
        agent_profile=agent,
        category=category,
        predicate=predicate,
        object=obj,
        confidence=confidence,
        source="observed",
        evidence_count=evidence_count,
        tier=tier,
        is_shared=is_shared,
        keywords=keywords,
        trust_score=trust_score,
    )
    rid = await backend.store(record)
    if entities:
        await backend.link_memory_entities(rid, list(entities), agent)
    if archived:
        await backend.archive(rid)
    return rid


def _snapshot(db_path: str) -> dict[str, list[tuple]]:
    """把 Fact Store 全部相关表逐行快照（对比只读动作零写入）."""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        out: dict[str, list[tuple]] = {}
        for table in _TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            out[table] = sorted(tuple(row) for row in rows)
        return out


def _raw(db_path: str, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, args).fetchall()


# ══════════════════════════════════════════════════════════════════════
# ① 工具定义 / 策略 / 图标 / locale / 装配
# ══════════════════════════════════════════════════════════════════════


def test_schema_policy_and_actions_are_in_sync():
    template = FS.FACT_STORE_TOOL_DEF_TEMPLATE
    schema = template["input_schema"]
    enum = schema["properties"]["action"]["enum"]
    assert tuple(enum) == ACTIONS
    assert "agent_profile" not in schema["properties"], "归属不能进 input_schema"

    decl = TP.declaration("fact_store")
    assert decl is not None
    assert decl.get("conditional") is True, "按 profile 装配的条件工具"
    assert set(decl["actions"]) == set(ACTIONS)

    for action in READ_ACTIONS:
        attrs = decl["actions"][action]
        assert attrs["risk"] == TP.RISK_READ_ONLY, action
        assert attrs["summary_turn"] is True, action
        assert attrs["class"] == TP.CLASS_READ, action
    for action in WRITE_ACTIONS:
        attrs = decl["actions"][action]
        assert attrs["risk"] == TP.RISK_SAFE_WRITE, action
        assert attrs["summary_turn"] is False, action
        assert attrs["class"] == TP.CLASS_EXECUTE, action

    # 防漂移守卫对本工具自身干净（其它工具是否注册不在本文件断言范围）
    assert [p for p in TP.validate([template]) if p.startswith("fact_store")] == []


def test_icons_and_locales_cover_fact_store():
    assert TOOL_ICONS.get("fact_store") == "🧠"
    assert [t for t, i in TOOL_ICONS.items() if i == "🧠"] == ["fact_store"], "图标不应撞车"

    zh = LocaleManager("zh")
    en = LocaleManager("en")
    assert zh.t("tool.label.fact_store") == "事实"
    assert en.t("tool.label.fact_store") == "fact_store"
    for action in ACTIONS:
        key = f"tool.action.fact_store.{action}"
        assert zh.t(key) != key, f"缺 zh 动作模板 {key}"
        assert en.t(key) != key, f"缺 en 动作模板 {key}"


def _registry(config: dict, profile: str | None = AGENT_A):
    loop = importlib.import_module("shepherd.core.loop")
    return loop._apply_allowed_tools(loop.build_registry(), config, profile=profile)


def _names(registry) -> set[str]:
    return {str(t["name"]) for t in registry.tool_defs()}


def test_wiring_binds_profile_and_respects_allowlist():
    reg = _registry({})
    assert "fact_store" in _names(reg)
    schema = [s for s in reg.get_schemas() if s["name"] == "fact_store"][0]
    properties = (schema.get("input_schema") or schema.get("parameters"))["properties"]
    assert "agent_profile" not in properties

    # 无归属 ⇒ 不装（可见边界不可定）
    assert "fact_store" not in _names(_registry({}, profile=None))
    assert "fact_store" not in _names(_registry({}, profile="   "))
    # 白名单没点名 ⇒ 不装；点名 ⇒ 装
    assert "fact_store" not in _names(
        _registry({"capabilities": {"allowed_tools": ["read_file"]}})
    )
    assert "fact_store" in _names(
        _registry({"capabilities": {"allowed_tools": ["read_file", "fact_store"]}})
    )
    # 黑名单减法
    assert "fact_store" not in _names(
        _registry({"capabilities": {"disabled_tools": ["fact_store"]}})
    )


# ══════════════════════════════════════════════════════════════════════
# ② 只读动作零写入 + 敏感边界
# ══════════════════════════════════════════════════════════════════════


async def test_read_only_actions_write_nothing(backend):
    own_id = await _add(
        backend, predicate="deploy_target", obj="staging 走 k8s",
        entities=("Deploy",), keywords="k8s 预发",
    )
    shared_id = await _add(
        backend, predicate="shared_fact", obj="共享长期事实",
        agent=AGENT_B, is_shared=True,
    )
    await _add(backend, predicate="my_lesson", obj="我自己的经验")
    await _add(
        backend, predicate="old_fact", obj="旧事实", archived=True,
    )
    await backend.add_memory_link(own_id, shared_id, "relates_to")
    db_path = str(backend.db_path)
    before = _snapshot(db_path)

    tool = _tool(backend)
    outputs = [
        await _call(tool, action="search", query="k8s"),
        await _call(tool, action="search", query="旧事实", source="archive"),
        await _call(tool, action="probe", entity="Deploy"),
        await _call(tool, action="related", fact_id=own_id),
        await _call(tool, action="history", fact_id=own_id),
        await _call(tool, action="entities"),
    ]
    for out in outputs:
        assert "❌" not in out, out
    after = _snapshot(db_path)
    assert after == before, "只读动作不得写任何表（含 last_accessed）"


async def test_search_matches_memory_search_fields_and_visibility(backend):
    own_id = await _add(
        backend, predicate="deploy_target", obj="staging 走 k8s",
        entities=("Deploy",), keywords="k8s 预发", trust_score=0.7,
    )
    await _add(backend, predicate="other_profile", obj="staging 别人的", agent=AGENT_B)
    await _add(
        backend, predicate="shared_short", obj="staging 共享短期",
        agent=AGENT_B, is_shared=True, tier="decay",
    )
    await _add(
        backend, predicate="shared_long", obj="staging 共享长期",
        agent=AGENT_B, is_shared=True, tier="long_term",
    )
    await _add(backend, predicate="sig", obj="staging 信号", category="signal")

    tool = _tool(backend)
    out = await _call(tool, action="search", query="staging")
    assert "fact_store" in out and "k8s k8s" not in out
    assert f"id={own_id}" in out
    assert "shared_long" not in out, "scope=own 只查自己（shared 要显式 scope=shared）"
    assert "other_profile" not in out, "别的 profile 不可见"
    assert "sig" not in out, "signal 不召回"
    for field in ("conf ", "trust ", "ev ", "keywords: k8s、预发", "entities: Deploy"):
        assert field in out, (field, out)

    # scope=shared 只读 is_shared=1 且 long_term 的行（与记忆注入同源）
    shared_out = await _call(tool, action="search", query="staging", scope="shared")
    assert "shared_long" in shared_out
    assert "shared_short" not in shared_out and "other_profile" not in shared_out
    assert "sig" not in shared_out
    assert "scope=shared" in shared_out

    # 归档：只 own、带 provenance（memory_archive 无 keywords/trust ⇒ 缺省值）
    archived_id = await _add(backend, predicate="arch_old", obj="staging 已归档")
    await backend.archive_to_external(archived_id, "capacity_overflow")
    archive_out = await _call(tool, action="search", query="staging", source="archive")
    assert "archive" in archive_out and "original_id=" in archive_out
    assert "staging 别人的" not in archive_out
    bad = await _call(tool, action="search", query="x", source="archive", scope="shared")
    assert "source=archive" in bad and "scope=own" in bad

    # 参数校验与 memory_search 同口径、前缀是 fact_store
    empty = await _call(tool, action="search", query="  ")
    assert empty.startswith("[fact_store]") and "query 不能为空" in empty
    assert "非法 scope" in await _call(tool, action="search", query="x", scope="global")


# ══════════════════════════════════════════════════════════════════════
# ③ probe：规范名 / 别名 / 隔离
# ══════════════════════════════════════════════════════════════════════


async def test_probe_matches_canonical_alias_and_variants(backend):
    fact_id = await _add(
        backend, predicate="deploy_target", obj="staging 走 k8s",
        entities=("Deploy",),
    )
    other_id = await _add(
        backend, predicate="deploy_owner", obj="Deploy 由平台组维护",
        entities=("Deploy",), trust_score=0.8,
    )
    db_path = str(backend.db_path)
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            "SELECT entity_id FROM memory_entities WHERE agent_profile = ? AND norm_name = ?",
            (AGENT_A, "deploy"),
        )
        entity_id = int(cur.fetchone()[0])
        conn.execute(
            "INSERT INTO memory_entity_aliases (entity_id, alias, norm_alias, agent_profile)"
            " VALUES (?, '部署', '部署', ?)",
            (entity_id, AGENT_A),
        )
        conn.commit()

    tool = _tool(backend)
    # 大小写 / 空白变体 → 同一实体
    out = await _call(tool, action="probe", entity="  dEpLoY  ")
    assert "canonical=Deploy" in out and "matched_by=canonical" in out
    assert f"id={fact_id}" in out and f"id={other_id}" in out
    # 按 trust 降序：trust 0.8 的在前
    assert _ids(out)[0] == other_id
    assert "aliases: 部署" in out

    # 别名命中
    alias_out = await _call(tool, action="probe", entity="部署")
    assert "canonical=Deploy" in alias_out and "matched_by=alias" in alias_out

    # 未匹配 → 明确无命中（不做模糊）
    miss = await _call(tool, action="probe", entity="Dep")
    assert "无命中" in miss and "不做模糊匹配" in miss

    missing_arg = await _call(tool, action="probe", entity="")
    assert missing_arg.startswith("[fact_store]") and "entity" in missing_arg

    limit_out = await _call(tool, action="probe", entity="Deploy", limit=1)
    assert "另有 1 条未列出" in limit_out
    assert "limit 越界" in await _call(
        tool, action="probe", entity="Deploy", limit=PROBE_MAX_LIMIT + 1,
    )


async def test_entity_isolation_between_profiles(backend):
    await _add(backend, predicate="a_fact", obj="A 的事实", entities=("Deploy",), agent=AGENT_A)
    await _add(backend, predicate="b_fact", obj="B 的事实", entities=("Deploy",), agent=AGENT_B)

    out_a = await _call(_tool(backend, AGENT_A), action="probe", entity="Deploy")
    assert "A 的事实" in out_a and "B 的事实" not in out_a
    assert "facts 1" in out_a

    out_b = await _call(_tool(backend, AGENT_B), action="probe", entity="Deploy")
    assert "B 的事实" in out_b and "A 的事实" not in out_b

    entities_a = await _call(_tool(backend, AGENT_A), action="entities")
    assert "Deploy" in entities_a and "命中 1 条" in entities_a
    assert "entity_id=" in entities_a


# ══════════════════════════════════════════════════════════════════════
# ④ related / history：1 层关系 + 归档副本 + lineage
# ══════════════════════════════════════════════════════════════════════


async def test_related_returns_entities_links_one_layer_and_same_entity_facts(backend):
    old_id = await _add(backend, predicate="deploy_target", obj="旧说法", entities=("Deploy",))
    new_id = await _add(backend, predicate="deploy_target", obj="新说法", entities=("Deploy",))
    other_id = await _add(backend, predicate="deploy_owner", obj="平台组", entities=("Deploy",))
    await backend.add_memory_link(new_id, old_id, "supersedes")
    # 第二层：other → new（related 不递归展开）
    third_id = await _add(backend, predicate="third", obj="第三层", entities=("Platform",))
    await backend.add_memory_link(third_id, new_id, "relates_to")
    await backend.archive(old_id)

    out = await _call(_tool(backend), action="related", fact_id=new_id)
    assert f"fact_store · action=related" in out and f"fact_id={new_id}" in out
    assert "entities: Deploy" in out
    assert f"--supersedes--> parent id={old_id}（status=archived" in out
    assert f"child id={third_id}（status=active" in out
    assert "--relates_to--> fact" in out
    # 同实体其他 facts 只列可见 active 行：含 other，不含自身 / 已归档 old / 第二层 third
    same_block = out.split("同实体其他 facts")[1]
    assert f"id={other_id}" in same_block
    assert f"id={old_id}" not in same_block
    assert f"id={third_id}" not in same_block
    assert "只展开 1 层" in out

    # 别的 profile 的 fact_id 不可见
    foreign_id = await _add(backend, predicate="foreign", obj="B 的事实", agent=AGENT_B)
    refused = await _call(_tool(backend), action="related", fact_id=foreign_id)
    assert "❌" in refused and "不在可见范围" in refused
    # 非法 fact_id
    for bad in (0, -1, "abc", True, None):
        out_bad = await _call(_tool(backend), action="related", fact_id=bad)
        assert out_bad.startswith("[fact_store]") and "fact_id" in out_bad, (bad, out_bad)


async def test_history_returns_current_row_archive_copy_and_lineage(backend):
    old_id = await _add(backend, predicate="deploy_target", obj="旧说法", entities=("Deploy",))
    new_id = await _add(backend, predicate="deploy_target", obj="新说法", entities=("Deploy",))
    await backend.add_memory_link(new_id, old_id, "supersedes")
    await backend.archive(old_id)

    # 行仍在 memories（status=archived）⇒ CURRENT 行 + lineage
    out = await _call(_tool(backend), action="history", fact_id=old_id)
    assert f"fact_id={old_id}" in out
    assert "CURRENT:" in out
    assert "status: archived" in out
    assert "superseded_by: -" in out
    assert "LINEAGE" in out and f"child id={new_id}（status=active" in out
    assert "--supersedes--> fact" in out
    assert "ARCHIVE COPIES" in out and ": 0 条" in out
    assert "v1 不提供字段级 diff" in out

    # 归档到外存（memory_archive 归档副本，memories 行被移走）⇒ 只剩归档副本也能查
    await backend.archive_to_external(old_id, "capacity_overflow")
    arch = _raw(
        str(backend.db_path),
        "SELECT id, original_id, archived_reason FROM memory_archive WHERE original_id = ?",
        (old_id,),
    )
    assert len(arch) == 1
    out2 = await _call(_tool(backend), action="history", fact_id=old_id)
    assert "仅存在于 memory_archive 归档副本" in out2
    assert f"archive id={arch[0]['id']}" in out2
    assert "reason=capacity_overflow" in out2
    assert "original_id" in out2
    assert f"child id={new_id}（status=active" in out2
    assert "--supersedes--> fact" in out2

    # 只显示本 profile 的归档副本（别的 profile 的 fact 不可见）
    foreign_id = await _add(backend, predicate="foreign", obj="B 的事实", agent=AGENT_B)
    with sqlite3.connect(str(backend.db_path)) as conn:
        conn.execute(
            "INSERT INTO memory_archive"
            " (original_id, scope, agent_profile, category, predicate, object,"
            "  confidence, source, evidence_count, tier, archived_reason, is_shared)"
            " VALUES (?, 'agent', ?, 'fact', 'foreign', 'B 的事实', 0.8, 'observed', 1,"
            " 'long_term', 'capacity_overflow', 0)",
            (foreign_id, AGENT_B),
        )
        conn.commit()
    out_a = await _call(_tool(backend, AGENT_A), action="history", fact_id=foreign_id)
    assert "❌" in out_a, "别的 profile 的 fact 不可见"


# ══════════════════════════════════════════════════════════════════════
# ⑤ entities 列表
# ══════════════════════════════════════════════════════════════════════


async def test_entities_lists_profile_entities_with_counts(backend):
    await _add(backend, predicate="p1", obj="o1", entities=("Deploy",))
    await _add(backend, predicate="p2", obj="o2", entities=("Deploy", "K8s"))
    with sqlite3.connect(str(backend.db_path)) as conn:
        eid = conn.execute(
            "SELECT entity_id FROM memory_entities WHERE agent_profile = ? AND norm_name = ?",
            (AGENT_A, "deploy"),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO memory_entity_aliases (entity_id, alias, norm_alias, agent_profile)"
            " VALUES (?, '部署', '部署', ?)", (eid, AGENT_A),
        )
        conn.commit()
    await _add(backend, predicate="p3", obj="o3", entities=("Deploy",), agent=AGENT_B)

    out = await _call(_tool(backend), action="entities")
    assert "命中 2 条" in out and "本 profile 共 2 个实体" in out
    assert "Deploy · facts 2 · aliases 1（部署）" in out
    assert "K8s · facts 1" in out
    assert "p3" not in out
    # entities 不计别的 profile 的 fact
    assert "facts 1" in [line for line in out.splitlines() if "K8s" in line][0]

    limited = await _call(_tool(backend), action="entities", limit=1)
    assert "另有 1 条未列出" in limited
    assert "limit 越界" in await _call(
        _tool(backend), action="entities", limit=ENTITIES_MAX_LIMIT + 1,
    )


# ══════════════════════════════════════════════════════════════════════
# ⑥ feedback：只改 trust + 追加行
# ══════════════════════════════════════════════════════════════════════


async def test_feedback_only_updates_trust_and_appends_row(backend):
    fid = await _add(
        backend, predicate="deploy_target", obj="staging 走 k8s",
        confidence=0.8, evidence_count=3, trust_score=0.5,
    )
    db_path = str(backend.db_path)
    before = dict(_raw(db_path, "SELECT * FROM memories WHERE id = ?", (fid,))[0])

    out = await _call(
        _tool(backend), action="feedback", fact_id=fid, helpful=True, reason=" 很有用 ",
    )
    assert "✅" in out and "helpful=true" in out and "0.50 → 0.60" in out

    after = dict(_raw(db_path, "SELECT * FROM memories WHERE id = ?", (fid,))[0])
    assert after["trust_score"] == pytest.approx(0.6)
    for column in (
        "predicate", "object", "confidence", "evidence_count", "status",
        "updated_at", "keywords", "agent_profile", "tier", "category",
    ):
        assert after[column] == before[column], column

    rows = _raw(db_path, "SELECT * FROM memory_feedback WHERE memory_id = ?", (fid,))
    assert len(rows) == 1
    assert rows[0]["actor_profile"] == AGENT_A
    assert rows[0]["actor_kind"] == "agent"
    assert rows[0]["helpful"] == 1
    assert rows[0]["reason"] == "很有用"

    down = await _call(_tool(backend), action="feedback", fact_id=fid, helpful=False)
    assert "helpful=false" in down and "0.60 → 0.50" in down
    assert len(_raw(db_path, "SELECT * FROM memory_feedback WHERE memory_id = ?", (fid,))) == 2


async def test_feedback_clamps_to_zero_and_one(backend):
    high = await _add(backend, predicate="hi", obj="hi", trust_score=0.95)
    low = await _add(backend, predicate="lo", obj="lo", trust_score=0.05)
    tool = _tool(backend)
    out_hi = await _call(tool, action="feedback", fact_id=high, helpful=True)
    assert "0.95 → 1.00" in out_hi
    out_low = await _call(tool, action="feedback", fact_id=low, helpful=False)
    assert "0.05 → 0.00" in out_low
    rows = _raw(str(backend.db_path), "SELECT id, trust_score FROM memories WHERE id IN (?, ?)", (high, low))
    scores = {int(r["id"]): float(r["trust_score"]) for r in rows}
    assert scores[high] == 1.0 and scores[low] == 0.0


async def test_feedback_rejects_bad_input_and_foreign_or_shared_rows(backend):
    fid = await _add(backend, predicate="mine", obj="我的事实")
    archived_id = await _add(backend, predicate="gone", obj="归档", archived=True)
    shared_id = await _add(backend, predicate="shared", obj="共享", agent=AGENT_B, is_shared=True)
    other_id = await _add(backend, predicate="other", obj="B 的", agent=AGENT_B)
    signal_id = await _add(backend, predicate="sig", obj="信号", category="signal")
    db_path = str(backend.db_path)
    before = _snapshot(db_path)

    tool = _tool(backend)
    bad_bool = await _call(tool, action="feedback", fact_id=fid, helpful="yes")
    assert bad_bool.startswith("[fact_store]") and "helpful" in bad_bool
    missing_bool = await _call(tool, action="feedback", fact_id=fid)
    assert "helpful" in missing_bool
    too_long = await _call(
        tool, action="feedback", fact_id=fid, helpful=True, reason="x" * 501,
    )
    assert "reason 过长" in too_long
    for target in (archived_id, shared_id, other_id, signal_id, 99999):
        refused = await _call(tool, action="feedback", fact_id=target, helpful=True)
        assert "❌" in refused and "不可反馈" in refused, (target, refused)
        assert _raw(db_path, "SELECT 1 FROM memory_feedback WHERE memory_id = ?", (target,)) == []

    after = _snapshot(db_path)
    assert after == before, "被拒的 feedback 不得写任何表"


# ══════════════════════════════════════════════════════════════════════
# ⑦ keywords：立即生效 / 可删除 / 受上限约束
# ══════════════════════════════════════════════════════════════════════


async def test_keywords_add_is_immediate_searchable_and_removable(backend):
    fid = await _add(backend, predicate="deploy_target", obj="staging 走 k8s")
    tool = _tool(backend)
    # 补写前 keywords 为空 → search 输出显示空（"-"）
    before = await _call(tool, action="search", query="k8s")
    assert "keywords: -" in before

    out = await _call(tool, action="keywords", fact_id=fid, add=["预发", "蓝绿"])
    assert "✅ keywords 已更新" in out and "最终: 预发、蓝绿" in out
    assert "added: 预发、蓝绿" in out
    row = _raw(str(backend.db_path), "SELECT keywords FROM memories WHERE id = ?", (fid,))[0]
    assert row["keywords"] == "预发 蓝绿"
    cands = await backend.list_keyword_candidates(fid)
    assert {c["term"]: c for c in cands}["预发"]["source"] == "explicit"
    assert all(c["promoted"] for c in cands)

    # 立刻可检索（FTS 命中 keywords 列）
    hit = await _call(tool, action="search", query="蓝绿")
    assert f"id={fid}" in hit and "keywords: 预发、蓝绿" in hit

    # 删除：立即生效；候选行保留但 promoted=0
    removed = await _call(tool, action="keywords", fact_id=fid, remove=["蓝绿"])
    assert "removed: 蓝绿" in removed and "最终: 预发" in removed
    row = _raw(str(backend.db_path), "SELECT keywords FROM memories WHERE id = ?", (fid,))[0]
    assert row["keywords"] == "预发"
    cand = {c["term"]: c for c in await backend.list_keyword_candidates(fid)}["蓝绿"]
    assert cand["promoted"] is False and cand["source"] == "explicit"
    gone = await _call(tool, action="search", query="蓝绿")
    assert f"id={fid}" not in gone


async def test_keywords_validation_and_ownership(backend):
    fid = await _add(backend, predicate="mine", obj="我的")
    other_id = await _add(backend, predicate="other", obj="B 的", agent=AGENT_B)
    archived_id = await _add(backend, predicate="gone", obj="归档", archived=True)
    shared_id = await _add(backend, predicate="shared", obj="共享", agent=AGENT_B, is_shared=True)
    db_path = str(backend.db_path)
    before = _snapshot(db_path)

    tool = _tool(backend)
    assert "至少一项" in await _call(tool, action="keywords", fact_id=fid)
    assert "至少一项" in await _call(tool, action="keywords", fact_id=fid, add=[], remove=[])
    bad = await _call(tool, action="keywords", fact_id=fid, add=["has space"])
    assert bad.startswith("[fact_store]") and "非法" in bad
    too_many = await _call(
        tool, action="keywords", fact_id=fid, add=[f"k{i}" for i in range(13)],
    )
    assert "最多 12" in too_many
    for target in (other_id, archived_id, shared_id, 9999):
        refused = await _call(tool, action="keywords", fact_id=target, add=["x"])
        assert "❌" in refused and "可写范围" in refused, (target, refused)

    after = _snapshot(db_path)
    assert after == before, "被拒 / 非法的 keywords 不得写任何表"

    # 超上限：已有 12 个时再 add 进 rejected，不静默丢
    await _call(tool, action="keywords", fact_id=fid, add=[f"k{i}" for i in range(12)])
    overflow = await _call(tool, action="keywords", fact_id=fid, add=["extra"])
    assert "rejected: extra" in overflow


# ══════════════════════════════════════════════════════════════════════
# ⑧ add / update / forget：委托 remember（同一写路径）
# ══════════════════════════════════════════════════════════════════════


def _compare_row_shape(db_path: str, predicate: str, agent: str) -> dict:
    rows = _raw(
        db_path,
        "SELECT * FROM memories WHERE predicate = ? AND agent_profile = ?",
        (predicate, agent),
    )
    assert len(rows) == 1, rows
    row = dict(rows[0])
    for drop in ("id", "agent_profile", "created_at", "updated_at", "last_accessed"):
        row.pop(drop, None)
    return row


async def test_add_matches_remember_row_shape(backend):
    """fact_store(add) 与 remember(add) 写出的行逐列一致（除 id / 时间戳 / profile）."""
    db_path = str(backend.db_path)
    fs_tool = _tool(backend, AGENT_A)
    remember_handler = create_remember_tool(lambda: backend, AGENT_B)["handler"]

    out_fs = await _call(
        fs_tool, action="add", predicate="deploy_target", content="staging 走 k8s",
        confidence=0.7, entities=["Deploy"], keywords=["预发"], expires_at="2099-01-01T00:00:00+08:00",
    )
    assert out_fs.startswith("[fact_store→remember]") and "已新增" in out_fs
    out_rm = await remember_handler(
        "add", "deploy_target", "staging 走 k8s", confidence=0.7,
        entities=["Deploy"], keywords=["预发"], expires_at="2099-01-01T00:00:00+08:00",
    )
    assert out_rm.startswith("[remember] ✅")

    row_fs = _compare_row_shape(db_path, "deploy_target", AGENT_A)
    row_rm = _compare_row_shape(db_path, "deploy_target", AGENT_B)
    assert row_fs == row_rm, (row_fs, row_rm)

    # 实体与关键词走的是同一写层
    assert _raw(
        db_path,
        "SELECT 1 FROM memory_entity_links l JOIN memory_entities e ON e.entity_id = l.entity_id"
        " WHERE e.agent_profile = ?", (AGENT_A,),
    )
    assert _raw(db_path, "SELECT 1 FROM memory_keyword_candidates WHERE source = 'explicit'")


async def test_update_replaces_same_predicate_and_writes_supersedes_edge(backend):
    db_path = str(backend.db_path)
    tool = _tool(backend)
    created = await _call(
        tool, action="add", predicate="deploy_target", content="旧说法",
    )
    old_id = _ids(created)[0] if _ids(created) else int(
        _raw(db_path, "SELECT id FROM memories WHERE predicate = 'deploy_target'")[0]["id"]
    )
    assert old_id > 0

    updated = await _call(
        tool, action="update", predicate="deploy_target", content="新说法",
    )
    assert "[fact_store→remember]" in updated and "已替换" in updated
    rows = _raw(db_path, "SELECT * FROM memories WHERE predicate = 'deploy_target' ORDER BY id")
    assert [(int(r["id"]), r["status"], r["object"]) for r in rows] == [
        (old_id, "archived", "旧说法"),
        (int(rows[1]["id"]), "active", "新说法"),
    ]
    links = _raw(
        db_path,
        "SELECT child_id, parent_id, relation FROM memory_links WHERE relation = 'supersedes'",
    )
    assert [(int(l["child_id"]), int(l["parent_id"])) for l in links] == [
        (int(rows[1]["id"]), old_id),
    ]

    # 用 fact_id 反查 predicate 的 update（不带 predicate）
    by_id = await _call(tool, action="update", fact_id=int(rows[1]["id"]), content="更新后的说法")
    assert "已替换" in by_id
    rows2 = _raw(db_path, "SELECT * FROM memories WHERE predicate = 'deploy_target' ORDER BY id")
    assert rows2[-1]["status"] == "active" and rows2[-1]["object"] == "更新后的说法"
    assert [r["status"] for r in rows2] == ["archived", "archived", "active"]


async def test_forget_archives_like_remember_without_reparenting(backend):
    db_path = str(backend.db_path)
    tool = _tool(backend)
    # 本 profile 的 agent / user 两种 scope 都会被归档（与 remember forget 同语义）
    id_agent = await _add(backend, predicate="deploy_target", obj="agent 条")
    id_user = await _add(
        backend, predicate="Deploy_Target", obj="user 条", scope="user",
    )
    other_id = await _add(backend, predicate="deploy_target", obj="B 的", agent=AGENT_B)

    out = await _call(tool, action="forget", predicate=" deploy_target ")
    assert "[fact_store→remember]" in out and "已归档 2 条" in out
    rows = _raw(db_path, "SELECT id, status FROM memories WHERE id IN (?, ?, ?) ORDER BY id",
                (id_agent, id_user, other_id))
    status = {int(r["id"]): r["status"] for r in rows}
    assert status[id_agent] == "archived" and status[id_user] == "archived"
    assert status[other_id] == "active", "别的 profile 不能被归档"

    again = await _call(tool, action="forget", predicate="deploy_target")
    assert "已归档 0 条" in again, "幂等"

    # forgot 不物理删除：行仍在库里
    assert len(_raw(db_path, "SELECT 1 FROM memories WHERE id = ?", (id_agent,))) == 1

    # fact_id 反查 predicate 的 forget
    keep_id = await _add(backend, predicate="another_key", obj="另一条")
    by_id = await _call(tool, action="forget", fact_id=keep_id)
    assert "已归档 1 条" in by_id
    assert _raw(db_path, "SELECT status FROM memories WHERE id = ?", (keep_id,))[0]["status"] == "archived"


async def test_add_invalid_args_rejected_without_writing(backend):
    db_path = str(backend.db_path)
    tool = _tool(backend)
    before = _snapshot(db_path)
    bad_conf = await _call(
        tool, action="add", predicate="p", content="c", confidence=1.5,
    )
    assert "confidence 越界" in bad_conf
    bad_exp = await _call(
        tool, action="add", predicate="p", content="c", expires_at="2000-01-01T00:00:00",
    )
    assert "expires_at 非法" in bad_exp
    no_content = await _call(tool, action="add", predicate="p")
    assert "content 不能为空" in no_content
    no_pred = await _call(tool, action="forget")
    assert "predicate 不能为空" in no_pred
    unknown = await _call(tool, action="explode")
    assert "无效 action" in unknown and "search" in unknown
    assert _snapshot(db_path) == before


async def test_backend_not_wired_is_reported():
    tool = create_fact_store_tool(lambda: None, AGENT_A)
    for action in ("search", "probe", "related", "history", "entities", "feedback", "add"):
        out = await tool["handler"](action=action)
        assert "后端不可用" in out, (action, out)


async def test_related_limit_is_bounded(backend):
    fid = await _add(backend, predicate="main", obj="主体", entities=("Hub",))
    for i in range(4):
        await _add(backend, predicate=f"n{i}", obj=f"邻居 {i}", entities=("Hub",))
    tool = _tool(backend)
    out = await _call(tool, action="related", fact_id=fid, limit=2)
    same_block = out.split("同实体其他 facts")[1]
    assert "另有 2 条未列出" in same_block or "另有 2 条未列出" in out
    assert "limit 越界" in await _call(
        tool, action="related", fact_id=fid, limit=RELATED_MAX_LIMIT + 1,
    )
    assert "limit 必须是整数" in await _call(
        tool, action="related", fact_id=fid, limit="abc",
    )
