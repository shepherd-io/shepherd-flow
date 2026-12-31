"""0.9.0 M6 · memory compaction（#538-a）测试。

覆盖（验收 §6）：
- 关闭时行为与 0.8.3 一致（默认 ``memory.compaction.enabled=false``）；
- 开启后生成 / 幂等更新 / 成员变化原地更新（不重复堆叠）；
- 不覆盖 gate 写入行、pattern 不参与下一轮 compaction；
- 阈值（min_observations / 不同 object）与窗口（window_days）；
- profile / scope 隔离；源行不删除、``derived_from`` 边（pattern → 源观测）；
- 失败只 warning（进 ``compaction_errors``，不进 ``errors``，不影响其余 curator 步骤）；
- 配置键默认值 / 非法值回落；``MemoryGate(pattern_threshold=…)`` 假旋钮已移除。
"""

from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime, timedelta

import pytest
import yaml

from shepherd import config_loader
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.cron.scheduler import CronScheduler
from shepherd.memory import compaction as compaction_mod
from shepherd.memory.compaction import (
    CompactionResult,
    compact_patterns,
    predicate_root,
    render_pattern_object,
)
from shepherd.memory.curator import CuratorReport, MemoryCurator
from shepherd.memory.gate import MemoryGate
from shepherd.memory_backend import ImprintBackend, MemoryRecord

FMT = "%Y-%m-%d %H:%M:%S"


