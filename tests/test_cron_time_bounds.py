"""任务级时间上限 ``until`` 与可配置 ``max_runs`` 上限（#521 M1）· Cron time bounds (M1).

Design: docs/design/cron-time-bounds.md §九（T1–T3 / T24–T31）

M1 只做**数据面与校验**（不改调度停止行为 —— 扫除 / 占位守卫 / 收尾是 M2）：

  - ``cron/time_bounds.py``：``normalize_until`` / ``ensure_future`` / ``is_expired``
  - storage 列 ``cron_jobs.until`` / ``base_until``、``cron_grants.previous_until`` /
    ``new_until``、索引 ``idx_cj_until``；``migrations-runtime/038`` 与 ``ensure_schema`` 等价
  - 配置键 ``tools.cron.max_runs_limit``（默认 60）取代模块常量
  - 工具层 ``until`` 参数（create / update）+ 拒绝码 ``until_invalid`` /
    ``until_in_past`` / ``until_raise_denied`` / ``until_clear_denied`` / ``config_invalid``
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd import cli
from shepherd.cron import delivery as D
from shepherd.cron import limits as L
from shepherd.cron import scheduler as S
from shepherd.cron import storage as ST
from shepherd.cron import time_bounds as TB
from shepherd.cron.executor import CRON_CONTEXT_ENV
from shepherd.migration_runner import Migration, MigrationRunner
from shepherd.tools import cron_tool as C

CALLER = "test-owner"
CONTRACT = "* * * * *"
HOME = Path(__file__).resolve().parents[1]
SRC = HOME / "src" / "shepherd"

MIGRATION_038_CANDIDATES = sorted(
    (SRC / "migrations-runtime").glob("*_cron_time_bounds.sql")
)
assert len(MIGRATION_038_CANDIDATES) == 1, MIGRATION_038_CANDIDATES
MIGRATION_038: Path = MIGRATION_038_CANDIDATES[0]

CAP_KEY = "tools.cron.max_runs_limit"


# ── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """每例独立 runtime.db / memory.db + 一个可解析的归属 profile（不碰生产数据）."""
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    _write_profile(tmp_path, {})
    S.ensure_schema()
    yield


def _write_profile(tmp_path: Path, cfg: dict) -> None:
    pdir = tmp_path / "profiles" / CALLER
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text("FAKE_API_KEY=k\n", encoding="utf-8")


def _set_cap(tmp_path: Path, value) -> None:
    """把 ``tools.cron.max_runs_limit`` 写进 profile.yaml（模拟人工改配置）。"""
    _write_profile(
        tmp_path,
        {"deployment": {"home_channel": {"feishu_chat_id": "oc_owner"}},
         "tools": {"cron": {"max_runs_limit": value}}},
    )


async def _call(**kwargs) -> dict:
    return json.loads(await C.handler(**kwargs))


def _jobs() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_jobs").fetchall()]


def _job(job_id: str) -> dict:
    return S.get_job(job_id) or {}


async def _create(max_runs: int = 5, **extra) -> str:
    out = await _call(
        action="create", name="mine", schedule=CONTRACT, job_type="script",
        command="echo hi", max_runs=max_runs, **extra,
    )
    assert out["status"] == "created", out
    return out["job"]["job_id"]


def _columns(db: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _index_names(db: Path) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _ledger_versions(db: Path) -> set[int]:
    conn = sqlite3.connect(str(db))
    try:
        return {int(row[0]) for row in conn.execute("SELECT version FROM schema_version")}
    finally:
        conn.close()


def _apply_migration(db: Path, path: Path, version: int) -> None:
    runner = MigrationRunner(str(db))
    runner.ensure_schema_version_table()
    runner.apply(
        Migration(
            version=version,
            name=path.stem,
            path=str(path),
            description=path.stem,
        )
    )


def _make_legacy_runtime_db(db: Path) -> None:
    """建当前 schema 再把 038 的四列 / 索引拆掉 ⇒ 老形状库（038 之前）."""
    ST.ensure_schema()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                     "VALUES ('job-old', 'old job', '*/5 * * * *', 'script', 'agent-a')")
        conn.execute("DROP INDEX IF EXISTS idx_cj_until")
        for table, col in (
            ("cron_jobs", "until"), ("cron_jobs", "base_until"),
            ("cron_grants", "previous_until"), ("cron_grants", "new_until"),
        ):
            conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{col}"')
        conn.commit()
    finally:
        conn.close()


# ── T1–T3 · 归一化 / 校验（纯函数，无 DB）─────────────────────────────────

class TestNormalizeUntil:

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2027-03-31", "2027-03-31 23:59:59"),          # 只给日期 ⇒ 当天末尾
            ("2027-03-31 18:00", "2027-03-31 18:00:59"),    # 分钟粒度 ⇒ 该分钟末尾
            ("2027-03-31 18:00:00", "2027-03-31 18:00:00"), # 原样
            ("2027-03-31T18:00:00", "2027-03-31 18:00:00"), # T 分隔等价
            ("2027-03-31T18:00", "2027-03-31 18:00:59"),
        ],
    )
    def test_t1_four_legal_shapes(self, raw, expected):
        assert TB.normalize_until(raw) == expected
        assert TB.UNTIL_FMT == "%Y-%m-%d %H:%M:%S"  # 与 storage._TS_FMT 同一口径

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_t1_blank_means_unbounded(self, raw):
        assert TB.normalize_until(raw) is None

    @pytest.mark.parametrize(
        "raw",
        [
            "2026-02-30",                   # 不存在的日期
            "2027-13-01",                   # 13 月
            "2027-03-31 24:00",             # 24 时（hour 越界）
            "2027-03-31 18:60",             # 60 分
            "2027-03-31 18:00:61",          # 61 秒
            "today",                        # 相对词
            "3d",
            "2027-03-31T18:00:00+08:00",    # 时区偏移
            "2027-03-31 18:00:00Z",         # Z 后缀
            "18:00:00",                     # 只有时间
            "2027-03-31 18",                # 只有小时
            "2027/03/31",                   # 斜杠
            "2027-03-31 18:00:00.000",      # 毫秒
        ],
    )
    def test_t2_invalid_shapes_rejected(self, raw):
        with pytest.raises(TB.UntilError) as exc:
            TB.normalize_until(raw)
        assert exc.value.code == TB.CODE_INVALID
        assert isinstance(exc.value, TB.CronError)

    def test_t3_leap_year_and_year_end(self):
        assert TB.normalize_until("2028-02-29") == "2028-02-29 23:59:59"  # 闰年合法
        with pytest.raises(TB.UntilError):
            TB.normalize_until("2027-02-29")                              # 平年非法
        assert TB.normalize_until("2027-12-31") == "2027-12-31 23:59:59"
        assert TB.normalize_until("2028-01-01") == "2028-01-01 23:59:59"


class TestFutureAndExpiry:

    def test_ensure_future_is_strictly_after_now(self):
        now = datetime(2027, 3, 31, 23, 59, 58)
        assert TB.ensure_future("2027-03-31 23:59:59", now=now) == "2027-03-31 23:59:59"
        with pytest.raises(TB.UntilError) as exc:
            TB.ensure_future("2027-03-31 23:59:58", now=now)   # == now ⇒ 拒绝
        assert exc.value.code == TB.CODE_IN_PAST
        with pytest.raises(TB.UntilError):
            TB.ensure_future("2020-01-01 00:00:00", now=now)   # 过去 ⇒ 拒绝

    def test_t4_t5_t6_inclusive_endpoint_on_fixed_now(self):
        """含端点：``now == until`` 仍有效，``now = until + 1s`` 才到期（T4/T5/T6）."""
        bound = "2027-03-31 09:00:00"
        assert TB.is_expired(bound, now=datetime(2027, 3, 31, 9, 0, 0)) is False
        assert TB.is_expired(bound, now=datetime(2027, 3, 31, 8, 59, 59)) is False
        assert TB.is_expired(bound, now=datetime(2027, 3, 31, 9, 0, 1)) is True

    @pytest.mark.parametrize("empty", [None, "", {}])
    def test_no_bound_never_expires(self, empty):
        assert TB.is_expired(empty, now=datetime(2030, 1, 1)) is False

    def test_accepts_job_row_or_mapping(self):
        now = datetime(2027, 4, 1, 0, 0, 0)
        assert TB.is_expired({"until": "2027-03-31 23:59:59"}, now=now) is True
        assert TB.is_expired({"until": None}, now=now) is False
        assert TB.is_expired({"id": "j", "until": "2027-12-31 23:59:59"}, now=now) is False

    def test_t5_fixed_width_values_compare_chronologically(self):
        """归一化值定长 19 字符 ⇒ 字典序 == 时间序（无需解析、无零填充陷阱）."""
        samples = [
            TB.normalize_until("2027-03-31") or "",
            TB.normalize_until("2027-03-31 09:05") or "",
            TB.normalize_until("2027-12-31 23:59:59") or "",
            TB.normalize_until("2028-01-01 00:00:00") or "",
        ]
        assert all(len(s) == 19 for s in samples)
        # 字典序 == 时间序（输入未排序 → sorted 结果即时间顺序）
        assert sorted(samples) == [
            "2027-03-31 09:05:59",
            "2027-03-31 23:59:59",
            "2027-12-31 23:59:59",
            "2028-01-01 00:00:00",
        ]
        assert samples != sorted(samples)

    def test_same_minute_window_boundaries(self):
        assert TB.is_expired("2027-03-31 14:05:59", now=datetime(2027, 3, 31, 14, 5, 0)) is False
        assert TB.is_expired("2027-03-31 14:05:00", now=datetime(2027, 3, 31, 14, 6, 0)) is True


# ── 工具层 until 参数（A1 / A2 / A3 / A14）────────────────────────────────

class TestUntilViaTool:

    async def test_create_stores_normalized_until_and_base(self):
        job_id = await _create(until="2027-03-31")
        job = _job(job_id)
        assert job["until"] == "2027-03-31 23:59:59"
        assert job["base_until"] == "2027-03-31 23:59:59"

    async def test_create_without_until_stays_unbounded(self):
        job_id = await _create()
        job = _job(job_id)
        assert job["until"] is None
        assert job["base_until"] is None

    @pytest.mark.parametrize(
        "raw",
        ["2026-02-30", "3d", "today", "2027-03-31T18:00:00+08:00", "2027-03-31 18:00:00Z"],
    )
    async def test_invalid_until_rejected_and_not_stored(self, raw):
        out = await _call(
            action="create", name="bad until", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, until=raw,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "until_invalid"
        assert _jobs() == []

    async def test_past_until_rejected(self):
        out = await _call(
            action="create", name="past until", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, until="2020-01-01 00:00:00",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "until_in_past"
        assert _jobs() == []

    async def test_agent_update_can_only_tighten(self):
        job_id = await _create(until="2027-06-30")
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"

        # 收紧（提前）⇒ 成功，基线跟着走
        tight = await _call(action="update", job_id=job_id, until="2027-03-31")
        assert tight["status"] == "updated", tight
        job = _job(job_id)
        assert job["until"] == "2027-03-31 23:59:59"
        assert job["base_until"] == "2027-03-31 23:59:59"

        # 推后 ⇒ until_raise_denied，库内不变
        raise_out = await _call(action="update", job_id=job_id, until="2027-12-31")
        assert raise_out["status"] == "rejected"
        assert raise_out["error"] == "until_raise_denied"
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

    async def test_agent_cannot_set_until_on_unbounded_job_after_create(self):
        """原来没有 until 时，第一次设置是收紧（允许）；之后再推后就拒."""
        job_id = await _create()
        first = await _call(action="update", job_id=job_id, until="2027-03-31")
        assert first["status"] == "updated", first
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

        later = await _call(action="update", job_id=job_id, until="2027-04-01")
        assert later["error"] == "until_raise_denied"

    async def test_agent_cannot_clear_until(self):
        job_id = await _create(until="2027-06-30")
        out = await _call(action="update", job_id=job_id, clear_until=True)
        assert out["status"] == "rejected"
        assert out["error"] == "until_clear_denied"
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"

    async def test_update_with_past_until_rejected(self):
        job_id = await _create(until="2027-06-30")
        out = await _call(action="update", job_id=job_id, until="2020-01-01")
        assert out["error"] == "until_in_past"
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"

    async def test_scheduler_also_rejects_bad_until(self):
        """调度层再校一次（双保险）：直接调 ``create_job`` / ``update_job`` 也挡住."""
        with pytest.raises(S.CronError):
            S.create_job(
                job_id="direct-1", name="d", schedule=CONTRACT, job_type="script",
                command="echo hi", max_runs=1, until="3d",
            )
        job_id = await _create(until="2027-06-30")
        with pytest.raises(S.CronError):
            S.update_job(job_id, {"until": "today"}, changed_by=CALLER)
        with pytest.raises(S.CronError):
            S.update_job(job_id, {"until": "2020-01-01"}, changed_by=CALLER)


# ── T24–T29 · 可配置 max_runs 上限 ────────────────────────────────────────

class TestMaxRunsCapConfig:

    async def test_t24_default_cap_is_60(self):
        assert C.max_runs_limit() == 60
        assert C.max_runs_limit() == int(
            C._config_loader.DEFAULT_CONFIG["tools"]["cron"]["max_runs_limit"]
        )
        ok = await _call(
            action="create", name="at default cap", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=60,
        )
        assert ok["status"] == "created"
        bad = await _call(
            action="create", name="over default cap", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=61,
        )
        assert bad["status"] == "rejected"
        assert bad["error"] == "max_runs_out_of_range"
        assert "60" in bad["message"]

    async def test_t25_profile_override_applies_to_create_update_and_renew(self, tmp_path):
        _set_cap(tmp_path, 600)
        assert C.max_runs_limit() == 600

        created = await _call(
            action="create", name="big", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=120,
        )
        assert created["status"] == "created", created
        job_id = created["job"]["job_id"]
        assert _job(job_id)["max_runs"] == 120

        over = await _call(
            action="create", name="too big", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=601,
        )
        assert over["error"] == "max_runs_out_of_range"
        assert "600" in over["message"]

        # update 按 600 判定：601 越界、599 通过（后者的否决理由是 raise 而不是 range）
        upd_over = await _call(action="update", job_id=job_id, max_runs=601)
        assert upd_over["error"] == "max_runs_out_of_range"
        upd_ok = await _call(action="update", job_id=job_id, max_runs=119)
        assert upd_ok["status"] == "updated", upd_ok

        # renew extend 按 600 判定：700 越界；120 过了额度闸门 ⇒ 停在审批前置
        big_add = await _call(action="renew", job_id=job_id, kind="extend", add_runs=700)
        assert big_add["error"] == "add_runs_out_of_range"
        assert "600" in big_add["message"]
        ok_add = await _call(action="renew", job_id=job_id, kind="extend", add_runs=120)
        assert ok_add["error"] != "add_runs_out_of_range"

    async def test_t26_invalid_values_rejected_by_config_validation(self):
        from shepherd.profile_cli.set import Assignment, _prepare

        for bad in ("0", "-5", "abc", "20000"):
            result = _prepare(f"{CAP_KEY}={bad}", "human")
            assert isinstance(result, str), (bad, result)   # 拒绝写入并给文案
            assert CAP_KEY in result

        good = _prepare(f"{CAP_KEY}=600", "human")
        assert isinstance(good, Assignment) and good.value == 600

    @pytest.mark.parametrize("bad", [0, -5, "abc", 20000])
    async def test_t26_bypassing_validation_yields_config_invalid(self, tmp_path, bad):
        """绕过写入校验直接改文件 ⇒ ``config_invalid``，**绝不静默回退 60**."""
        _set_cap(tmp_path, bad)
        out = await _call(
            action="create", name="cap invalid", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "config_invalid"
        assert out["config_key"] == CAP_KEY
        assert out["config_value"] == bad
        assert _jobs() == []

    def test_t26_max_runs_limit_raises_typed_error(self):
        with pytest.raises(C.MaxRunsLimitConfigError):
            C._validated_max_runs_limit(0)
        with pytest.raises(C.MaxRunsLimitConfigError):
            C._validated_max_runs_limit(True)   # bool 不是 int
        with pytest.raises(C.MaxRunsLimitConfigError):
            C._validated_max_runs_limit(20000)
        assert C._validated_max_runs_limit(1) == 1
        assert C._validated_max_runs_limit(10000) == 10000

    async def test_t27_broken_profile_yaml_falls_back_to_default_with_warning(
        self, tmp_path, caplog
    ):
        pdir = tmp_path / "profiles" / CALLER
        (pdir / "profile.yaml").write_text("tools: [unclosed\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="shepherd.tools.cron_tool"):
            assert C.max_runs_limit() == 60
        assert any("配置层" in rec.message for rec in caplog.records)

    async def test_t28_cap_lowering_does_not_retroactively_block_old_jobs(self, tmp_path):
        """额度不追溯：旧任务 max_runs=120 在上限调回 60 后照旧存在 / 可跑完."""
        _set_cap(tmp_path, 600)
        job_id = await _create(max_runs=120)
        _set_cap(tmp_path, 60)
        assert C.max_runs_limit() == 60
        assert _job(job_id)["max_runs"] == 120    # 旧额度保留

    async def test_t29_audit_records_effective_cap_only_when_above_default(self, tmp_path):
        _set_cap(tmp_path, 600)
        job_id = await _create(max_runs=120)
        with S._tx() as conn:
            rows = [
                dict(r) for r in conn.execute(
                    "SELECT field, new_value FROM cron_job_audit "
                    "WHERE job_id = ? AND field = '(created)'", (job_id,),
                ).fetchall()
            ]
        assert len(rows) == 1
        assert "/max_runs_limit=600" in (rows[0]["new_value"] or "")

        plain_id = await _create(max_runs=60)   # <= 内置默认 ⇒ 不追加
        with S._tx() as conn:
            plain = conn.execute(
                "SELECT new_value FROM cron_job_audit "
                "WHERE job_id = ? AND field = '(created)'", (plain_id,),
            ).fetchone()
        assert "/max_runs_limit=" not in (plain[0] or "")


# ── T30–T31 · schema 自愈与迁移一致 ──────────────────────────────────────

class TestSchemaSelfHeal:

    def test_t30_legacy_shape_gets_columns_and_index_idempotently(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        _make_legacy_runtime_db(db)

        assert "until" not in _columns(db, "cron_jobs")
        assert "base_until" not in _columns(db, "cron_jobs")
        assert "previous_until" not in _columns(db, "cron_grants")
        assert "new_until" not in _columns(db, "cron_grants")
        assert "idx_cj_until" not in _index_names(db)

        ST.ensure_schema()
        ST.ensure_schema()   # 幂等：跑两遍不报错

        assert {"until", "base_until"} <= _columns(db, "cron_jobs")
        assert {"previous_until", "new_until"} <= _columns(db, "cron_grants")
        assert "idx_cj_until" in _index_names(db)

        # 旧行保留且默认不限期
        row = S.get_job("job-old")
        assert row is not None
        assert row["until"] is None and row["base_until"] is None

    def test_fresh_schema_has_the_columns(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        ST.ensure_schema()
        assert {"until", "base_until"} <= _columns(db, "cron_jobs")
        assert {"previous_until", "new_until"} <= _columns(db, "cron_grants")
        assert "idx_cj_until" in _index_names(db)


class TestRuntimeMigration038:

    def test_declares_runtime_carrier_and_required_tables(self):
        migration = Migration(
            version=int(MIGRATION_038.name[:3]),
            name=MIGRATION_038.stem,
            path=str(MIGRATION_038),
            description=MIGRATION_038.stem,
        )
        assert MigrationRunner._declared_carrier(migration) == "runtime"
        required = set(MigrationRunner._declared_required_tables(migration))
        assert {"cron_jobs", "cron_grants"} <= required

    def test_migration_only_adds_columns_and_index(self):
        sql = MIGRATION_038.read_text(encoding="utf-8")
        body = "\n".join(
            line for line in sql.splitlines() if not line.lstrip().startswith("--")
        )
        upper = body.upper()
        for col in ("until", "base_until", "previous_until", "new_until"):
            assert f"ADD COLUMN {col} " in body
        assert "CREATE INDEX IF NOT EXISTS idx_cj_until" in body
        assert "UPDATE " not in upper      # 不回填旧数据
        assert "CHECK" not in upper        # 不加 CHECK
        assert "CREATE TABLE" not in upper  # 不建新表

    def test_t31_equivalent_to_ensure_schema_on_legacy_db(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        _make_legacy_runtime_db(db)

        _apply_migration(db, MIGRATION_038, 38)
        assert {"until", "base_until"} <= _columns(db, "cron_jobs")
        assert {"previous_until", "new_until"} <= _columns(db, "cron_grants")
        assert "idx_cj_until" in _index_names(db)
        assert 38 in _ledger_versions(db)

        # 迁移后自愈再跑不报错；迁移重复 apply 也不报错（补列预检）
        ST.ensure_schema()
        _apply_migration(db, MIGRATION_038, 38)
        assert "idx_cj_until" in _index_names(db)

        # 两条路径得到的列集合一致（迁移 ≡ 自愈）
        mig_cols = (_columns(db, "cron_jobs"), _columns(db, "cron_grants"))
        fresh = tmp_path / "fresh.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(fresh))
        ST.ensure_schema()
        assert mig_cols == (_columns(fresh, "cron_jobs"), _columns(fresh, "cron_grants"))

    def test_migration_skips_when_tables_missing(self, tmp_path):
        db = tmp_path / "runtime-sparse.db"
        _apply_migration(db, MIGRATION_038, 38)
        assert 38 in _ledger_versions(db)
        assert _columns(db, "cron_jobs") == set()

    def test_migration_skips_on_non_runtime_carrier(self, tmp_path):
        db = tmp_path / "flow.db"
        from shepherd.flow import db as flow_db

        flow_db.ensure_schema(str(db))
        _apply_migration(db, MIGRATION_038, 38)
        assert 38 in _ledger_versions(db)
        assert "until" not in _columns(db, "cron_jobs")


# ══ M2 · 调度停止 + 通知（T4–T16 · T23）════════════════════════════════════
#
# Design: docs/design/cron-time-bounds.md §四（判定与停止语义）/ §4.6（通知）


def _set_home(tmp_path: Path) -> None:
    """给归属 profile 配主频道 —— 到期通知才有投递目标."""
    _write_profile(
        tmp_path,
        {"deployment": {"home_channel": {"feishu_chat_id": "oc_owner"}}},
    )


def _set_until(job_id: str, until: str) -> None:
    """直接改库：把 until 拨到过去 / 精确时刻（创建路径拒绝已过期的期限）."""
    with S._tx() as conn:
        conn.execute(
            "UPDATE cron_jobs SET until = ?, base_until = ? WHERE id = ?",
            (until, until, job_id),
        )


def _never_due(job_id: str) -> None:
    with S._tx() as conn:
        conn.execute(
            "UPDATE cron_jobs SET next_run_at = '2099-01-01 00:00:00' WHERE id = ?",
            (job_id,),
        )


def _set_running(job_id: str, started_at: str) -> None:
    with S._tx() as conn:
        conn.execute(
            "UPDATE cron_jobs SET running_since = ? WHERE id = ?", (started_at, job_id)
        )


def _set_run_count(job_id: str, count: int) -> None:
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET run_count = ? WHERE id = ?", (count, job_id))


def _run_log(job_id: str) -> list[dict]:
    with S._tx() as conn:
        rows = conn.execute(
            "SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


class FakeChannel:
    """伪造投递通道：记录 host（归属）收到什么 —— 不真发飞书."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def deliver(self, target, **kwargs):
        self.sent.append({"target": target, **kwargs})
        return D.DeliveryResult(ok=True, target=target, form="markdown")


