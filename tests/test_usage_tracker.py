"""Flow usage sidecar 测试 — .usage.json + 锁 + 3 埋点 + 静默降级。

L1/L2 ：
- 字段模型（hit/view/use/miss/last_* /chosen_over/state/pinned + type）
- 文件锁 read-modify-write（并发安全）
- 埋点：scan 命中 / 唯一采纳 / 多命中纠偏（chosen_over + miss）
- 静默降级：锁超时/写失败绝不抛异常
"""

from __future__ import annotations

import threading
from pathlib import Path

from shepherd.skills.usage_tracker import UsageTracker


def _mk(tmp_path) -> UsageTracker:
    """throttle=0：单测需要精确计数。"""
    return UsageTracker(path=str(tmp_path / ".usage.json"), throttle=0.0)


class TestHitRecording:
    def test_record_hits_increments_hit_and_view(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_hits(["coding-flow", "ops-flow"])
        tr.record_hits(["coding-flow"])

        data = tr.load()
        assert data["coding-flow"]["hit_count"] == 2
        assert data["coding-flow"]["view_count"] == 2
        assert data["coding-flow"]["use_count"] == 0
        assert data["coding-flow"]["type"] == "flow"
        assert data["coding-flow"]["state"] == "active"
        assert data["coding-flow"]["last_hit_at"]

    def test_record_hits_empty_is_noop(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_hits([])
        assert not (tmp_path / ".usage.json").exists()

    def test_record_use_increments_use_count(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_hits(["ops-flow"])
        tr.record_use("ops-flow")

        entry = tr.load()["ops-flow"]
        assert entry["hit_count"] == 1
        assert entry["use_count"] == 1
        assert entry["last_used_at"]


class TestArbitration:
    def test_chosen_over_and_loser_miss(self, tmp_path):
        """多命中纠偏：被选 flow use+chosen_over；落选 flow miss+1。"""
        tr = _mk(tmp_path)
        tr.record_use("coding-flow", beaten=["ops-flow", "test-flow"])

        data = tr.load()
        assert data["coding-flow"]["use_count"] == 1
        assert data["coding-flow"]["chosen_over"] == {"ops-flow": 1, "test-flow": 1}
        assert data["ops-flow"]["miss_count"] == 1
        assert data["ops-flow"]["last_miss_at"]
        assert data["test-flow"]["miss_count"] == 1

    def test_beaten_accumulates(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_use("coding-flow", beaten=["ops-flow"])
        tr.record_use("coding-flow", beaten=["ops-flow"])
        data = tr.load()
        assert data["coding-flow"]["use_count"] == 2
        assert data["coding-flow"]["chosen_over"] == {"ops-flow": 2}
        assert data["ops-flow"]["miss_count"] == 2

    def test_beaten_excludes_self(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_use("coding-flow", beaten=["coding-flow"])
        assert tr.load()["coding-flow"]["chosen_over"] == {}


class TestEnsureEntries:
    def test_ensure_seeds_without_clobber(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_use("coding-flow")
        tr.ensure_entries(["coding-flow", "ops-flow", "shepherd-story"], kind="flow")

        data = tr.load()
        assert data["coding-flow"]["use_count"] == 1  # 未覆盖已有计数
        assert data["ops-flow"]["use_count"] == 0
        assert data["shepherd-story"]["type"] == "flow"
        assert data["ops-flow"]["created_at"]

    def test_ensure_kind_skill(self, tmp_path):
        tr = _mk(tmp_path)
        tr.ensure_entries(["team-directory"], kind="skill")
        assert tr.load()["team-directory"]["type"] == "skill"


class TestLockAndConcurrency:
    def test_lock_file_created(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_hits(["coding-flow"])
        assert (tmp_path / ".usage.json.lock").exists()

    def test_concurrent_threads_no_lost_update(self, tmp_path):
        """并发 record_hits → 总数不丢（flock 串行化 read-modify-write）。"""
        tr = _mk(tmp_path)
        n_threads, per_thread = 4, 10
        barrier = threading.Barrier(n_threads)

        def _worker():
            barrier.wait()
            for _ in range(per_thread):
                tr.record_hits(["ops-flow"])

        threads = [threading.Thread(target=_worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert tr.load()["ops-flow"]["hit_count"] == n_threads * per_thread


class TestSilentDegradation:
    def test_write_failure_silent(self, tmp_path):
        """写失败（父路径是文件）→ 不抛异常。"""
        blocker = tmp_path / "blocker"
        blocker.write_text("i am a file", encoding="utf-8")
        tr = UsageTracker(path=str(blocker / "sub" / ".usage.json"), throttle=0.0)
        tr.record_hits(["coding-flow"])  # 必须静默
        tr.record_use("coding-flow")     # 必须静默

    def test_corrupt_file_silent(self, tmp_path):
        """.usage.json 损坏 → 读为空、写不崩。"""
        p = tmp_path / ".usage.json"
        p.write_text("{corrupt json!!!", encoding="utf-8")
        tr = UsageTracker(path=str(p), throttle=0.0)
        tr.record_hits(["coding-flow"])
        assert tr.load().get("coding-flow", {}).get("hit_count", 0) >= 0

    def test_get_missing_returns_none(self, tmp_path):
        tr = _mk(tmp_path)
        assert tr.get("nope") is None


# ── run_feishu 接线 · Wiring in _process_message（source assertion）────

class TestRunFeishuInstrumentationWiring:
    """引擎埋点已接入 run_feishu._process_message（AST 源码断言，不触发重 import）。"""

    _RUN_FEISHU: str | None = None

    @classmethod
    def _source(cls) -> str:
        if cls._RUN_FEISHU is None:
            import ast
            path = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
            raw = path.read_text(encoding="utf-8")
            tree = ast.parse(raw)
            proc = next(
                n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
            )
            cls._RUN_FEISHU = ast.get_source_segment(raw, proc)
        assert cls._RUN_FEISHU is not None
        return cls._RUN_FEISHU

    def test_scan_hit_instrumented(self):
        """scan 命中 → record_hits（每消息批量一次）。"""
        src = self._source()
        assert "_usage_tracker.record_hits(" in src
        assert "[fm.rule.target for fm in run_flow_matches]" in src

    def test_unique_use_instrumented(self):
        """唯一命中采纳 → record_use（带纠偏 losers 消费）。"""
        src = self._source()
        assert "_usage_tracker.record_use(" in src
        assert "_consume_pending_losers(chat_id, user_id, fm.rule.target)" in src

    def test_multi_hit_pending_recorded(self):
        """多命中 → 候选写入 _pending_flow_selection（用户澄清后记 miss/chosen_over）。"""
        src = self._source()
        assert "_pending_flow_selection[(chat_id, user_id)] =" in src

    def test_auto_story_derived_not_hardcoded(self):
        """AUTO_STORY_FLOWS / FLOW_SELECTOR_OPTIONS 由 enforcer 派生（不再手写集合）。"""
        full = Path(__file__).resolve().parents[1].joinpath(
            "src/shepherd/gateway/run_feishu.py"
        ).read_text(encoding="utf-8")
        assert "frozenset(enforcer.auto_story_flows)" in full
        assert "enforcer.build_flow_selector_options()" in full
        # 旧手写列表已删
        assert "coding-flow（编程）" not in full
