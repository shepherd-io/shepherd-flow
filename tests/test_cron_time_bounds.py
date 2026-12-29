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

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from shepherd.cron import scheduler as S
from shepherd.cron import storage as ST
from shepherd.cron import time_bounds as TB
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