class BoomChannel:
    """投递必炸的通道（T15：通知失败不影响状态）."""

    async def deliver(self, target, **kwargs):
        raise RuntimeError("delivery transport down")


async def _wait_sent(channel, count: int = 1, timeout: float = 2.0) -> None:
    """等后台通知任务落地（``notify_*_now`` 在事件循环里是 ``create_task``）."""
    for _ in range(max(1, int(timeout / 0.01))):
        if len(channel.sent) >= count:
            return
        await asyncio.sleep(0.01)


# ── §4.2 ② 占位守卫（T4 / T5 / T10）───────────────────────────────────────


class TestClaimGuard:

    async def test_t4_claim_is_inclusive_at_until(self):
        job_id = await _create()
        _set_until(job_id, "2027-03-31 09:00:00")
        sched = S.CronScheduler()
        # now == until ⇒ 放行（含端点）
        assert sched._claim_job(job_id, "2027-03-31 09:00:00") is True
        with S._tx() as conn:  # 放开占位，验证另一侧
            conn.execute("UPDATE cron_jobs SET running_since = NULL WHERE id = ?", (job_id,))
        # now = until + 1s ⇒ 占不到位（数据库层原子判定）
        assert sched._claim_job(job_id, "2027-03-31 09:00:01") is False
        assert _job(job_id)["running_since"] is None

    async def test_t5_claim_compares_same_fixed_width_format(self):
        """``until`` 与 ``_fmt(now)`` 同一口径（定长 19 字符）⇒ 字符串比较即时间序."""
        job_id = await _create()
        _set_until(job_id, "2027-03-31 09:00:00")
        sched = S.CronScheduler()
        earlier = TB.normalize_until("2027-03-31 08:59") or ""   # 分钟粒度 ⇒ 08:59:59
        assert earlier == "2027-03-31 08:59:59" and len(earlier) == 19
        assert sched._claim_job(job_id, earlier) is True

    async def test_t10_claim_guard_unbounded_job_unchanged(self):
        job_id = await _create()           # until IS NULL
        sched = S.CronScheduler()
        assert sched._claim_job(job_id, "2099-01-01 00:00:00") is True
        assert sched._claim_job(job_id, "2099-01-01 00:00:00") is False   # 占位已持有