def _ago(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime(FMT)  # noqa: DTZ005


def _write_shared(home, payload: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "shared.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """隔离的 SHEPHERD_HOME（shared.yaml 从零开始）。"""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(h))
    return h


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "memory.db")


@pytest.fixture
def backend(db_path):
    return ImprintBackend(db_path=db_path)


@pytest.fixture
def curator(backend, db_path):
    return MemoryCurator(backend, db_path=db_path)


def _enable_compaction(home, **extra) -> None:
    keys = {"enabled": True}
    keys.update(extra)
    _write_shared(home, {"memory": {"compaction": keys}})


async def _seed_obs(
    backend: ImprintBackend,
    *,
    predicate: str = "deploy.step",
    obj: str = "ok",
    profile: str = "agent-a",
    scope: str = "user",
    user_id: str | None = "ou_c",
    category: str = "fact",
    tier: str = "short_term",
    confidence: float = 0.7,
    trust: float = 0.5,
    keywords: str = "",
    source: str = "stated",
    age_days: int = 0,
) -> int:
    """写一条观测并把 created_at / updated_at 回拨到 age_days 天前。"""
    rec = MemoryRecord(
        scope=scope,
        user_id=user_id if scope == "user" else None,
        agent_profile=profile,
        category=category,
        predicate=predicate,
        object=obj,
        confidence=confidence,
        source=source,
        evidence_count=1,
        tier=tier,
        keywords=keywords,
        trust_score=trust,
    )
    rid = await backend.store(rec)
    ts = _ago(age_days)
    conn = sqlite3.connect(backend.db_path)
    try:
        conn.execute(
            "UPDATE memories SET created_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, rid),
        )
        conn.commit()
    finally:
        conn.close()
    return rid


def _rows(backend: ImprintBackend, sql: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(backend.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _patterns(backend: ImprintBackend) -> list[dict]:
    return _rows(
        backend,
        "SELECT * FROM memories WHERE source = 'curator' AND category = 'pattern' "
        "ORDER BY id",
    )


async def _seed_cluster(
    backend: ImprintBackend,
    *,
    prefix: str = "deploy",
    objs: tuple[str, ...] = ("ok", "retry", "fail"),
    **kw,
) -> list[int]:
    """三条不同 object 的 ``<prefix>.*`` 观测（默认 confidence 0.7 / 0.8 / 0.9）。"""
    ids = []
    for i, obj in enumerate(objs):
        ids.append(
            await _seed_obs(
                backend,
                predicate=f"{prefix}.step{i}",
                obj=obj,
                confidence=[0.7, 0.8, 0.9][i % 3],
                **kw,
            )
        )
    return ids


# ═══════════════════════════════════════════════
# 纯函数：根段 / 渲染
# ═══════════════════════════════════════════════


class TestHelpers:

    def test_predicate_root_first_segment(self):
        assert predicate_root("deploy.step.retry") == "deploy"
        assert predicate_root("single") == "single"
        assert predicate_root("") == ""

    def test_predicate_root_normalises_case_and_whitespace(self):
        assert predicate_root("Deploy.api") == "deploy"
        assert predicate_root("  Deploy .api") == "deploy"
        assert predicate_root("   ") == ""

    def test_render_marks_observation_count_and_joins(self):
        text = render_pattern_object(["b", "a", "c"], 4)
        assert text == "归纳 · 4 条观测：b；a；c"

    def test_render_collapses_whitespace(self):
        assert render_pattern_object(["a  b\n c"], 3) == "归纳 · 3 条观测：a b c"

    def test_render_caps_top_k(self):
        objs = [f"o{i}" for i in range(9)]
        text = render_pattern_object(objs, 9, top_k=3)
        assert text == "归纳 · 9 条观测：o0；o1；o2"

    def test_render_never_exceeds_max_chars(self):
        objs = ["x" * 400, "y" * 400, "z" * 400]
        text = render_pattern_object(objs, 3)
        assert len(text) <= 500
        assert text.startswith("归纳 · 3 条观测：")
        assert text.endswith("…")

    def test_render_empty_objects_falls_back(self):
        text = render_pattern_object([], 3)
        assert len(text) <= 500 and "3 条观测" in text


# ═══════════════════════════════════════════════
# 配置键 / 假旋钮
# ═══════════════════════════════════════════════


class TestConfig:

    def test_defaults_are_registered_and_greyed_out(self, home):
        block = config_loader.DEFAULT_CONFIG["memory"]["compaction"]
        assert block == {"enabled": False, "min_observations": 3, "window_days": 28}
        assert config_loader.load_feature_flag("memory.compaction.enabled") is False
        assert config_loader.load_config_value("memory.compaction.min_observations") == 3
        assert config_loader.load_config_value("memory.compaction.window_days") == 28

    def test_schema_declares_three_keys(self):
        for key in (
            "memory.compaction.enabled",
            "memory.compaction.min_observations",
            "memory.compaction.window_days",
        ):
            assert key in CONFIG_SCHEMA
        assert "bool" in CONFIG_SCHEMA["memory.compaction.enabled"].types
        assert CONFIG_SCHEMA["memory.compaction.min_observations"].min == 2
        assert CONFIG_SCHEMA["memory.compaction.window_days"].min == 1

    def test_memory_gate_pattern_threshold_fake_knob_removed(self):
        params = inspect.signature(MemoryGate.__init__).parameters
        assert "pattern_threshold" not in params
        gate = MemoryGate(object(), backend=object())  # type: ignore[arg-type]
        assert not hasattr(gate, "pattern_threshold")
        with pytest.raises(TypeError):
            MemoryGate(object(), backend=object(), pattern_threshold=3)  # type: ignore[call-arg]


# ═══════════════════════════════════════════════
# 关闭（灰度）与开启
# ═══════════════════════════════════════════════


class TestDisabled:

    async def test_disabled_is_identical_to_083(self, home, backend, curator):
        """开关关（默认）：不写 pattern、不写边、计数为零、其它步骤照常。"""
        ids = await _seed_cluster(backend)
        old = await _seed_obs(backend, predicate="older.fact", obj="v", age_days=8)

        report = await curator.run_weekly()

        assert report.errors == []
        assert report.compaction_errors == []
        assert report.compaction_created == 0
        assert report.compaction_updated == 0
        assert report.compaction_skipped == 0
        assert _patterns(backend) == []
        assert _rows(backend, "SELECT * FROM memory_links") == []
        # 其它阶段不受影响
        assert report.short_to_decay == 1
        promoted = _rows(backend, "SELECT tier FROM memories WHERE id = ?", (old,))
        assert promoted[0]["tier"] == "decay"
        # 源行原样保留
        marks = ",".join("?" for _ in ids)
        assert len(_rows(backend, f"SELECT id FROM memories WHERE id IN ({marks})", tuple(ids))) == 3


class TestEnabled:

    async def test_creates_pattern_row(self, home, backend, curator):
        _enable_compaction(home)
        ids = [
            await _seed_obs(backend, predicate="deploy.step", obj="b", confidence=0.7,
                            trust=0.5, keywords="deploy prod"),
            await _seed_obs(backend, predicate="deploy.retry", obj="b", confidence=0.8,
                            trust=0.6, keywords="deploy canary"),
            await _seed_obs(backend, predicate="deploy.rollback", obj="a", confidence=0.9,
                            trust=0.7, keywords="prod region"),
            await _seed_obs(backend, predicate="deploy.step.extra", obj="c", confidence=0.6,
                            trust=0.8, keywords="region deploy"),
        ]

        report = await curator.run_weekly()

        assert report.errors == []
        assert report.compaction_errors == []
        assert report.compaction_created == 1
        assert report.compaction_updated == 0
        assert report.compaction_skipped == 0

        pats = _patterns(backend)
        assert len(pats) == 1
        p = pats[0]
        assert p["agent_profile"] == "agent-a"
        assert p["scope"] == "user"
        assert p["user_id"] == "ou_c"
        assert p["tier"] == "long_term"
        assert p["category"] == "pattern"
        assert p["source"] == "curator"
        assert p["predicate"] == "pattern.deploy"
        assert p["status"] == "active"
        # 频次降序：b×2 在前，再按首次出现 a → c
        assert p["object"] == "归纳 · 4 条观测：b；a；c"
        assert p["confidence"] == pytest.approx(0.75)
        assert p["trust_score"] == pytest.approx(0.65)
        assert p["evidence_count"] == 4
        assert p["keywords"] == "deploy prod canary region"
        assert p["is_shared"] == 0 and p["expires_at"] is None

        # 源行不删
        marks = ",".join("?" for _ in ids)
        alive = _rows(backend, f"SELECT id, status FROM memories WHERE id IN ({marks})", tuple(ids))
        assert len(alive) == 4 and all(r["status"] == "active" for r in alive)

        # derived_from 边：pattern → 全部源观测
        edges = _rows(
            backend,
            "SELECT parent_id FROM memory_links WHERE child_id = ? AND relation = 'derived_from' "
            "ORDER BY parent_id",
            (p["id"],),
        )
        assert [e["parent_id"] for e in edges] == sorted(ids)
        assert _rows(backend, "SELECT relation FROM memory_links WHERE relation <> 'derived_from'") == []

    async def test_rerun_is_idempotent(self, home, backend, curator):
        _enable_compaction(home)
        await _seed_cluster(backend)

        first = await curator.run_weekly()
        assert first.compaction_created == 1
        pat = _patterns(backend)[0]

        second = await curator.run_weekly()
        assert second.compaction_created == 0
        assert second.compaction_updated == 0
        assert second.compaction_skipped == 1
        pats = _patterns(backend)
        assert len(pats) == 1
        assert pats[0]["id"] == pat["id"]
        assert pats[0]["object"] == pat["object"]
        assert pats[0]["evidence_count"] == pat["evidence_count"]
        assert pats[0]["updated_at"] == pat["updated_at"]

    async def test_changed_cluster_updates_in_place(self, home, backend, curator):
        _enable_compaction(home)
        ids = await _seed_cluster(backend)
        await curator.run_weekly()
        pat = _patterns(backend)[0]

        new_id = await _seed_obs(backend, predicate="deploy.more", obj="d", confidence=0.9)
        report = await curator.run_weekly()

        assert report.compaction_created == 0
        assert report.compaction_updated == 1
        pats = _patterns(backend)
        assert len(pats) == 1 and pats[0]["id"] == pat["id"]
        assert pats[0]["evidence_count"] == 4
        assert pats[0]["object"] == "归纳 · 4 条观测：ok；retry；fail；d"
        edges = _rows(
            backend,
            "SELECT parent_id FROM memory_links WHERE child_id = ? AND relation = 'derived_from'",
            (pat["id"],),
        )
        assert sorted(e["parent_id"] for e in edges) == sorted(ids + [new_id])

    async def test_edits_do_not_create_duplicate_rows(self, home, backend, curator):
        _enable_compaction(home)
        await _seed_cluster(backend)
        await curator.run_weekly()
        for _ in range(3):
            await curator.run_weekly()
        assert len(_patterns(backend)) == 1


# ═══════════════════════════════════════════════
# 阈值 / 窗口
# ═══════════════════════════════════════════════


class TestThresholds:

    async def test_below_min_observations_skips(self, home, backend, curator):
        _enable_compaction(home)
        await _seed_obs(backend, obj="a")
        await _seed_obs(backend, obj="b")
        report = await curator.run_weekly()
        assert report.compaction_created == 0
        assert report.compaction_skipped == 1
        assert _patterns(backend) == []

    async def test_same_object_cluster_skips(self, home, backend, curator):
        _enable_compaction(home)
        for _ in range(3):
            await _seed_obs(backend, predicate="deploy.step", obj="same")
        report = await curator.run_weekly()
        assert report.compaction_created == 0
        assert report.compaction_skipped == 1
        assert _patterns(backend) == []

    async def test_min_observations_config_override(self, home, backend, curator):
        _enable_compaction(home, min_observations=2)
        await _seed_obs(backend, obj="a")
        await _seed_obs(backend, obj="b")
        report = await curator.run_weekly()
        assert report.compaction_created == 1
        assert _patterns(backend)[0]["evidence_count"] == 2

    async def test_window_days_excludes_old_observations(self, backend):
        await _seed_obs(backend, obj="a", age_days=1)
        await _seed_obs(backend, obj="b", age_days=2)
        await _seed_obs(backend, obj="c", age_days=40)

        narrow = await compact_patterns(backend.db_path, min_observations=3, window_days=28)
        assert narrow == CompactionResult(created=0, updated=0, skipped=1, errors=[])
        assert _patterns(backend) == []

        wide = await compact_patterns(backend.db_path, min_observations=3, window_days=60)
        assert wide.created == 1
        assert _patterns(backend)[0]["evidence_count"] == 3

    async def test_window_config_override(self, home, backend, curator):
        _enable_compaction(home, window_days=60)
        await _seed_obs(backend, obj="a", age_days=1)
        await _seed_obs(backend, obj="b", age_days=2)
        await _seed_obs(backend, obj="c", age_days=40)
        report = await curator.run_weekly()
        assert report.compaction_created == 1


# ═══════════════════════════════════════════════
# 不覆盖 gate 行 / pattern 不再参与
# ═══════════════════════════════════════════════


class TestGateRows:

    async def test_gate_pattern_row_is_never_overwritten(self, home, backend, curator):
        _enable_compaction(home)
        gate_id = await _seed_obs(
            backend,
            predicate="pattern.deploy",
            obj="gate-owned pattern",
            category="pattern",
            source="stated",
            tier="long_term",
            confidence=0.95,
        )
        await _seed_cluster(backend)

        report = await curator.run_weekly()
        assert report.compaction_created == 1

        gate_row = _rows(backend, "SELECT * FROM memories WHERE id = ?", (gate_id,))[0]
        assert gate_row["object"] == "gate-owned pattern"
        assert gate_row["source"] == "stated"
        assert gate_row["category"] == "pattern"
        assert gate_row["tier"] == "long_term"
        assert gate_row["confidence"] == pytest.approx(0.95)
        assert gate_row["evidence_count"] == 1
        assert gate_row["keywords"] == ""
        pats = _patterns(backend)
        assert len(pats) == 1 and pats[0]["id"] != gate_id
        assert pats[0]["predicate"] == "pattern.deploy"

    async def test_gate_pattern_rows_do_not_count_as_observations(self, home, backend, curator):
        """category='pattern' 的行（含短期的流程 pattern）不进聚类。"""
        _enable_compaction(home)
        await _seed_obs(backend, obj="a")
        await _seed_obs(backend, obj="b")
        await _seed_obs(
            backend, obj="c", category="pattern", source="process_execution", tier="short_term",
        )
        report = await curator.run_weekly()
        assert report.compaction_created == 0
        assert report.compaction_skipped == 1

    async def test_curator_pattern_does_not_feed_next_round(self, home, backend, curator):
        """既有 curator pattern 行不进候选、不被当成第 3 条观测、也不被短簇改写。"""
        _enable_compaction(home)
        await _seed_obs(backend, predicate="deploy.two", obj="x")
        await _seed_obs(backend, predicate="deploy.three", obj="y")
        conn = sqlite3.connect(backend.db_path)
        try:
            conn.execute(
                """INSERT INTO memories
                   (scope, user_id, agent_profile, category, predicate, object,
                    confidence, source, evidence_count, status, tier)
                   VALUES ('user', 'ou_c', 'agent-a', 'pattern', 'pattern.deploy',
                           '归纳 · 9 条观测：old', 0.9, 'curator', 9, 'active', 'long_term')"""
            )
            conn.commit()
        finally:
            conn.close()

        report = await curator.run_weekly()

        assert report.compaction_created == 0
        assert report.compaction_skipped == 1
        pats = _patterns(backend)
        assert len(pats) == 1
        assert pats[0]["evidence_count"] == 9
        assert pats[0]["object"] == "归纳 · 9 条观测：old"
        assert _rows(backend, "SELECT * FROM memory_links") == []

    async def test_signal_rows_are_excluded(self, home, backend, curator):
        _enable_compaction(home)
        await _seed_obs(backend, obj="a")
        await _seed_obs(backend, obj="b")
        await _seed_obs(backend, obj="c", category="signal", source="observed")
        report = await curator.run_weekly()
        assert report.compaction_created == 0


# ═══════════════════════════════════════════════
# 隔离
# ═══════════════════════════════════════════════


class TestIsolation:

    async def test_profile_and_scope_isolation(self, home, backend, curator):
        _enable_compaction(home)
        for obj in ("a", "b", "c"):
            await _seed_obs(backend, obj=obj, profile="agent-a", scope="user")
            await _seed_obs(backend, obj=obj, profile="agent-b", scope="user")
            await _seed_obs(backend, obj=obj, profile="agent-a", scope="agent")

        report = await curator.run_weekly()
        assert report.compaction_created == 3
        pats = _patterns(backend)
        keys = sorted((p["agent_profile"], p["scope"]) for p in pats)
        assert keys == [("agent-a", "agent"), ("agent-a", "user"), ("agent-b", "user")]
        assert all(p["predicate"] == "pattern.deploy" for p in pats)
        # 每条 pattern 的成员都来自同一 profile / scope
        for p in pats:
            member_ids = [
                e["parent_id"] for e in _rows(
                    backend,
                    "SELECT parent_id FROM memory_links WHERE child_id = ?",
                    (p["id"],),
                )
            ]
            marks = ",".join("?" for _ in member_ids)
            members = _rows(
                backend,
                f"SELECT agent_profile, scope FROM memories WHERE id IN ({marks})",
                tuple(member_ids),
            )
            assert {(m["agent_profile"], m["scope"]) for m in members} == {
                (p["agent_profile"], p["scope"])
            }

    async def test_agent_scope_pattern_has_no_user_id(self, home, backend, curator):
        _enable_compaction(home)
        for obj in ("a", "b", "c"):
            await _seed_obs(backend, obj=obj, profile="agent-a", scope="agent")
        await curator.run_weekly()
        pat = _patterns(backend)[0]
        assert pat["scope"] == "agent" and pat["user_id"] is None

    async def test_user_scope_mixed_users_yield_null_user_id(self, home, backend, curator):
        _enable_compaction(home)
        await _seed_obs(backend, obj="a", user_id="ou_1")
        await _seed_obs(backend, obj="b", user_id="ou_2")
        await _seed_obs(backend, obj="c", user_id="ou_1")
        await curator.run_weekly()
        pat = _patterns(backend)[0]
        assert pat["scope"] == "user"
        assert pat["user_id"] is None

    async def test_different_categories_do_not_merge(self, home, backend, curator):
        _enable_compaction(home)
        await _seed_obs(backend, obj="a", category="fact")
        await _seed_obs(backend, obj="b", category="fact")
        await _seed_obs(backend, obj="c", category="lesson")
        report = await curator.run_weekly()
        assert report.compaction_created == 0
        assert report.compaction_skipped == 2


# ═══════════════════════════════════════════════
# 失败只 warning
# ═══════════════════════════════════════════════


class TestFailureIsolation:

    async def test_stage_failure_only_warns(self, home, backend, curator):
        """compaction 整体失败：进 compaction_errors，不进 errors，其它步骤结果照常。"""
        _enable_compaction(home)
        await _seed_cluster(backend)
        old = await _seed_obs(backend, predicate="older.fact", obj="v", age_days=8)
        conn = sqlite3.connect(backend.db_path)
        try:
            conn.execute("DROP TABLE memory_links")
            conn.commit()
        finally:
            conn.close()

        report = await curator.run_weekly()

        assert report.errors == []
        assert len(report.compaction_errors) == 1
        assert "memory_links" in report.compaction_errors[0]
        assert report.compaction_created == 0
        assert report.short_to_decay == 1
        assert _rows(backend, "SELECT tier FROM memories WHERE id = ?", (old,))[0]["tier"] == "decay"

    async def test_single_cluster_failure_does_not_block_others(
        self, home, backend, monkeypatch,
    ):
        await _seed_obs(backend, predicate="bad.one", obj="a")
        await _seed_obs(backend, predicate="bad.two", obj="b")
        await _seed_obs(backend, predicate="bad.three", obj="c")
        await _seed_cluster(backend)  # deploy.*

        real = compaction_mod._apply_cluster

        def flaky(conn, plan, member_ids, now_str):
            if plan["predicate"] == "pattern.bad":
                raise sqlite3.OperationalError("simulated cluster failure")
            return real(conn, plan, member_ids, now_str)

        monkeypatch.setattr(compaction_mod, "_apply_cluster", flaky)

        result = await compact_patterns(backend.db_path, min_observations=3, window_days=28)
        assert result.created == 1
        assert len(result.errors) == 1 and "pattern.bad" in result.errors[0]
        pats = _patterns(backend)
        assert [p["predicate"] for p in pats] == ["pattern.deploy"]


class TestConfigFallback:

    async def test_invalid_int_config_falls_back_to_default(self, home, backend, curator):
        _write_shared(home, {"memory": {"compaction": {
            "enabled": True, "min_observations": "abc", "window_days": 0,
        }}})
        await _seed_cluster(backend)  # 3 条 ⇒ 默认阈值 3 / 28 天仍生成
        report = await curator.run_weekly()

        assert report.compaction_created == 1
        assert report.errors == []
        assert any("min_observations" in e for e in report.compaction_errors)
        assert any("window_days" in e for e in report.compaction_errors)


# ═══════════════════════════════════════════════
# 可观测（scheduler 输出）
# ═══════════════════════════════════════════════


class TestObservability:

    async def test_report_defaults_are_zero(self):
        r = CuratorReport()
        assert (r.compaction_created, r.compaction_updated, r.compaction_skipped) == (0, 0, 0)
        assert r.compaction_errors == []

    async def test_scheduler_output_carries_compaction_counts(self, home, backend, monkeypatch):
        _enable_compaction(home)
        await _seed_cluster(backend)
        monkeypatch.setenv("SHEPHERD_DB_PATH", backend.db_path)

        result = await CronScheduler()._run_curator({})

        assert result["status"] == "ok"
        assert result["compaction_created"] == 1
        assert result["compaction_updated"] == 0
        assert result["compaction_skipped"] == 0
        assert result["compaction_errors"] == []

    async def test_scheduler_output_zero_when_disabled(self, home, backend, monkeypatch):
        await _seed_cluster(backend)
        monkeypatch.setenv("SHEPHERD_DB_PATH", backend.db_path)

        result = await CronScheduler()._run_curator({})

        assert result["status"] == "ok"
        assert (result["compaction_created"], result["compaction_updated"],
                result["compaction_skipped"]) == (0, 0, 0)
        assert _patterns(backend) == []
