"""Flow usage sidecar 测试 — .usage.json + 锁 + 埋点 + 静默降级（批次 2 改名后）。

L1/L2 规格：
- 字段模型（hit/use/load/rejected/missed/last_* /adopted_over/state/pinned + type）
- 文件锁 read-modify-write（并发安全）
- 埋点：scan 命中 / 采纳 / 落选（rejected + adopted_over）/ 漏命中（missed）
- 写入方**缺键则补**（老条目不被静默截断）
- 静默降级：锁超时/写失败绝不抛异常

设计依据：docs/design/business-line.md §七（命名一致性）· §6.7（埋点纪律：字段非哑）
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from shepherd.skills.usage_tracker import UsageTracker

# 旧名（旧数据读取兼容用例用；生产 .usage.json 里真实存在 ⇒ 只能迁移，不能截断）。
# 🔴 本文件出现旧名是**刻意的**：改名纪律要求「配套旧数据读取兼容」（设计 §七），
#    兼容路径必须用旧名构造样例，否则这条用例根本测不到真实数据形态。
LEGACY_MISS = "miss_count"
LEGACY_OVER = "chosen_over"
LEGACY_VIEW = "view_count"
LEGACY_LAST_MISS = "last_miss_at"


def _mk(tmp_path) -> UsageTracker:
    """throttle=0：单测需要精确计数。"""
    return UsageTracker(path=str(tmp_path / ".usage.json"), throttle=0.0)


class TestHitRecording:
    def test_record_scan_hits_increments_hit_only(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_scan_hits(["coding-flow", "ops-flow"])
        tr.record_scan_hits(["coding-flow"])

        data = tr.load()
        assert data["coding-flow"]["hit_count"] == 2
        assert data["coding-flow"]["use_count"] == 0
        assert data["coding-flow"]["type"] == "flow"
        assert data["coding-flow"]["state"] == "active"
        assert data["coding-flow"]["last_hit_at"]
        # 「显式查看」的镜像字段已删（名实不符 ⇒ 不留中间态）
        assert LEGACY_VIEW not in data["coding-flow"]

    def test_record_scan_hits_empty_is_noop(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_scan_hits([])
        assert not (tmp_path / ".usage.json").exists()

    def test_record_adoption_increments_use_count(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_scan_hits(["ops-flow"])
        tr.record_adoption("ops-flow")

        entry = tr.load()["ops-flow"]
        assert entry["hit_count"] == 1
        assert entry["use_count"] == 1
        assert entry["last_used_at"]


class TestArbitration:
    def test_adopted_over_and_loser_rejected(self, tmp_path):
        """多命中纠偏：被选 flow use+adopted_over；落选 flow rejected_count+1。"""
        tr = _mk(tmp_path)
        tr.record_adoption("coding-flow", rejected=["ops-flow", "test-flow"])

        data = tr.load()
        assert data["coding-flow"]["use_count"] == 1
        assert data["coding-flow"]["adopted_over"] == {"ops-flow": 1, "test-flow": 1}
        assert data["ops-flow"]["rejected_count"] == 1
        assert data["ops-flow"]["last_rejected_at"]
        assert data["test-flow"]["rejected_count"] == 1
        # 落选 ≠ 漏命中（两个字段分开记，不复用）
        assert data["ops-flow"]["missed_count"] == 0

    def test_rejected_accumulates(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_adoption("coding-flow", rejected=["ops-flow"])
        tr.record_adoption("coding-flow", rejected=["ops-flow"])
        data = tr.load()
        assert data["coding-flow"]["use_count"] == 2
        assert data["coding-flow"]["adopted_over"] == {"ops-flow": 2}
        assert data["ops-flow"]["rejected_count"] == 2

    def test_rejected_excludes_self(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_adoption("coding-flow", rejected=["coding-flow"])
        assert tr.load()["coding-flow"]["adopted_over"] == {}


class TestMissedRecording:
    """漏命中（反问补回）—— 别名生长的直接燃料（设计 §6.3 / §6.5 建议 1）。"""

    def test_record_missed_counts_and_timestamps(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_missed(["ops-check"], kind="business-line")
        entry = tr.load()["ops-check"]
        assert entry["missed_count"] == 1
        assert entry["last_missed_at"]
        assert entry["type"] == "business-line"

    def test_missed_does_not_touch_adoption_counters(self, tmp_path):
        """漏命中 ≠ 采纳 ≠ 落选：三个口径互不覆盖。"""
        tr = _mk(tmp_path)
        tr.record_missed(["ops-check"], kind="business-line")
        entry = tr.load()["ops-check"]
        assert entry["use_count"] == 0
        assert entry["hit_count"] == 0
        assert entry["rejected_count"] == 0

    def test_record_missed_empty_is_noop(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_missed([])
        assert not (tmp_path / ".usage.json").exists()


class TestEnsureEntries:
    def test_ensure_seeds_without_clobber(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_adoption("coding-flow")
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

    def test_ensure_fills_missing_keys_on_existing_entry(self, tmp_path):
        """**缺键则补**：老条目（写在字段扩充之前）补齐缺失列，不覆盖已有值。

        旧实现只在「条目缺失」时建默认值 ⇒ 老条目永远缺列（读出来像「恒为空」）。
        """
        p = tmp_path / ".usage.json"
        p.write_text(
            json.dumps({"old-flow": {"type": "flow", "use_count": 7, "hit_count": 3}}),
            encoding="utf-8",
        )
        tr = UsageTracker(path=str(p), throttle=0.0)
        tr.ensure_entries(["old-flow"])

        entry = tr.load()["old-flow"]
        assert entry["use_count"] == 7            # 已有计数不被动
        assert entry["hit_count"] == 3
        assert entry["rejected_count"] == 0       # 缺键补齐
        assert entry["missed_count"] == 0
        assert entry["adopted_over"] == {}
        assert entry["last_loaded_at"] == ""
        assert entry["pinned"] is False
        assert entry["created_at"]                 # 缺则补（不知道就不假装知道）

    def test_legacy_names_migrated_not_truncated(self, tmp_path):
        """旧数据读取兼容：旧名计数**迁移**到新名，旧名不再写出（设计 §七）。

        旧名在生产库的 .usage.json 里真实存在 ⇒ 删掉映射等于把历史计数**静默清零**
        （设计明令「改名需配套旧数据读取兼容，不做静默截断」）。
        """
        p = tmp_path / ".usage.json"
        p.write_text(
            json.dumps({
                "ops-flow": {
                    "type": "flow",
                    "hit_count": 4,
                    "use_count": 1,
                    LEGACY_MISS: 3,
                    LEGACY_LAST_MISS: "2026-01-01T00:00:00+0800",
                    LEGACY_OVER: {"coding-flow": 3},
                    LEGACY_VIEW: 4,
                }
            }),
            encoding="utf-8",
        )
        tr = UsageTracker(path=str(p), throttle=0.0)
        tr.record_scan_hits(["ops-flow"])
        entry = tr.load()["ops-flow"]

        assert entry["hit_count"] == 5              # 新名继续累加
        assert entry["rejected_count"] == 3         # 旧 miss_count ⇒ 落选（迁移不丢）
        assert entry["last_rejected_at"] == "2026-01-01T00:00:00+0800"
        assert entry["adopted_over"] == {"coding-flow": 3}
        assert LEGACY_MISS not in entry             # 旧名不再落盘（不留中间态）
        assert LEGACY_OVER not in entry
        assert LEGACY_LAST_MISS not in entry
        assert LEGACY_VIEW not in entry             # 镜像字段直接丢弃（无信息量）


class TestLockAndConcurrency:
    def test_lock_file_created(self, tmp_path):
        tr = _mk(tmp_path)
        tr.record_scan_hits(["coding-flow"])
        assert (tmp_path / ".usage.json.lock").exists()

    def test_concurrent_threads_no_lost_update(self, tmp_path):
        """并发 record_scan_hits → 总数不丢（flock 串行化 read-modify-write）。"""
        tr = _mk(tmp_path)
        n_threads, per_thread = 4, 10
        barrier = threading.Barrier(n_threads)

        def _worker():
            barrier.wait()
            for _ in range(per_thread):
                tr.record_scan_hits(["ops-flow"])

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
        tr.record_scan_hits(["coding-flow"])   # 必须静默
        tr.record_adoption("coding-flow")      # 必须静默
        tr.record_missed(["coding-flow"])      # 必须静默

    def test_corrupt_file_silent(self, tmp_path):
        """.usage.json 损坏 → 读为空、写不崩。"""
        p = tmp_path / ".usage.json"
        p.write_text("{corrupt json!!!", encoding="utf-8")
        tr = UsageTracker(path=str(p), throttle=0.0)
        tr.record_scan_hits(["coding-flow"])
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
        """scan 命中 → record_scan_hits（每消息批量一次）。"""
        src = self._source()
        assert "_usage_tracker.record_scan_hits(" in src
        assert "[fm.rule.target for fm in run_flow_matches]" in src

    def test_unique_use_instrumented(self):
        """唯一命中采纳 → record_adoption（带纠偏 rejected 消费）。"""
        src = self._source()
        assert "_usage_tracker.record_adoption(" in src
        assert "rejected=_consume_pending_losers(chat_id, user_id, fm.rule.target)" in src

    def test_implicit_load_instrumented(self):
        """隐式加载 → record_implicit_load（列清单 ≠ 加载）。"""
        full = Path(__file__).resolve().parents[1].joinpath(
            "src/shepherd/gateway/run_feishu.py"
        ).read_text(encoding="utf-8")
        assert "_usage_tracker.record_implicit_load([skill_name], kind=kind)" in full

    def test_multi_hit_pending_recorded(self):
        """多命中 → 候选写入 _pending_flow_selection（用户澄清后记 rejected/adopted_over）。"""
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