# ── §4.2 ① 扫除 / §2.4 逾期不补跑（T7 / T8 / T9 / T13）───────────────────


class TestExpireSweep:

    async def test_t7_overdue_slot_is_not_backfilled(self):
        """槽位在窗口内（next_run_at <= until）但 now 已越过 until ⇒ 不补跑，直接到期停用."""
        job_id = await _create()
        _set_until(job_id, "2026-01-02 00:00:00")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = '2026-01-02 00:00:00' WHERE id = ?",
                (job_id,),
            )
        r = await S.CronScheduler(owner="host:1").tick()
        assert r["executed"] == 0 and r["expired"] == 1
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED
        assert _run_log(job_id) == []

    async def test_t8_sweep_disables_and_audits_without_waiting_for_slot(self, monkeypatch):
        job_id = await _create(until="2027-03-31")
        # 下一个槽位仍在未来（不等它）；now 刚越过 until
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = '2027-04-01 09:00:00' WHERE id = ?",
                (job_id,),
            )
        monkeypatch.setattr(S, "_now", lambda: datetime(2027, 4, 1, 0, 0, 1))
        monkeypatch.setattr(S._delivery, "notify_expired_now", lambda job, **kw: True)
        r = await S.CronScheduler(owner="host:1").tick()
        assert r["expired"] == 1 and r["executed"] == 0
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == "expired"
        assert fresh["next_run_at"] == "2027-04-01 09:00:00"   # 未到槽位也停
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "status"]
        assert len(audits) == 1
        assert audits[0]["changed_by"] == "system:cron"
        assert audits[0]["old_value"] == "active" and audits[0]["new_value"] == "disabled"
        assert "until=2027-03-31 23:59:59" in (audits[0]["reason"] or "")

    async def test_t9_sweep_skips_running_job_then_finish_closes_it(self, monkeypatch):
        notified: list[dict] = []
        monkeypatch.setattr(
            S._delivery, "notify_expired_now",
            lambda job, **kw: notified.append(kw) or True,
        )
        job_id = await _create()
        _set_until(job_id, "2026-01-02 00:00:00")
        _set_running(job_id, S._fmt(S._now()))          # 正在跑（不是僵尸）
        _never_due(job_id)
        sched = S.CronScheduler(owner="host:1")
        r = await sched.tick()
        assert r["expired"] == 0
        assert _job(job_id)["status"] == "active" and _job(job_id)["running_since"]
        # 那一轮跑完：completed_at（now）> until ⇒ 收尾停用 expired
        sched._finish_job(_job(job_id), {"status": "ok"}, "2026-01-02 00:00:00", 5)
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == "expired"
        assert notified and notified[-1]["until"] == "2026-01-02 00:00:00"

    async def test_t13_legacy_job_without_until_is_untouched(self):
        job_id = await _create()
        _never_due(job_id)
        before = _job(job_id)
        r = await S.CronScheduler(owner="host:1").tick()
        after = _job(job_id)
        assert r["expired"] == 0 and r["executed"] == 0
        for field in ("status", "stop_reason", "run_count", "fail_count", "max_runs",
                      "until", "base_until", "running_since", "next_run_at"):
            assert after[field] == before[field], field


