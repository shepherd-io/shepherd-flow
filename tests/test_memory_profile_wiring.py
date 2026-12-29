"""用户画像 M1 接线（#537）+ shared 语义真值修正（#535）· User profile wiring tests.

设计：``docs/design/session-and-memory.md`` §4.8；
``docs/design/memory-retrieval-governance.md`` §3.2 / §3.3 / §7.6。
迁移：``076_user_profiles_origin.sql``（carrier-db: memory）。

本文件钉住：

① 迁移 076 + 运行期自愈（``ImprintBackend._init_db``）：列 ``origin`` 存在、默认
   ``'legacy'``、幂等；旧行不被改写。
② ``ProfileBuilder``：只读 ``scope='user'`` + 同 user + 同 profile + 非 signal；事务
   upsert；legacy / manual 行只读；失败（LLM / DB）返回 ``[]`` + ``last_error``（不假成功）。
③ 读路径：``get_profile_injection`` / ``ContextBuilder`` 位置 7 渲染 shared + 当前切面
   （**不需要 LLM**），带 user_id 隔离与 90 天窗口；``GroupAwareInjector._get_shared_profile``
   只读该 user 的 shared 行。
④ ``ProfileCurator``：只升级 / 降级 ``origin='builder'`` 的行；全程 user_id 限定。
⑤ 周调度画像阶段：只处理有变化的 (user_id, agent_profile)；``max_llm_calls`` 上限；
   开关关闭 / 无 LLM ⇒ 跳过；LLM 失败不阻塞记忆整理、不入 ``report.errors``。
⑥ shared 语义（#535）：``mark_shared`` 已删；``is_shared`` 注释不再谎称「≥2 agent」；
   共享长期过滤器未改（``is_shared=1`` + ``tier='long_term'``，signal 行不混入）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd import config_loader
from shepherd.context.builder import ContextBuilder
from shepherd.context.group_aware import GroupAwareInjector
from shepherd.memory.curator import MemoryCurator
from shepherd.memory.profile_builder import ProfileBuilder, ProfileCurator
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.migration_runner import MigrationRunner

REPO = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO / "src" / "shepherd" / "migrations"
MIGRATION_076 = MIGRATIONS_DIR / "076_user_profiles_origin.sql"

UA, UB = "ou_user_a", "ou_user_b"
PA, PB = "agent-a", "agent-b"


# ── helpers ─────────────────────────────────────────────────────────────


class StubLLM:
    """可编程 LLM 桩：记录调用，按脚本回话（值为 Exception 则抛出）。"""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def __call__(self, messages, system=None, tools=None):
        self.calls.append({"messages": messages, "system": system})
        reply = self.replies.pop(0) if self.replies else ""
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def prompt(self) -> str:
        return "\n".join(
            str(m.get("content", "")) for m in (self.calls[-1]["messages"] if self.calls else [])
        )


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _insert_profile(
    db_path: str,
    *,
    user_id: str,
    layer: str,
    trait_key: str,
    trait_value: str,
    agent_profile: str | None = None,
    confidence: float = 0.8,
    origin: str = "builder",
    updated_at: str | None = None,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        if updated_at is None:
            conn.execute(
                """INSERT INTO user_profiles
                   (user_id, layer, agent_profile, trait_key, trait_value, confidence,
                    evidence_ids, origin)
                   VALUES (?, ?, ?, ?, ?, ?, '[]', ?)""",
                (user_id, layer, agent_profile, trait_key, trait_value, confidence, origin),
            )
        else:
            conn.execute(
                """INSERT INTO user_profiles
                   (user_id, layer, agent_profile, trait_key, trait_value, confidence,
                    evidence_ids, origin, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?)""",
                (user_id, layer, agent_profile, trait_key, trait_value, confidence,
                 origin, updated_at),
            )
        conn.commit()
    finally:
        conn.close()


async def _store(backend: ImprintBackend, **kw) -> int:
    kw.setdefault("source", "stated")
    return await backend.store(MemoryRecord(**kw))


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "memory.db")


@pytest.fixture
def backend(db_path) -> ImprintBackend:
    return ImprintBackend(db_path)


# ── ① 迁移 076 + 自愈 ──────────────────────────────────────────────────


def test_migration_076_is_memory_carrier_and_adds_origin(tmp_path):
    """076：carrier-db memory + requires-table user_profiles；老行默认 legacy。"""
    db = str(tmp_path / "memory.db")
    conn = sqlite3.connect(db)
    # 015 基线形态：user_profiles 没有 origin 列
    conn.execute(
        """CREATE TABLE user_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL, layer TEXT NOT NULL, agent_profile TEXT,
            trait_key TEXT NOT NULL, trait_value TEXT NOT NULL,
            confidence REAL DEFAULT 0.5, evidence_ids TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        )"""
    )
    conn.execute(
        "INSERT INTO user_profiles (user_id, layer, agent_profile, trait_key, trait_value) "
        "VALUES (?, 'identity', ?, 'x', 'old-row')",
        (UA, PA),
    )
    conn.commit()
    conn.close()

    runner = MigrationRunner(db, str(MIGRATIONS_DIR))
    pending = [m for m in runner.get_pending_migrations() if m.version == 76]
    assert len(pending) == 1
    mig = pending[0]
    assert MigrationRunner._declared_carrier(mig) == "memory"
    assert "user_profiles" in MigrationRunner._declared_required_tables(mig)
    runner.apply(mig)

    cols = [r[1] for r in _rows(db, "PRAGMA table_info(user_profiles)")]
    assert "origin" in cols
    row = _rows(db, "SELECT origin, trait_value FROM user_profiles")[0]
    assert row["origin"] == "legacy"
    assert row["trait_value"] == "old-row"
    # 账本已记 ⇒ 不再 pending（幂等）
    assert all(m.version != 76 for m in runner.get_pending_migrations())


def test_self_heal_adds_origin_on_existing_db(db_path):
    """生产 memory.db 账本停在 015 ⇒ _init_db 按 PRAGMA 幂等自愈补列。"""
    ImprintBackend(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO user_profiles (user_id, layer, agent_profile, trait_key, trait_value, origin) "
        "VALUES (?, 'shared', NULL, 'technical_level', 'advanced', 'builder')",
        (UA,),
    )
    conn.execute("ALTER TABLE user_profiles DROP COLUMN origin")
    conn.commit()
    conn.close()
    assert "origin" not in [r[1] for r in _rows(db_path, "PRAGMA table_info(user_profiles)")]

    ImprintBackend(db_path)  # 自愈
    assert "origin" in [r[1] for r in _rows(db_path, "PRAGMA table_info(user_profiles)")]
    assert _rows(db_path, "SELECT origin FROM user_profiles")[0]["origin"] == "legacy"
    # 幂等
    ImprintBackend(db_path)
    assert len(_rows(db_path, "SELECT * FROM user_profiles")) == 1


def test_schema_and_self_heal_column_are_identical():
    """迁移 SQL 与自愈 DDL 必须列名 / 默认值逐字一致（两处同改）。"""
    sql = MIGRATION_076.read_text(encoding="utf-8")
    assert "ALTER TABLE user_profiles ADD COLUMN origin TEXT NOT NULL DEFAULT 'legacy';" in sql
    backend_src = (REPO / "src" / "shepherd" / "memory_backend.py").read_text(encoding="utf-8")
    assert (
        '"ADD COLUMN origin TEXT NOT NULL DEFAULT \'legacy\'"' in backend_src
        or "ADD COLUMN origin TEXT NOT NULL DEFAULT 'legacy'" in backend_src
    )


# ── ② ProfileBuilder 读源头 / upsert / 失败语义 ────────────────────────


@pytest.mark.asyncio
async def test_builder_reads_only_same_user_profile_scope(backend, db_path):
    """只读 scope=user + 同 user + 同 profile + 非 signal。"""
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="likes_tea", object="oolong")
    # 干扰项：signal / 同 user 另一 profile / agent 自身记忆 / 别的 user
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="signal", predicate="sig_noise", object="noon")
    await _store(backend, scope="user", user_id=UA, agent_profile=PB,
                 category="fact", predicate="other_profile_mem", object="nope")
    await _store(backend, scope="agent", user_id=None, agent_profile=PA,
                 category="fact", predicate="self_mem", object="nope")
    await _store(backend, scope="user", user_id=UB, agent_profile=PA,
                 category="fact", predicate="other_user_mem", object="nope")

    llm = StubLLM("technical_level | advanced | 0.8 | 1")
    traits = await ProfileBuilder(llm, backend).build_or_update(UA, PA)

    assert traits == ["technical_level"]
    assert len(llm.calls) == 1
    prompt = llm.prompt
    assert "likes_tea" in prompt
    for noise in ("sig_noise", "other_profile_mem", "self_mem", "other_user_mem"):
        assert noise not in prompt

    rows = _rows(db_path, "SELECT * FROM user_profiles WHERE user_id = ?", (UA,))
    assert len(rows) == 1
    assert rows[0]["layer"] == "agent_facet"
    assert rows[0]["origin"] == "builder"


@pytest.mark.asyncio
async def test_builder_upsert_is_idempotent_and_updates(backend, db_path):
    """同 trait 二次写入 → 更新而不是 IntegrityError / 重复行。"""
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="uses_vscode", object="yes")

    llm1 = StubLLM("technical_level | intermediate | 0.6 | 1")
    assert await ProfileBuilder(llm1, backend).build_or_update(UA, PA) == ["technical_level"]

    llm2 = StubLLM("technical_level | advanced | 0.9 | 2")
    assert await ProfileBuilder(llm2, backend).build_or_update(UA, PA) == ["technical_level"]

    rows = _rows(db_path, "SELECT trait_value, confidence, origin FROM user_profiles "
                          "WHERE user_id = ? AND layer = 'agent_facet'", (UA,))
    assert len(rows) == 1
    assert rows[0]["trait_value"] == "advanced"
    assert rows[0]["confidence"] == pytest.approx(0.9)
    assert rows[0]["origin"] == "builder"


@pytest.mark.asyncio
async def test_builder_never_overwrites_legacy_or_manual_rows(backend, db_path):
    """legacy / manual 行只读保留：不覆盖、不改 updated_at、不计入返回。"""
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="p", object="o")
    for origin, value in (("legacy", "old-value"), ("manual", "hand-value")):
        _insert_profile(db_path, user_id=UA, layer="agent_facet", agent_profile=PA,
                        trait_key=("technical_level" if origin == "legacy" else "active_hours"),
                        trait_value=value, origin=origin,
                        updated_at="2026-01-01 00:00:00")

    llm = StubLLM(
        "technical_level | expert | 0.9 | 1\n"
        "active_hours | evening | 0.8 | 1\n"
        "communication_style | direct | 0.7 | 1"
    )
    written = await ProfileBuilder(llm, backend).build_or_update(UA, PA)

    assert written == ["communication_style"]
    rows = {r["trait_key"]: r for r in _rows(
        db_path, "SELECT * FROM user_profiles WHERE user_id = ?", (UA,))}
    assert rows["technical_level"]["trait_value"] == "old-value"
    assert rows["technical_level"]["origin"] == "legacy"
    assert rows["technical_level"]["updated_at"] == "2026-01-01 00:00:00"
    assert rows["active_hours"]["trait_value"] == "hand-value"
    assert rows["active_hours"]["origin"] == "manual"
    assert rows["communication_style"]["trait_value"] == "direct"


@pytest.mark.asyncio
async def test_builder_reports_failure_instead_of_fake_success(backend, db_path):
    """DB 写失败 ⇒ 返回 [] + last_error（不再吞异常还返回 written）。"""
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="p", object="o")
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE user_profiles")
    conn.commit()
    conn.close()

    llm = StubLLM("technical_level | advanced | 0.8 | 1")
    builder = ProfileBuilder(llm, backend)
    assert await builder.build_or_update(UA, PA) == []
    assert builder.last_error and "DB write failed" in builder.last_error


@pytest.mark.asyncio
async def test_builder_llm_failure_and_missing_llm(backend):
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="p", object="o")

    failing = StubLLM(RuntimeError("LLM down"))
    builder = ProfileBuilder(failing, backend)
    assert await builder.build_or_update(UA, PA) == []
    assert builder.last_error and "LLM call failed" in builder.last_error

    no_llm = ProfileBuilder(None, backend)
    assert await no_llm.build_or_update(UA, PA) == []
    assert no_llm.last_error


# ── ③ 读路径：渲染 + 隔离 + 90 天窗口 ─────────────────────────────────


@pytest.mark.asyncio
async def test_profile_injection_renders_shared_and_facet_scoped(backend, db_path):
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="technical_level",
                    trait_value="advanced")
    _insert_profile(db_path, user_id=UA, layer="agent_facet", agent_profile=PA,
                    trait_key="communication_style", trait_value="direct")
    _insert_profile(db_path, user_id=UA, layer="agent_facet", agent_profile=PB,
                    trait_key="active_hours", trait_value="late_night")
    _insert_profile(db_path, user_id=UB, layer="shared", trait_key="technical_level",
                    trait_value="novice")

    block = await ProfileBuilder(None, backend).get_profile_injection(UA, PA)

    assert "用户画像" in block
    assert "technical_level" in block and "advanced" in block          # shared
    assert "communication_style" in block and "direct" in block        # 当前 facet
    assert "active_hours" not in block                                  # 别的 profile 的 facet
    assert "novice" not in block                                        # 别的 user

    block_b = await ProfileBuilder(None, backend).get_profile_injection(UA, PB)
    assert "active_hours" in block_b and "communication_style" not in block_b
    assert "novice" not in block_b


@pytest.mark.asyncio
async def test_profile_injection_90_day_window(backend, db_path):
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="technical_level",
                    trait_value="stale", updated_at="2020-01-01 00:00:00")
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="active_hours",
                    trait_value="morning")
    block = await ProfileBuilder(None, backend).get_profile_injection(UA, PA)
    assert "active_hours" in block
    assert "technical_level" not in block


@pytest.mark.asyncio
async def test_context_builder_renders_profile_without_llm(backend, db_path):
    """读路径不需要 LLM：ContextBuilder(llm=None) 仍渲染画像，且按 user 隔离。"""
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="technical_level",
                    trait_value="advanced")
    _insert_profile(db_path, user_id=UB, layer="shared", trait_key="technical_level",
                    trait_value="novice")

    builder = ContextBuilder(backend, db_path=db_path, skills_dir="", llm_callable=None)
    ctx_a = await builder.build(user_id=UA, agent_profile=PA)
    text_a = "\n".join(ctx_a.system_parts)
    assert "用户画像" in text_a and "advanced" in text_a
    assert "novice" not in text_a

    ctx_b = await builder.build(user_id=UB, agent_profile=PA)
    text_b = "\n".join(ctx_b.system_parts)
    assert "novice" in text_b and "advanced" not in text_b


@pytest.mark.asyncio
async def test_group_aware_shared_profile_user_scoped(backend, db_path):
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="technical_level",
                    trait_value="advanced")
    _insert_profile(db_path, user_id=UB, layer="shared", trait_key="technical_level",
                    trait_value="novice")
    injector = GroupAwareInjector(backend)
    traits_a = await injector._get_shared_profile(UA)
    assert traits_a == [{"trait_key": "technical_level", "trait_value": "advanced"}]
    traits_b = await injector._get_shared_profile(UB)
    assert traits_b[0]["trait_value"] == "novice"


# ── ④ ProfileCurator：只动 builder 行 + user 隔离 ──────────────────────


@pytest.mark.asyncio
async def test_profile_curator_upgrades_builder_facets_only(backend, db_path):
    # 两个 builder 切面 + 一个 legacy 切面（同 trait 不同值）
    _insert_profile(db_path, user_id=UA, layer="agent_facet", agent_profile=PA,
                    trait_key="technical_level", trait_value="advanced")
    _insert_profile(db_path, user_id=UA, layer="agent_facet", agent_profile=PB,
                    trait_key="technical_level", trait_value="advanced")
    _insert_profile(db_path, user_id=UA, layer="agent_facet", agent_profile="agent-legacy",
                    trait_key="technical_level", trait_value="advanced", origin="legacy")
    # 别的 user 的同名 trait 不参与
    _insert_profile(db_path, user_id=UB, layer="agent_facet", agent_profile=PA,
                    trait_key="technical_level", trait_value="advanced")

    result = await ProfileCurator(backend).run(UA)

    assert len(result.upgraded) == 1 and result.upgraded[0]["from_facets"] == 2
    rows = _rows(db_path, "SELECT * FROM user_profiles WHERE user_id = ?", (UA,))
    origins = sorted((r["layer"], r["origin"], r["agent_profile"] or "") for r in rows)
    assert origins == [
        ("agent_facet", "legacy", "agent-legacy"),
        ("shared", "builder", ""),
    ]
    # 别的 user 没被动
    b_rows = _rows(db_path, "SELECT * FROM user_profiles WHERE user_id = ?", (UB,))
    assert len(b_rows) == 1 and b_rows[0]["layer"] == "agent_facet"


@pytest.mark.asyncio
async def test_profile_curator_downgrade_only_touches_builder_shared(backend, db_path):
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="technical_level",
                    trait_value="advanced", origin="builder",
                    updated_at="2020-01-01 00:00:00")
    _insert_profile(db_path, user_id=UA, layer="shared", trait_key="active_hours",
                    trait_value="morning", origin="legacy",
                    updated_at="2020-01-01 00:00:00")

    result = await ProfileCurator(backend).run(UA)

    assert [d["trait_key"] for d in result.downgraded] == ["technical_level"]
    remaining = _rows(db_path, "SELECT trait_key, origin FROM user_profiles WHERE user_id = ?",
                      (UA,))
    assert [(r["trait_key"], r["origin"]) for r in remaining] == [("active_hours", "legacy")]


# ── ⑤ 周调度画像阶段 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_weekly_profile_stage_builds_then_skips_unchanged(backend, db_path, monkeypatch):
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: True)
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 3)

    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="preference", predicate="prefers_language", object="Python")

    llm = StubLLM("technical_level | advanced | 0.8 | 1")
    report1 = await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()

    assert report1.errors == []
    assert report1.profile_calls == 1
    assert report1.profiles_built == 1
    assert report1.profile_errors == []
    assert len(_rows(db_path, "SELECT * FROM user_profiles WHERE user_id = ?", (UA,))) == 1

    # 第二轮：记忆未变（画像行 updated_at >= 记忆 updated_at）⇒ 不调 LLM
    report2 = await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()
    assert report2.profile_calls == 0
    assert report2.profiles_skipped >= 1
    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_weekly_profile_stage_respects_max_llm_calls(backend, db_path, monkeypatch):
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: True)
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 2)

    for i in range(4):
        await _store(backend, scope="user", user_id=UA, agent_profile=f"agent-{i}",
                     category="fact", predicate=f"p{i}", object="o")

    llm = StubLLM(
        "technical_level | advanced | 0.8 | 1",
        "technical_level | advanced | 0.8 | 1",
        "technical_level | advanced | 0.8 | 1",
    )
    report = await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()

    assert report.profile_calls == 2
    assert len(llm.calls) == 2
    assert report.profiles_built == 2
    # 两个 profile 产出同一 trait ⇒ 被 ProfileCurator 合并成一行 shared
    rows = _rows(db_path, "SELECT layer, trait_key FROM user_profiles")
    assert len(rows) == 1 and rows[0]["layer"] == "shared"


@pytest.mark.asyncio
async def test_weekly_profile_stage_skips_when_disabled_or_no_llm(backend, db_path, monkeypatch):
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="p", object="o")

    # 开关关闭
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: False)
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 3)
    llm = StubLLM("technical_level | advanced | 0.8 | 1")
    rep_off = await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()
    assert rep_off.profile_calls == 0 and llm.calls == []

    # 无 LLM callable
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: True)
    rep_none = await MemoryCurator(backend, db_path=db_path, llm_callable=None).run_weekly()
    assert rep_none.profile_calls == 0

    # 上限 0
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 0)
    rep_zero = await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()
    assert rep_zero.profile_calls == 0 and llm.calls == []


@pytest.mark.asyncio
async def test_weekly_profile_stage_failure_does_not_break_curation(backend, db_path, monkeypatch):
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: True)
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 3)

    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="p", object="o")
    failing = StubLLM(RuntimeError("LLM 503"))
    report = await MemoryCurator(backend, db_path=db_path, llm_callable=failing).run_weekly()

    assert report.errors == []                  # 画像失败不进 errors
    assert report.profiles_failed == 1
    assert report.profile_errors and "LLM 503" in report.profile_errors[0]
    assert _rows(db_path, "SELECT * FROM user_profiles") == []


@pytest.mark.asyncio
async def test_weekly_profile_stage_upgrades_consensus_to_shared(backend, db_path, monkeypatch):
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: True)
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 3)

    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="uses", object="python")
    await _store(backend, scope="user", user_id=UA, agent_profile=PB,
                 category="fact", predicate="uses", object="sql")

    llm = StubLLM(
        "technical_level | advanced | 0.8 | 1",
        "technical_level | advanced | 0.8 | 1",
    )
    report = await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()

    assert report.profiles_built == 2
    assert report.profiles_upgraded == 1
    shared = _rows(db_path, "SELECT * FROM user_profiles WHERE layer = 'shared'")
    assert len(shared) == 1
    assert shared[0]["agent_profile"] is None
    assert shared[0]["origin"] == "builder"
    assert _rows(db_path, "SELECT * FROM user_profiles WHERE layer = 'agent_facet'") == []


@pytest.mark.asyncio
async def test_weekly_profile_stage_isolates_users(backend, db_path, monkeypatch):
    monkeypatch.setattr(config_loader, "load_feature_flag", lambda *a, **k: True)
    monkeypatch.setattr(config_loader, "load_config_value", lambda *a, **k: 3)
    await _store(backend, scope="user", user_id=UA, agent_profile=PA,
                 category="fact", predicate="p", object="a")
    await _store(backend, scope="user", user_id=UB, agent_profile=PA,
                 category="fact", predicate="p", object="b")

    llm = StubLLM(
        "technical_level | advanced | 0.8 | 1",
        "technical_level | novice | 0.8 | 1",
    )
    await MemoryCurator(backend, db_path=db_path, llm_callable=llm).run_weekly()

    rows = _rows(db_path, "SELECT user_id, trait_value FROM user_profiles")
    got = {r["user_id"]: r["trait_value"] for r in rows}
    assert got == {UA: "advanced", UB: "novice"}


# ── ⑥ shared 语义（#535 truth 修正）+ 配置默认值 ──────────────────────


def test_mark_shared_helper_removed():
    src = (REPO / "src" / "shepherd" / "memory_backend.py").read_text(encoding="utf-8")
    assert "mark_shared" not in src
    assert not hasattr(ImprintBackend, "mark_shared")


def test_auto_stabilize_and_is_shared_semantics_documented():
    src = (REPO / "src" / "shepherd" / "memory" / "curator.py").read_text(encoding="utf-8")
    assert "至少被 2 个不同 agent 验证过" not in src
    assert "AUTO_PROMOTE_MIN_AGENTS" not in src
    assert "流程来源的共享标记" in MemoryCurator._auto_stabilize.__doc__ or \
        "流程来源的共享标记" in src


@pytest.mark.asyncio
async def test_auto_stabilize_requires_is_shared_flag_not_two_agents(backend, db_path):
    """自动稳定只认 is_shared（流程来源标记）+ 时间/置信度/证据数，不改判据。"""
    conn = sqlite3.connect(db_path)
    old = "2020-01-01 00:00:00"
    for is_shared, predicate in ((1, "proc_shared"), (0, "plain")):
        conn.execute(
            """INSERT INTO memories
               (scope, user_id, agent_profile, category, predicate, object, confidence,
                source, evidence_count, status, tier, decay_started_at, is_shared,
                created_at, updated_at)
               VALUES ('agent', NULL, ?, 'lesson', ?, 'o', 0.99, 'observed', 6, 'active',
                       'decay', ?, ?, ?, ?)""",
            (PA, predicate, old, is_shared, old, old),
        )
    conn.commit()
    conn.close()

    curator = MemoryCurator(backend, db_path=db_path)
    # 直接调 _auto_stabilize：run_weekly 里先跑的 _decay_decay 会把 decay_started_at
    # 重置为 now（既有行为），这里只钉判据本身。
    assert await curator._auto_stabilize() == 1
    rows = {r["predicate"]: r["tier"] for r in _rows(
        db_path, "SELECT predicate, tier FROM memories")}
    assert rows["proc_shared"] == "long_term"
    assert rows["plain"] == "decay"


@pytest.mark.asyncio
async def test_shared_long_term_filter_ignores_signal_rows(backend, db_path):
    """共享长期段只认 tier='long_term' + is_shared=1；layer='shared' 的信号行不混入。"""
    from shepherd.context.injector import MemoryInjector

    await _store(backend, scope="agent", user_id=None, agent_profile=PA,
                 category="fact", predicate="shared_fact", object="visible-in-shared",
                 tier="long_term", is_shared=True)
    # 信号行：layer='shared' 但 tier='short_term' / is_shared=0 ⇒ 不进共享长期段
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO memories
           (scope, user_id, agent_profile, category, predicate, object, confidence, source,
            evidence_count, status, tier, is_shared, layer, signal_type)
           VALUES ('user', ?, ?, 'signal', 'sig_row', '{"k":1}', 0.9, 'observed',
                   1, 'active', 'short_term', 0, 'shared', 'context')""",
        (UA, PB),
    )
    conn.commit()
    conn.close()

    # 过滤器本身不含 layer（层标记是信号行的，不是共享长期的）
    where, _params = MemoryInjector._shared_long_filter(UA)
    assert "layer" not in where

    injector = MemoryInjector(backend)
    shared_long = await injector._retrieve_shared_long(UA)
    assert [m.predicate for m in shared_long] == ["shared_fact"]


def test_config_defaults_registered(tmp_path, monkeypatch):
    """新配置键：默认 enabled=True / max_llm_calls=3，且在 DEFAULT_CONFIG 声明。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    assert config_loader.DEFAULT_CONFIG["memory"]["profile"]["enabled"] is True
    assert config_loader.DEFAULT_CONFIG["memory"]["profile"]["max_llm_calls"] == 3
    assert config_loader.load_feature_flag("memory.profile.enabled") is True
    assert config_loader.load_config_value("memory.profile.max_llm_calls") == 3
