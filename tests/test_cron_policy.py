"""0.10.0 · #123 —— 调度策略纯函数（misfire / 重叠 / 抖动 / 资源锁名）单测。

覆盖 docs/design/scheduling.md「误点策略、重叠、命名资源锁与调度抖动」：

- 默认值逐项等于现状（``catch_up_once`` + 不限迟到 + ``queue`` + 0 抖动 + 无锁）；
- ``normalize_policy_fields`` 的枚举 / 范围 / 锁名校验与稳定拒绝码；
- ``effective_policy`` 把缺省 / 脏行归一成完整生效策略；
- ``missed_slots`` 逐槽回推（不除法）、按表达式（含月/日）正确计数、cap 有界；
- ``decide_misfire`` 三场景 + 普通轮；
- ``jitter_offset`` 确定性 / 有界 / 0 恒等于 0；
- ``next_run_with_policy`` 默认与 ``compute_next_run`` 逐字相同；
- ``parse_resource_locks`` 的 JSON 数组 / 逗号串 / list 形态与规范化。

纯函数、不碰 DB、不读时钟（``now`` 由测试传）。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest

from shepherd.cron import policy as P
from shepherd.cron import scheduler as S


# ── 默认值：逐项等于现状 ──────────────────────────────────────


class TestDefaults:

    def test_default_policy_matches_legacy_behaviour(self):
        assert P.DEFAULT_POLICY == {
            "misfire_policy": "catch_up_once",
            "max_lateness_seconds": None,
            "overlap_policy": "queue",
            "max_jitter_seconds": 0,
            "resource_locks": "[]",
        }

    def test_effective_policy_on_empty_row_is_all_defaults(self):
        eff = P.effective_policy({})
        assert eff["misfire_policy"] == "catch_up_once"
        assert eff["max_lateness_seconds"] is None
        assert eff["overlap_policy"] == "queue"
        assert eff["max_jitter_seconds"] == 0
        assert eff["next_run_jitter_seconds"] == 0
        assert eff["resource_locks"] == []

    def test_effective_policy_handles_none_and_dirty_values(self):
        eff = P.effective_policy(
            {
                "misfire_policy": "bogus",
                "overlap_policy": "",
                "max_lateness_seconds": -5,
                "max_jitter_seconds": 99999,
                "next_run_jitter_seconds": -3,
                "resource_locks": "not json",
            }
        )
        assert eff["misfire_policy"] == "catch_up_once"
        assert eff["overlap_policy"] == "queue"
        assert eff["max_lateness_seconds"] is None
        assert eff["max_jitter_seconds"] == P.MAX_JITTER_SECONDS_MAX
        assert eff["next_run_jitter_seconds"] == 0
        assert eff["resource_locks"] == []
        assert P.effective_policy(None)["resource_locks"] == []

    def test_effective_policy_reads_configured_values(self):
        eff = P.effective_policy(
            {
                "misfire_policy": "skip",
                "max_lateness_seconds": 300,
                "overlap_policy": "skip",
                "max_jitter_seconds": 30,
                "next_run_jitter_seconds": 7,
                "resource_locks": '["db","gpu"]',
            }
        )
        assert eff == {
            "misfire_policy": "skip",
            "max_lateness_seconds": 300,
            "overlap_policy": "skip",
            "max_jitter_seconds": 30,
            "next_run_jitter_seconds": 7,
            "resource_locks": ["db", "gpu"],
        }


# ── 校验 · normalize_policy_fields ────────────────────────────


class TestNormalizePolicyFields:

    def test_none_means_not_provided(self):
        assert P.normalize_policy_fields() == {}

    def test_valid_fields_round_trip(self):
        out = P.normalize_policy_fields(
            misfire_policy=" SKIP ",
            max_lateness_seconds="600",
            overlap_policy="Queue",
            max_jitter_seconds="15",
            resource_locks="gpu, db ,gpu",
        )
        assert out == {
            "misfire_policy": "skip",
            "max_lateness_seconds": 600,
            "overlap_policy": "queue",
            "max_jitter_seconds": 15,
            "resource_locks": '["db", "gpu"]',
        }

    def test_zero_lateness_means_unlimited(self):
        assert P.normalize_policy_fields(max_lateness_seconds=0)["max_lateness_seconds"] is None
        assert P.normalize_policy_fields(max_lateness_seconds="0")["max_lateness_seconds"] is None
        assert P.normalize_policy_fields(max_lateness_seconds="")["max_lateness_seconds"] is None

    @pytest.mark.parametrize("value", ["nope", "", "catchup", "SKIP_ONCE"])
    def test_bad_misfire_policy_code(self, value):
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(misfire_policy=value)
        assert exc.value.code == P.CODE_MISFIRE_POLICY_INVALID

    @pytest.mark.parametrize("value", ["nope", "replace", ""])
    def test_bad_overlap_policy_code(self, value):
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(overlap_policy=value)
        assert exc.value.code == P.CODE_OVERLAP_POLICY_INVALID

    @pytest.mark.parametrize("value", [-1, P.MAX_LATENESS_SECONDS_MAX + 1, "abc", 1.5, True])
    def test_bad_lateness_code(self, value):
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(max_lateness_seconds=value)
        assert exc.value.code == P.CODE_MAX_LATENESS_INVALID

    def test_lateness_upper_bound_accepted(self):
        out = P.normalize_policy_fields(max_lateness_seconds=P.MAX_LATENESS_SECONDS_MAX)
        assert out["max_lateness_seconds"] == P.MAX_LATENESS_SECONDS_MAX

    @pytest.mark.parametrize("value", [-1, P.MAX_JITTER_SECONDS_MAX + 1, "x", 2.5, True])
    def test_bad_jitter_code(self, value):
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(max_jitter_seconds=value)
        assert exc.value.code == P.CODE_MAX_JITTER_INVALID

    def test_jitter_bounds_accepted(self):
        assert P.normalize_policy_fields(max_jitter_seconds=0)["max_jitter_seconds"] == 0
        assert (
            P.normalize_policy_fields(max_jitter_seconds=P.MAX_JITTER_SECONDS_MAX)[
                "max_jitter_seconds"
            ]
            == P.MAX_JITTER_SECONDS_MAX
        )

    @pytest.mark.parametrize(
        "value",
        [
            "-bad",           # 不能以符号开头
            "has space",      # 不允许空格
            "sla/sh",         # 不允许斜杠
            "a" * 65,         # 超长（>64）
            [1, 2],           # 元素非字符串
            '["ok", "bad name"]',
        ],
    )
    def test_bad_resource_locks_code(self, value):
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(resource_locks=value)
        assert exc.value.code == P.CODE_RESOURCE_LOCKS_INVALID

    def test_resource_locks_bad_json_code(self):
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(resource_locks='["a", ')
        assert exc.value.code == P.CODE_RESOURCE_LOCKS_INVALID

    def test_resource_locks_too_many_rejected(self):
        names = [f"lock{i}" for i in range(P.MAX_RESOURCE_LOCKS + 1)]
        with pytest.raises(P.PolicyError) as exc:
            P.normalize_policy_fields(resource_locks=names)
        assert exc.value.code == P.CODE_RESOURCE_LOCKS_INVALID
        at_cap = [f"lock{i}" for i in range(P.MAX_RESOURCE_LOCKS)]
        out = P.normalize_policy_fields(resource_locks=at_cap)
        assert len(P.parse_resource_locks(out["resource_locks"])) == P.MAX_RESOURCE_LOCKS

    def test_resource_locks_empty_clears(self):
        for empty in ("", "[]", [], None):
            if empty is None:
                assert P.normalize_policy_fields(resource_locks=empty) == {}
            else:
                assert P.normalize_policy_fields(resource_locks=empty)["resource_locks"] == "[]"


# ── 锁名规范化 · parse_resource_locks ─────────────────────────


class TestParseResourceLocks:

    def test_json_array_dedupes_and_sorts(self):
        assert P.parse_resource_locks('["gpu", "db", "gpu"]') == ["db", "gpu"]

    def test_comma_string_and_list_forms(self):
        assert P.parse_resource_locks("gpu, db ,") == ["db", "gpu"]
        assert P.parse_resource_locks(["gpu", "db"]) == ["db", "gpu"]

    def test_empty_forms(self):
        assert P.parse_resource_locks(None) == []
        assert P.parse_resource_locks("") == []
        assert P.parse_resource_locks("   ") == []
        assert P.parse_resource_locks("[]") == []
        assert P.parse_resource_locks(["", "  "]) == []

    def test_allowed_name_shapes(self):
        names = ["a", "A1", "job-1", "job_1", "job.1", "job:1", "x" * 64]
        assert P.parse_resource_locks(names) == sorted(names)

    def test_locks_to_json_is_stable(self):
        assert P.locks_to_json(["b", "a", "b"]) == '["a", "b"]'
        assert P.locks_to_json([]) == "[]"


# ── 槽位回溯 · missed_slots ───────────────────────────────────


class TestMissedSlots:

    def test_three_minutely_slots(self):
        due = datetime(2026, 1, 1, 10, 0, 0)
        now = due + timedelta(minutes=2, seconds=30)
        info = P.missed_slots("* * * * *", due, now)
        assert info["missed_count"] == 3  # 10:00 / 10:01 / 10:02
        assert info["first_missed_at"] == "2026-01-01 10:00:00"
        assert info["last_missed_at"] == "2026-01-01 10:02:00"
        assert info["capped"] is False

    def test_slot_equal_to_now_is_counted(self):
        due = datetime(2026, 1, 1, 10, 0, 0)
        info = P.missed_slots("* * * * *", due, datetime(2026, 1, 1, 10, 3, 0))
        assert info["missed_count"] == 4  # 10:00 / 10:01 / 10:02 / 10:03（≤ now）

    def test_due_equals_now_counts_one(self):
        due = datetime(2026, 1, 1, 10, 0, 0)
        info = P.missed_slots("* * * * *", due, due)
        assert info["missed_count"] == 1
        assert info["last_missed_at"] == "2026-01-01 10:00:00"

    def test_future_due_counts_zero(self):
        due = datetime(2026, 1, 1, 10, 0, 0)
        info = P.missed_slots("* * * * *", due, due - timedelta(minutes=1))
        assert info == {
            "missed_count": 0,
            "first_missed_at": None,
            "last_missed_at": None,
            "capped": False,
        }

    def test_hourly_schedule_counts_slots_not_ratio(self):
        due = datetime(2026, 1, 1, 8, 0, 0)
        now = datetime(2026, 1, 1, 10, 30, 0)
        info = P.missed_slots("0 * * * *", due, now)
        assert info["missed_count"] == 3  # 08:00 / 09:00 / 10:00
        assert info["last_missed_at"] == "2026-01-01 10:00:00"

    def test_monthly_schedule_uses_expression(self):
        due = datetime(2026, 1, 15, 3, 0, 0)
        now = datetime(2026, 4, 20, 0, 0, 0)
        info = P.missed_slots("0 3 15 * *", due, now)
        assert info["missed_count"] == 4  # 1/15 → 2/15 → 3/15 → 4/15
        assert info["last_missed_at"] == "2026-04-15 03:00:00"

    def test_cap_stops_loop_and_flags(self):
        due = datetime(2026, 1, 1, 0, 0, 0)
        now = due + timedelta(days=10)
        info = P.missed_slots("* * * * *", due, now, cap=5)
        assert info["missed_count"] == 5
        assert info["capped"] is True
        assert info["first_missed_at"] == "2026-01-01 00:00:00"

    def test_default_cap_is_bounded(self):
        due = datetime(2026, 1, 1, 0, 0, 0)
        now = due + timedelta(days=30)
        info = P.missed_slots("* * * * *", due, now)
        assert info["missed_count"] == P.MISSED_SLOTS_CAP
        assert info["capped"] is True

    def test_accepts_string_timestamps(self):
        info = P.missed_slots(
            "* * * * *", "2026-01-01 10:00:00", "2026-01-01 10:02:00"
        )
        assert info["missed_count"] == 3

    def test_bad_expression_falls_back_to_single_slot(self):
        info = P.missed_slots("not a cron", "2026-01-01 10:00:00", "2026-01-01 11:00:00")
        assert info["missed_count"] == 1
        assert info["capped"] is False

    def test_unparseable_due_raises(self):
        with pytest.raises(P.PolicyError):
            P.missed_slots("* * * * *", "bogus", "2026-01-01 10:00:00")


# ── 误点决策 · decide_misfire ─────────────────────────────────


def _job(**kw):
    base = {
        "id": "job-1",
        "schedule": "* * * * *",
        "next_run_at": "2026-01-01 10:00:00",
    }
    base.update(kw)
    return base


class TestDecideMisfire:

    NOW = datetime(2026, 1, 1, 10, 2, 30)  # 错过 10:00 / 10:01 / 10:02 三个槽位

    def test_catch_up_once_runs_once_and_skips_rest(self):
        d = P.decide_misfire(_job(), self.NOW)
        assert d["action"] == "run"
        assert d["skip_reason"] == "misfire_catch_up"
        assert d["missed_count"] == 3
        assert d["skipped_count"] == 2
        assert d["scheduled_for"] == "2026-01-01 10:00:00"
        assert d["lateness_seconds"] == 150
        assert d["capped"] is False

    def test_window_exceeded_skips_all(self):
        d = P.decide_misfire(_job(max_lateness_seconds=60), self.NOW)
        assert d["action"] == "skip"
        assert d["skip_reason"] == "misfire_window_exceeded"
        assert d["missed_count"] == 3
        assert d["skipped_count"] == 3

    def test_window_within_bound_still_catches_up(self):
        d = P.decide_misfire(_job(max_lateness_seconds=300), self.NOW)
        assert d["action"] == "run"
        assert d["skip_reason"] == "misfire_catch_up"
        assert d["skipped_count"] == 2

    def test_window_boundary_is_inclusive(self):
        d = P.decide_misfire(_job(max_lateness_seconds=150), self.NOW)
        assert d["action"] == "run", "lateness == window 不超出窗口（strict >）"

    def test_skip_policy_skips_everything(self):
        d = P.decide_misfire(_job(misfire_policy="skip"), self.NOW)
        assert d["action"] == "skip"
        assert d["skip_reason"] == "misfire_skip"
        assert d["missed_count"] == 3
        assert d["skipped_count"] == 3

    def test_skip_policy_runs_on_normal_due(self):
        """``misfire_policy=skip`` + ``missed_count=1``（正常按时到期）⇒ 照常执行。

        ``missed_slots`` 把 ``due_at`` 本身算进计数 ⇒ 按时到期就是 ``missed_count=1``；
        只有真的错过后续槽位（``missed_count > 1``）才放弃。修复前这里恒 skip。
        """
        now = datetime(2026, 1, 1, 10, 0, 5)
        d = P.decide_misfire(_job(misfire_policy="skip"), now)
        assert d["action"] == "run"
        assert d["skip_reason"] is None
        assert d["missed_count"] == 1
        assert d["skipped_count"] == 0
        assert d["scheduled_for"] == "2026-01-01 10:00:00"

    def test_skip_policy_single_missed_slot_is_still_on_time(self):
        """迟到但不跨下一个槽位 ⇒ 仍是 ``missed_count=1``，skip 策略不跳过。"""
        due = _job(schedule="0 * * * *", misfire_policy="skip")
        d = P.decide_misfire(due, datetime(2026, 1, 1, 10, 20, 0))
        assert d["missed_count"] == 1
        assert d["lateness_seconds"] == 1200
        assert d["action"] == "run"
        assert d["skipped_count"] == 0

    def test_skip_policy_skips_only_when_following_slots_missed(self):
        """``missed_count > 1``（10:00 与 11:00 两个槽位都过了）才 ``misfire_skip``。"""
        job = _job(schedule="0 * * * *", misfire_policy="skip")
        d = P.decide_misfire(job, datetime(2026, 1, 1, 11, 0, 5))
        assert d["missed_count"] == 2
        assert d["action"] == "skip"
        assert d["skip_reason"] == "misfire_skip"
        assert d["skipped_count"] == 2

    def test_skip_policy_still_checks_max_lateness_window(self):
        """``missed_count=1`` 不因 skip 策略跳过，但显式窗口超窗仍按 window 跳过。"""
        job = _job(schedule="0 * * * *", misfire_policy="skip", max_lateness_seconds=60)
        d = P.decide_misfire(job, datetime(2026, 1, 1, 10, 20, 0))
        assert d["missed_count"] == 1
        assert d["action"] == "skip"
        assert d["skip_reason"] == "misfire_window_exceeded"
        assert d["skipped_count"] == 1

    def test_window_exceeded_wins_over_skip_policy(self):
        """窗口先判：两者都配置且都命中 ⇒ ``misfire_window_exceeded``。"""
        job = _job(misfire_policy="skip", max_lateness_seconds=60)
        d = P.decide_misfire(job, self.NOW)
        assert d["action"] == "skip"
        assert d["skip_reason"] == "misfire_window_exceeded"
        assert d["missed_count"] == 3
        assert d["skipped_count"] == 3

    def test_on_time_job_is_a_normal_exec(self):
        now = datetime(2026, 1, 1, 10, 0, 5)
        d = P.decide_misfire(_job(), now)
        assert d["action"] == "run"
        assert d["missed_count"] == 1
        assert d["skipped_count"] == 0
        assert d["skip_reason"] is None
        assert d["lateness_seconds"] == 5

    def test_future_slot_runs_with_zero_missed(self):
        d = P.decide_misfire(_job(next_run_at="2026-01-01 12:00:00"), self.NOW)
        assert d["action"] == "run"
        assert d["missed_count"] == 0
        assert d["skipped_count"] == 0

    def test_dirty_due_at_does_not_loop_forever(self):
        d = P.decide_misfire(_job(next_run_at="bogus"), self.NOW)
        assert d["action"] == "run"
        assert d["skipped_count"] == 0

    def test_explicit_due_at_overrides_job_field(self):
        d = P.decide_misfire(
            _job(next_run_at="2026-01-01 09:00:00"),
            self.NOW,
            due_at="2026-01-01 10:01:00",
        )
        assert d["missed_count"] == 2  # 10:01 / 10:02
        assert d["scheduled_for"] == "2026-01-01 10:01:00"

    def test_bad_now_raises(self):
        with pytest.raises(P.PolicyError):
            P.decide_misfire(_job(), "not-a-time")


# ── 抖动 · jitter_offset / next_run_with_policy ───────────────


class TestJitter:

    def test_zero_jitter_bound_is_always_zero(self):
        for max_jitter in (0, -1):
            assert P.jitter_offset("job-1", "2026-01-01 10:00:00", max_jitter) == 0

    def test_offset_is_deterministic_and_bounded(self):
        base = "2026-01-01 10:00:00"
        first = P.jitter_offset("job-1", base, 60)
        assert first == P.jitter_offset("job-1", base, 60)
        assert 0 <= first <= 60

        # 与文档公式一致：sha256(f"{job_id}:{base_slot}") 前 4 字节取模 max_jitter+1
        digest = hashlib.sha256(f"job-1:{base}".encode("utf-8")).digest()
        assert first == int.from_bytes(digest[:4], "big") % 61

    def test_different_jobs_or_slots_get_independent_offsets(self):
        base = "2026-01-01 10:00:00"
        offsets = {
            P.jitter_offset(f"job-{i}", base, 300) for i in range(20)
        }
        assert len(offsets) > 1
        assert {P.jitter_offset("job-1", f"2026-01-01 10:{m:02d}:00", 300) for m in range(10)}.__len__() > 1

    def test_shift_slot(self):
        assert P.shift_slot("2026-01-01 10:00:00", 45) == "2026-01-01 10:00:45"
        with pytest.raises(P.PolicyError):
            P.shift_slot("bogus", 1)

    def test_next_run_zero_jitter_equals_legacy(self):
        base = datetime(2026, 1, 1, 10, 0, 5)
        job = _job(max_jitter_seconds=0)
        legacy = S.compute_next_run("* * * * *", base=base)
        nxt, jitter = P.next_run_with_policy(job, base=base)
        assert (nxt, jitter) == (legacy, 0)

    def test_next_run_with_jitter_is_deterministic_and_within_bound(self):
        base = datetime(2026, 1, 1, 10, 0, 5)
        job = _job(max_jitter_seconds=45)
        first = P.next_run_with_policy(job, base=base)
        assert first == P.next_run_with_policy(job, base=base)
        baseline = S.compute_next_run("* * * * *", base=base)
        assert first[0] == P.shift_slot(baseline, first[1])
        assert 0 <= first[1] <= 45

    def test_next_run_jitter_lands_in_configured_day_slot(self):
        """抖动只在基准槽之后加偏移 —— 不会把任务提前到未来槽之前。"""
        base = datetime(2026, 1, 1, 10, 0, 5)
        job = _job(max_jitter_seconds=300)
        nxt, jitter = P.next_run_with_policy(job, base=base)
        baseline = datetime.strptime(S.compute_next_run("* * * * *", base=base), "%Y-%m-%d %H:%M:%S")
        got = datetime.strptime(nxt, "%Y-%m-%d %H:%M:%S")
        assert (got - baseline).total_seconds() == jitter