# ── §4.3 先到先停 · §4.2 ③ 收尾（T11 / T12）──────────────────────────────


class TestFinishJobExpiry:

    async def test_t11_expired_when_completed_after_until(self, monkeypatch):
        notified: list[dict] = []
        monkeypatch.setattr(
            S._delivery, "notify_expired_now",
            lambda job, **kw: notified.append(kw) or True,
        )
        job_id = await _create(max_runs=5, until="2027-03-31 09:00:00")
        monkeypatch.setattr(S, "_now", lambda: datetime(2027, 3, 31, 9, 0, 1))
        S.CronScheduler()._finish_job(
            _job(job_id), {"status": "ok"}, "2027-03-31 09:00:00", 7,
        )
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED
        assert fresh["run_count"] == 1 and fresh["max_runs"] == 5   # 次数未到
        assert len(notified) == 1

    async def test_t11_tie_completed_at_equals_until_is_runs_exhausted(self, monkeypatch):
        monkeypatch.setattr(S._delivery, "notify_exhausted_now", lambda job, **kw: True)
        monkeypatch.setattr(S._delivery, "notify_exhausting_now", lambda job, **kw: True)
        job_id = await _create(max_runs=2, until="2027-03-31 09:00:00")
        _set_run_count(job_id, 1)
        monkeypatch.setattr(S, "_now", lambda: datetime(2027, 3, 31, 9, 0, 0))
        S.CronScheduler()._finish_job(
            _job(job_id), {"status": "ok"}, "2027-03-31 08:59:00", 7,
        )
        fresh = _job(job_id)
        assert fresh["status"] == "disabled"
        assert fresh["stop_reason"] == L.STOP_MAX_RUNS   # until 含端点 ⇒ 这一秒被允许


class TestCombinationMatrix:
    """§5.5 组合矩阵：两个上限并存时的判定（逐行）· T12."""

    @staticmethod
    def _job(**over):
        base = {
            "id": "j", "status": "active", "max_runs": 5, "run_count": 0,
            "schedule": "* * * * *", "next_run_at": "2027-01-01 10:00:00",
            "until": None,
        }
        base.update(over)
        return base

    def test_runs_only_projects_runs(self):
        view = L.limit_view(self._job(max_runs=3))
        assert view["runs_remaining"] == 3
        assert view["estimated_exhaustion_at"] == "2027-01-01 10:02:00"
        assert view["estimated_stop_at"] == "2027-01-01 10:02:00"
        assert view["stop_basis"] == "runs"
        assert view["until"] is None

    def test_persistent_with_until_projects_until(self):
        view = L.limit_view(self._job(max_runs=None, until="2027-03-31 23:59:59"))
        assert view["runs_remaining"] is None
        assert view["estimated_stop_at"] == "2027-03-31 23:59:59"
        assert view["stop_basis"] == "until"

    def test_both_bounds_earlier_date_wins(self):
        view = L.limit_view(self._job(max_runs=5, until="2027-01-01 10:01:00"))
        assert view["estimated_exhaustion_at"] == "2027-01-01 10:04:00"
        assert view["estimated_stop_at"] == "2027-01-01 10:01:00"
        assert view["stop_basis"] == "until"

    def test_both_bounds_earlier_runs_wins(self):
        view = L.limit_view(self._job(max_runs=5, until="2027-01-01 10:09:00"))
        assert view["estimated_stop_at"] == "2027-01-01 10:04:00"
        assert view["stop_basis"] == "runs"

    def test_both_bounds_tie_counts_as_runs(self):
        view = L.limit_view(self._job(max_runs=5, until="2027-01-01 10:04:00"))
        assert view["estimated_stop_at"] == "2027-01-01 10:04:00"
        assert view["stop_basis"] == "runs"

    @pytest.mark.parametrize("status", ["disabled", "suspended"])
    def test_inactive_job_has_no_projection(self, status):
        view = L.limit_view(self._job(status=status, until="2027-03-31 23:59:59"))
        assert view["estimated_stop_at"] is None and view["stop_basis"] is None
        assert view["until"] == "2027-03-31 23:59:59"   # 原始字段照读

    async def test_matrix_runs_reached_within_window(self, monkeypatch):
        monkeypatch.setattr(S._delivery, "notify_exhausted_now", lambda job, **kw: True)
        monkeypatch.setattr(S._delivery, "notify_exhausting_now", lambda job, **kw: True)
        job_id = await _create(max_runs=1, until="2027-03-31 23:59:59")
        monkeypatch.setattr(S, "_now", lambda: datetime(2027, 1, 1, 9, 0, 0))
        S.CronScheduler()._finish_job(
            _job(job_id), {"status": "ok"}, "2027-01-01 09:00:00", 3,
        )
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_MAX_RUNS

    async def test_matrix_expired_before_runs(self, monkeypatch):
        monkeypatch.setattr(S._delivery, "notify_expired_now", lambda job, **kw: True)
        job_id = await _create(max_runs=5, until="2027-03-31 23:59:59")
        monkeypatch.setattr(S, "_now", lambda: datetime(2027, 4, 1, 0, 0, 1))
        S.CronScheduler()._finish_job(
            _job(job_id), {"status": "ok"}, "2027-03-31 23:59:58", 3,
        )
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED

    async def test_matrix_both_reached_sweep_reports_expired(self, monkeypatch):
        monkeypatch.setattr(S._delivery, "notify_expired_now", lambda job, **kw: True)
        job_id = await _create(max_runs=1, until="2027-03-31 23:59:59")
        _set_run_count(job_id, 1)                     # 次数也已到
        _never_due(job_id)
        monkeypatch.setattr(S, "_now", lambda: datetime(2027, 4, 1, 0, 0, 1))
        r = await S.CronScheduler(owner="host:1").tick()
        assert r["expired"] == 1
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED

    async def test_matrix_manual_disable_keeps_null_stop_reason(self):
        job_id = await _create(until="2027-03-31")
        assert S.set_job_status(job_id, "disabled", changed_by="human:cli")
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and not fresh["stop_reason"]


# ── §4.6 通知（旁路 + 幂等）· T14 / T15 / T16 ────────────────────────────


class TestExpiredNotice:

    async def test_t14_notice_sent_once_to_owner(self, tmp_path):
        _set_home(tmp_path)
        job_id = await _create()
        _set_until(job_id, "2026-01-02 00:00:00")
        _never_due(job_id)
        channel = FakeChannel()
        sched = S.CronScheduler(owner="host:1", delivery=channel)

        r = await sched.tick()
        assert r["expired"] == 1
        await _wait_sent(channel, 1)
        assert len(channel.sent) == 1
        sent = channel.sent[0]
        assert sent["target"] == "feishu:oc_owner"
        assert sent["status"] == "cancelled"                  # final_status=cancelled
        assert "到期停用" in sent["title"]
        assert "stop_reason=expired" in sent["markdown"]
        assert "until=2026-01-02 00:00:00" in sent["markdown"]
        assert "run_count=0 max_runs=5" in sent["markdown"]
        assert sent["fields"]["停止原因 · Stop reason"] == "expired"
        assert sent["fields"]["时间上限 · until"] == "2026-01-02 00:00:00"

        # 再 tick 一次：任务已 disabled，不重发
        await sched.tick()
        await asyncio.sleep(0.02)
        assert len(channel.sent) == 1
        # 同一 until 的重复通知也幂等（交付去重键含 subject_marker=limit-expired-<until>）
        fresh = _job(job_id)
        await D.notify_expired(
            fresh, until="2026-01-02 00:00:00", run_count=fresh["run_count"],
            max_runs=fresh["max_runs"], delivery=channel,
        )
        await asyncio.sleep(0.02)
        assert len(channel.sent) == 1

    async def test_t15_notice_failure_leaves_state_disabled(self, tmp_path):
        _set_home(tmp_path)
        job_id = await _create()
        _set_until(job_id, "2026-01-02 00:00:00")
        _never_due(job_id)
        sched = S.CronScheduler(owner="host:1", delivery=BoomChannel())
        r = await sched.tick()
        await asyncio.sleep(0.05)
        assert r["expired"] == 1
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == "expired"

    async def test_t16_no_target_skips_and_logs(self, caplog):
        job_id = await _create()            # 归属 profile 未配 home_channel
        _set_until(job_id, "2026-01-02 00:00:00")
        _never_due(job_id)
        channel = FakeChannel()
        with caplog.at_level(logging.INFO, logger="shepherd.cron.delivery"):
            r = await S.CronScheduler(owner="host:1", delivery=channel).tick()
            await asyncio.sleep(0.02)
        assert r["expired"] == 1
        assert channel.sent == []
        assert _job(job_id)["stop_reason"] == "expired"
        assert any("无投递目标" in rec.message for rec in caplog.records)

    def test_notice_body_explains_reason_bound_and_recovery_paths(self):
        title, body, fields = D.build_expired_notice(
            {"id": "j1", "name": "n", "owner": CALLER,
             "last_run_at": "2026-01-01 09:00:00"},
            until="2026-01-02 00:00:00", run_count=3, max_runs=5,
        )
        assert "stop_reason=expired" in body and "2026-01-02 00:00:00" in body
        assert "3/5" in body
        assert "shepherd cron renew" in body and "--kind until" in body
        assert "shepherd cron update" in body and "--until" in body
        assert "shepherd cron grants" in body
        assert fields["停止原因 · Stop reason"] == "expired"
        assert fields["时间上限 · until"] == "2026-01-02 00:00:00"


# ── §4.4 人工显式触发不受 until 限制 · T23 ───────────────────────────────


class TestRunOnceIgnoresExpiry:

    async def test_t23_run_once_executes_expired_job(self, tmp_path, monkeypatch):
        _set_home(tmp_path)
        notified: list[dict] = []
        monkeypatch.setattr(
            S._delivery, "notify_expired_now",
            lambda job, **kw: notified.append(kw) or True,
        )
        job_id = await _create(max_runs=5)
        _set_until(job_id, "2026-01-02 00:00:00")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET status = 'disabled', stop_reason = ? WHERE id = ?",
                (L.STOP_EXPIRED, job_id),
            )
        sched = S.CronScheduler(owner="host:1")
        result = await sched.run_job_once(job_id)
        assert result["status"] == "ok", result
        assert len(_run_log(job_id)) == 1
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED
        assert notified == []            # 已停用任务人工触发：不重复发到期通知


# ══════════════════════════════════════════════════════════════════════════
# §5.2–§5.4 / §6 / §十一 M3 · renew kind=until · revoke 重算 · CLI / 展示面
# T17–T22 + A18
# ══════════════════════════════════════════════════════════════════════════

#: 审批卡决策人 ``ou_user`` 在身份账本里的 uid（#405 契约：cron_grants.approved_by
#: 与审计 changed_by='human:<uid>' 写规范人类 uid，不是渠道键）。
APPROVER_UID = "0000000000000042"


class _ApprovalAdapter:
    """最小审批适配器替身（记录出站审批卡，不真发飞书）."""

    def __init__(self) -> None:
        self.sent: list[tuple] = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


@pytest.fixture
def approval(monkeypatch, tmp_path):
    """真审批引擎 + 替身适配器 + 身份账本（ou_user → APPROVER_UID）."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.identity_store import IdentityStore

    monkeypatch.delenv(CRON_CONTEXT_ENV, raising=False)
    identity_path = str(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", identity_path)
    with IdentityStore(identity_path) as store:
        store.create_identity("human", uid=APPROVER_UID, handle="renew-approver")
        store.bind("feishu", "open_id", "ou_user", APPROVER_UID)
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    adapter = _ApprovalAdapter()
    monkeypatch.setattr(C, "_engine", engine)
    monkeypatch.setattr(C, "_adapter", adapter)
    monkeypatch.setattr(C, "_chat_id", "oc_owner")
    monkeypatch.setattr(C, "_agent_profile", CALLER)
    return SimpleNamespace(engine=engine, adapter=adapter)


async def _wait_approval_card(adapter) -> str:
    for _ in range(200):
        if adapter.sent:
            return adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


async def _approve_renew(task, approval, decision: str = "approve") -> dict:
    approval_id = await _wait_approval_card(approval.adapter)
    approval.adapter.sent.clear()
    await approval.engine.resolve(approval_id, decision, decided_by="ou_user")
    out = await task
    out["approval_id"] = approval_id
    return out


def _stop_as(job_id: str, stop_reason: str) -> None:
    """把任务拨成「disabled + 指定 stop_reason」（模拟到期 / 耗尽后的落点）."""
    with S._tx() as conn:
        conn.execute(
            "UPDATE cron_jobs SET status = 'disabled', stop_reason = ? WHERE id = ?",
            (stop_reason, job_id),
        )


class TestRenewUntil:

    async def test_t17_approve_pushes_until_records_grant_and_audits(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-1", reason="work continues",
        ))
        out = await _approve_renew(task, approval)
        assert out["status"] == "renewed", out

        job = _job(job_id)
        assert job["until"] == "2027-06-30 23:59:59"
        assert job["base_until"] == "2027-03-31 23:59:59"   # 基线不动
        assert job["status"] == "active" and job["max_runs"] == 5

        grant = out["grant"]
        assert grant["kind"] == "until" and grant["status"] == "active"
        assert grant["previous_until"] == "2027-03-31 23:59:59"
        assert grant["new_until"] == "2027-06-30 23:59:59"
        assert grant["added_runs"] is None and grant["new_max_runs"] is None
        assert grant["approved_by"] == APPROVER_UID
        req = approval.engine.get(out["approval_id"])
        assert req.action == "cron.renew" and req.risk_level == "P0"

        audits = [a for a in S.audit_trail(job_id) if a["field"] == "until"]
        assert audits and audits[0]["old_value"] == "2027-03-31 23:59:59"
        assert audits[0]["new_value"] == "2027-06-30 23:59:59"
        assert audits[0]["changed_by"] == f"human:{APPROVER_UID}"

    async def test_t17_expired_job_is_reactivated_by_later_until(self, approval):
        job_id = await _create(max_runs=5)
        _set_until(job_id, "2026-01-02 00:00:00")
        _stop_as(job_id, L.STOP_EXPIRED)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-revive",
        ))
        out = await _approve_renew(task, approval)
        assert out["status"] == "renewed" and out["reactivated"] is True
        fresh = _job(job_id)
        assert fresh["status"] == "active" and fresh["stop_reason"] is None
        assert fresh["next_run_at"]
        assert fresh["until"] == "2027-06-30 23:59:59"
        assert fresh["base_until"] == "2026-01-02 00:00:00"   # base 不动
        assert fresh["max_runs"] == 5 and fresh["run_count"] == 0

    async def test_renew_until_requires_an_existing_bound(self, approval):
        job_id = await _create(max_runs=5)          # 没有 until
        out = await _call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-nobound",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "renew_until_no_bound"
        assert L.list_grants(job_id) == []
        assert approval.adapter.sent == []
        assert _job(job_id)["until"] is None

    async def test_renew_until_without_until_argument_is_invalid(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        out = await _call(
            action="renew", job_id=job_id, kind="until", until="",
            request_id="req-until-missing",
        )
        assert out["status"] == "rejected" and out["error"] == "until_invalid"
        assert L.list_grants(job_id) == []
        assert approval.adapter.sent == []
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

    @pytest.mark.parametrize("target", ["2027-03-31", "2027-03-01"])
    async def test_renew_until_must_be_strictly_later(self, approval, target):
        job_id = await _create(max_runs=5, until="2027-03-31")
        out = await _call(
            action="renew", job_id=job_id, kind="until", until=target,
            request_id="req-until-notlater",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "renew_until_not_later"
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"
        assert L.list_grants(job_id) == []
        assert approval.adapter.sent == []

    @pytest.mark.parametrize(
        ("raw", "code"),
        [("3d", "until_invalid"), ("2027-03-31T18:00:00+08:00", "until_invalid"),
         ("2020-01-01", "until_in_past")],
    )
    async def test_renew_until_validates_input(self, approval, raw, code):
        job_id = await _create(max_runs=5, until="2027-03-31")
        out = await _call(
            action="renew", job_id=job_id, kind="until", until=raw,
            request_id="req-until-bad",
        )
        assert out["status"] == "rejected" and out["error"] == code
        assert L.list_grants(job_id) == []
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

    async def test_renew_extend_does_not_accept_until(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        out = await _call(
            action="renew", job_id=job_id, kind="extend", add_runs=5,
            until="2027-06-30", request_id="req-extend-until",
        )
        assert out["status"] == "rejected" and out["error"] == "until_not_applicable"
        assert L.list_grants(job_id) == [] and approval.adapter.sent == []


class TestRenewUntilIdempotencyAndApproval:

    async def test_t18_same_request_id_applies_until_once(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-dup",
        ))
        first = await _approve_renew(task, approval)
        assert first["status"] == "renewed"
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"

        second = await _call(
            action="renew", job_id=job_id, kind="until", until="2027-12-31",
            request_id="req-until-dup",
        )
        assert second["status"] == "renewed" and second.get("idempotent") is True
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"   # 没有第二次推后
        assert len(L.list_grants(job_id)) == 1
        assert approval.adapter.sent == []                      # 没有第二张卡

    async def test_t19_reject_leaves_until_and_records_denied(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-rej",
        ))
        out = await _approve_renew(task, approval, decision="reject")
        assert out["status"] == "renew_rejected"
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"
        assert [g["status"] for g in L.list_grants(job_id)] == ["denied"]

    async def test_t19_timeout_leaves_until_and_records_timeout(self, approval, monkeypatch):
        job_id = await _create(max_runs=5, until="2027-03-31")

        class _TimeoutGuard:
            def __init__(self, **kw):
                self.kw = kw

            async def __aenter__(self):
                return SimpleNamespace(
                    id="ap-timeout", approved=lambda: False, rejected=lambda: False,
                    decided_by="", decided_by_name="",
                )

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(C, "approval_guard", lambda **kw: _TimeoutGuard(**kw))
        out = await _call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-to",
        )
        assert out["status"] == "renew_timeout", out
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"
        assert [g["status"] for g in L.list_grants(job_id)] == ["timeout"]

    async def test_t20_approval_landing_after_new_until_does_not_reactivate(self):
        """批准拖过了期限（new_until <= now）⇒ 落地但不放行（fail-closed）."""
        job_id = await _create(max_runs=5)
        _set_until(job_id, "2026-01-02 00:00:00")
        _stop_as(job_id, L.STOP_EXPIRED)
        grant, created = L.claim_request(
            job_id=job_id, request_id="req-until-expired", kind=L.GRANT_UNTIL,
            added_runs=None, new_until="2026-01-03 00:00:00",
            review_days=30, review_at=L.review_date(30),
            requested_by=f"agent:{CALLER}",
        )
        assert created
        applied = L.apply_grant(grant["id"], approval_id="ap-x", approved_by=APPROVER_UID)
        assert applied is not None
        assert applied["reactivated"] is False
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED
        assert fresh["until"] == "2026-01-03 00:00:00"
        assert applied["grant"]["status"] == "active"
        assert applied["grant"]["new_until"] == "2026-01-03 00:00:00"
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "until"]
        assert audits and "已落地但不放行" in (audits[0]["reason"] or "")

    async def test_t20_until_grant_cannot_revive_exhausted_runs(self, approval):
        job_id = await _create(max_runs=1, until="2027-03-31")
        _set_run_count(job_id, 1)
        _stop_as(job_id, L.STOP_EXPIRED)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-until-exhausted",
        ))
        out = await _approve_renew(task, approval)
        assert out["status"] == "renewed" and out["reactivated"] is False
        fresh = _job(job_id)
        assert fresh["status"] == "disabled"
        assert fresh["stop_reason"] == L.STOP_MAX_RUNS   # 仍被次数约束
        assert "max_runs_exhausted" in out["message"]


class TestRevokeUntil:

    async def test_t21_revoke_restores_base_until(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-u-base",
        ))
        out = await _approve_renew(task, approval)
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"

        res = L.revoke_grant(out["grant"]["id"], revoked_by="cli:ubuntu", reason="done")
        assert res["stopped"] is False
        fresh = _job(job_id)
        assert fresh["until"] == "2027-03-31 23:59:59"
        assert fresh["base_until"] == "2027-03-31 23:59:59"
        assert fresh["status"] == "active"
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "until"]
        assert audits[0]["old_value"] == "2027-06-30 23:59:59"
        assert audits[0]["new_value"] == "2027-03-31 23:59:59"
        assert "grant revoked" in (audits[0]["reason"] or "")

    async def test_t21_revoke_takes_max_of_remaining_active_until(self, approval):
        job_id = await _create(max_runs=5, until="2027-03-31")
        grants = []
        for rid, target in (("req-u-a", "2027-06-30"), ("req-u-b", "2028-01-01")):
            task = asyncio.create_task(_call(
                action="renew", job_id=job_id, kind="until", until=target,
                request_id=rid,
            ))
            grants.append(await _approve_renew(task, approval))
        assert _job(job_id)["until"] == "2028-01-01 23:59:59"

        # 撤销更晚的那条 → 取剩余 active until 批准（2027-06-30）
        res = L.revoke_grant(grants[-1]["grant"]["id"], revoked_by="cli:ubuntu", reason="shorter")
        assert res["stopped"] is False
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"
        assert _job(job_id)["status"] == "active"

        # 再撤剩下那条 → 回到 base_until
        L.revoke_grant(grants[0]["grant"]["id"], revoked_by="cli:ubuntu", reason="done")
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

    async def test_t21_revoke_until_into_the_past_disables_with_expired(self):
        job_id = await _create(max_runs=5, until="2027-03-31")
        grant, created = L.claim_request(
            job_id=job_id, request_id="req-u-past", kind=L.GRANT_UNTIL,
            added_runs=None, new_until="2027-06-30 23:59:59",
            review_days=30, review_at=L.review_date(30), requested_by="cli:ubuntu",
        )
        assert created
        L.apply_grant(grant["id"], approved_by="cli:ubuntu")
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"
        # 把基线拨回过去：撤销会把 until 拉回到已过期的值
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET base_until = '2026-01-02 00:00:00' WHERE id = ?",
                (job_id,),
            )
        res = L.revoke_grant(grant["id"], revoked_by="cli:ubuntu", reason="revert")
        assert res["stopped"] is True and res["stop_reason"] == L.STOP_EXPIRED
        fresh = _job(job_id)
        assert fresh["status"] == "disabled" and fresh["stop_reason"] == L.STOP_EXPIRED
        assert fresh["until"] == "2026-01-02 00:00:00"
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "status"]
        assert audits and "expired" in (audits[0]["reason"] or "")

    async def test_cli_revoke_until_output(self, approval, capsys):
        job_id = await _create(max_runs=5, until="2027-03-31")
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-cli-until-rev",
        ))
        out = await _approve_renew(task, approval)
        rc = cli._handle_cron(SimpleNamespace(
            cron_action="revoke", grant_id=out["grant"]["id"],
            reason="revert", revoked_by="cli:ubuntu",
        ))
        assert rc == 0
        text = capsys.readouterr().out
        assert "Revoked grant" in text and "until=2027-03-31 23:59:59" in text
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"


class TestUpdateDirection:

    async def test_t22_agent_can_only_tighten_and_cannot_clear(self):
        job_id = await _create(until="2027-06-30")
        tighten = await _call(action="update", job_id=job_id, until="2027-03-31", reason="narrow")
        assert tighten["status"] == "updated"
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

        raise_out = await _call(action="update", job_id=job_id, until="2027-12-31")
        assert raise_out["status"] == "rejected" and raise_out["error"] == "until_raise_denied"
        clear_out = await _call(action="update", job_id=job_id, clear_until=True)
        assert clear_out["status"] == "rejected" and clear_out["error"] == "until_clear_denied"
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"

    @staticmethod
    def _update_args(job_id: str, **over) -> SimpleNamespace:
        base = dict(
            cron_action="update", job_id=job_id, name=None, schedule=None,
            script_command=None, prompt=None, skills=None, flow=None,
            story_binding=None, story_window=None, steps=None, max_runs=None,
            timeout=None, participation=None, agent_segment=None, handoff_format=None,
            delivery_target=None, origin=None, reaction=None, wake_budget=None,
            until=None, clear_until=False, changed_by="cli:ubuntu", reason="human edit",
        )
        base.update(over)
        return SimpleNamespace(**base)

    async def test_t22_human_cli_can_push_later_and_clear_with_audit(self, capsys):
        job_id = await _create(until="2027-03-31")

        rc = cli._handle_cron(self._update_args(job_id, until="2027-06-30", reason="later"))
        assert rc == 0
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "until"]
        assert audits[0]["changed_by"] == "cli:ubuntu"
        assert audits[0]["new_value"] == "2027-06-30 23:59:59"

        rc = cli._handle_cron(self._update_args(job_id, clear_until=True, reason="no deadline"))
        assert rc == 0
        fresh = _job(job_id)
        assert fresh["until"] is None and fresh["base_until"] is None
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "until"]
        assert audits[0]["new_value"] is None

    async def test_cli_renew_until_validates_flags(self, capsys):
        job_id = await _create(max_runs=5, until="2027-03-31")
        base = dict(
            cron_action="renew", job_id=job_id, kind="until", add_runs=None,
            until=None, review_days=None, request_id="", reason="",
            approved_by="cli:ubuntu", approved_by_name="Ubuntu",
        )
        # kind=until 缺 --until ⇒ 退出码 2
        assert cli._handle_cron(SimpleNamespace(**base)) == 2
        capsys.readouterr()
        # kind=extend 给 --until ⇒ 退出码 2
        bad = dict(base, kind="extend", add_runs=5, until="2027-06-30")
        assert cli._handle_cron(SimpleNamespace(**bad)) == 2
        capsys.readouterr()
        # --until 必须严格晚于当前 until
        not_later = dict(base, until="2027-03-31")
        assert cli._handle_cron(SimpleNamespace(**not_later)) == 2
        capsys.readouterr()
        assert _job(job_id)["until"] == "2027-03-31 23:59:59"
        assert L.list_grants(job_id) == []

    async def test_cli_renew_until_pushes_and_prints_prev(self, capsys):
        job_id = await _create(max_runs=5, until="2027-03-31")
        args = SimpleNamespace(
            cron_action="renew", job_id=job_id, kind="until", add_runs=None,
            until="2027-06-30", review_days=None, request_id="cli-until-1",
            reason="extend window", approved_by="cli:ubuntu", approved_by_name="Ubuntu",
        )
        assert cli._handle_cron(args) == 0
        out = capsys.readouterr().out
        assert "Renewed cron job" in out and "until=2027-06-30 23:59:59" in out
        assert _job(job_id)["until"] == "2027-06-30 23:59:59"
        grant = L.list_grants(job_id)[0]
        assert grant["kind"] == "until"
        assert grant["previous_until"] == "2027-03-31 23:59:59"
        assert grant["new_until"] == "2027-06-30 23:59:59"


class TestDisplaySurfaceA18:

    async def test_a18_summary_carries_until_and_derived_fields(self):
        job_id = await _create(max_runs=5, until="2027-03-31")
        shown = (await _call(action="show", job_id=job_id))["job"]
        assert shown["until"] == "2027-03-31 23:59:59"
        assert shown["estimated_stop_at"] == shown["estimated_exhaustion_at"]
        assert shown["stop_basis"] == "runs"

        listed = (await _call(action="list"))["jobs"][0]
        assert listed["until"] == "2027-03-31 23:59:59"
        assert listed["estimated_stop_at"] == shown["estimated_stop_at"]
        assert listed["stop_basis"] == "runs"

        # 把下一个槽位推到 until 之后 ⇒ 次数耗尽预估晚于 until ⇒ stop_basis=until
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = '2027-04-01 09:00:00' WHERE id = ?",
                (job_id,),
            )
        shown2 = (await _call(action="show", job_id=job_id))["job"]
        assert shown2["estimated_stop_at"] == "2027-03-31 23:59:59"
        assert shown2["stop_basis"] == "until"

    async def test_a18_cli_show_list_grants_render_until_columns(self, approval, capsys):
        job_id = await _create(max_runs=5, until="2027-03-31")
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="until", until="2027-06-30",
            request_id="req-a18",
        ))
        await _approve_renew(task, approval)

        assert cli._handle_cron(SimpleNamespace(cron_action="show", job_id=job_id)) == 0
        shown = capsys.readouterr().out
        assert "until" in shown and "estimated_stop_at" in shown and "stop_basis" in shown
        assert "2027-06-30 23:59:59" in shown

        assert cli._handle_cron(SimpleNamespace(cron_action="list")) == 0
        listed = capsys.readouterr().out
        assert "until=2027-06-30 23:59:59" in listed

        assert cli._handle_cron(
            SimpleNamespace(cron_action="grants", job_id=job_id, limit=10)
        ) == 0
        grants_out = capsys.readouterr().out
        assert "prev_until=2027-03-31 23:59:59" in grants_out
        assert "new_until=2027-06-30 23:59:59" in grants_out
