"""业务线分析接入复盘调度（批次 4 · E 线）—— 定向单测。

设计依据 · Design: docs/design/business-line.md §6.7（埋点纪律）/ §6.8（运行位置与开关）

本文件覆盖四条验收判据（E4）：

  1 门控生效    —— 非指定 profile 不跑（不读语料 / 不写收件箱 / 不打留痕）
  2 旁路生效    —— 分析器抛异常时**复盘主链路照常**，且失败与静默分得开
  3 三态留痕    —— ``skipped``（带原因）/ ``no-finding`` / ``ran`` 各一条（可查 + 可读）
  4 不自动回写  —— 跑完之后业务线 YAML **零字节改动**（回写唯一入口仍是 ``apply_suggestion``）

全程：假 adapter / 假 backend 式的**直调**（不启动任何服务、不发任何消息），
事件语料与 runtime.db / 收件箱全部落在 ``tmp_path``（绝不碰生产数据）。
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from shepherd.flow import business_line as BL
from shepherd.flow.business_line import BusinessLineHit
from shepherd.gateway import business_line_task as BLT
from shepherd.gateway import learning_task as lt
from shepherd.gateway import review_insight_inbox as ri
from shepherd.learning import business_line_analyzer as AN

ANALYZER_AGENT = AN.ANALYZER_AGENT_DEFAULT


# ── 语料构造：键集与事件模型**同源**（不另造字段）─────────────────────


def hit(**kw) -> dict:
    """一条事件行 —— 从 ``BusinessLineHit().to_dict()`` 出发，只覆盖取值。"""
    row = BusinessLineHit().to_dict()
    row.update(kw)
    return row


def _ts_ago(minutes: int = 1) -> str:
    """生产同款时间戳（``%Y-%m-%dT%H:%M:%S%z``）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - minutes * 60))


def _ts_ahead(seconds: int = 5) -> str:
    """略晚于「现在」的时间戳 —— 「水位线之后又有新事件」的造法。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + seconds))


def missed_msg(msg: str, *, chat: str = "c1", minutes: int = 1, version: str = "v1",
               ts: str = "") -> dict:
    """漏命中反问的落盘形态（``asked`` 且候选为空）。"""
    return hit(ts=ts or _ts_ago(minutes), profile="p", chat_id=chat, msg=msg, host="linux",
               candidates=[], decision="asked", chosen="", rule_version=version)


def selected_line(line: str, *, chat: str = "c1", minutes: int = 1, version: str = "v1") -> dict:
    return hit(ts=_ts_ago(minutes), profile="p", chat_id=chat, msg=line, host="linux",
               candidates=[{"line": line, "matched_by": line, "span": [0, 2],
                            "confidence": BL.CONFIDENCE_HIGH}],
               decision="selected", chosen=line, rule_version=version)


def none_row(*, minutes: int = 1, ts: str = "") -> dict:
    """未命中（未过弱信号闸）：既无归属也无候选 ⇒ 无归因、无建议。"""
    return hit(ts=ts or _ts_ago(minutes), profile="p", chat_id="c1", msg="随便聊聊",
               host="linux", candidates=[], decision="none", chosen="", rule_version="v1")


def auto_row(line: str = "ops-check", *, minutes: int = 1, outcome: str = BL.OUTCOME_UNKNOWN,
             chat: str = "c1") -> dict:
    """单命中自动归属的落盘形态（有归属 ⇒ 纠正率的分母上）。

    ``outcome`` 默认留白 —— 这正是**今天**生产语料的形态（无结局信号源，见设计 §十）。
    """
    return hit(ts=_ts_ago(minutes), profile="p", chat_id=chat, msg="运维检查", host="linux",
               candidates=[{"line": line, "matched_by": "运维检查", "span": [0, 4],
                            "confidence": BL.CONFIDENCE_HIGH}],
               decision="auto", chosen=line, outcome=outcome, rule_version="v1")


def alias_corpus() -> list[dict]:
    """三对「反问 → 用户确认」⇒ 稳定产出**一条补别名建议**（样本 3）。"""
    rows: list[dict] = []
    for _ in range(3):
        rows.append(missed_msg("日常维护"))
        rows.append(selected_line("ops-check"))
    return rows


# ── 隔离环境（绝不碰生产：SHEPHERD_HOME / runtime.db / 语料 / 收件箱全在 tmp_path）──


@pytest.fixture
def env(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime.db"
    sqlite3.connect(runtime).close()            # 空库即可（表由写入侧自愈）
    events = tmp_path / "events.jsonl"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_BUSINESS_LINE_EVENTS", str(events))
    monkeypatch.setenv(ri.ENV_DB_PATH, str(tmp_path / "inbox.db"))
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", str(runtime))
    return {"home": tmp_path, "runtime": str(runtime), "events": events,
            "inbox": str(tmp_path / "inbox.db")}


def _clock_rows(profile_id: str) -> list[dict]:
    """分析时钟事件行（可查的那半留痕）· rows of the analysis clock.

    表还没建（一次都没跑过）⇒ 空列表 —— 「没有行」本身就是那个事实。
    """
    conn = sqlite3.connect(BLT.runtime_db_path())
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, summary_json FROM learning_events"
            " WHERE event_type = ? AND profile_id = ? ORDER BY id",
            (BLT.ANALYSIS_CLOCK_EVENT, profile_id),
        ).fetchall()
    except sqlite3.OperationalError:      # 表未建 = 一条都没有
        return []
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            detail = json.loads(row["summary_json"] or "{}")
        except Exception:
            detail = {}
        out.append({"id": row["id"], "detail": detail})
    return out


def _trace_lines(out: str) -> list:
    return [ln for ln in out.splitlines() if "业务线留痕" in ln]


def _write_events(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _defs(tmp_path: Path) -> Path:
    """带注释的业务线定义（注释保留 + 零字节改动是本卡「不自动回写」的判据）。"""
    d = tmp_path / "defs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "ops-check.yaml").write_text(
        "# 注释不应丢失 · comment must survive\n"
        "key: ops-check\nname: 运维检查\nskeleton: ops-flow\n"
        "host_profiles: [linux]\ndefault_host: linux\n"
        "checklists:\n  linux:\n    - ops-check-linux-checklist\n"
        'tracking: full\ntrack_level: ""\npriority: 50\n',
        encoding="utf-8",
    )
    return d


# ══ E2 · 到点判据（纯函数：不读库、不写东西）═════════════════════════════


class TestTriggerCriterion:
    def test_no_new_events_skips_with_reason(self):
        d = BLT.decide_business_line_analysis(0, None, threshold=3)
        assert d.should_run is False
        assert d.reason == BLT.SKIP_NO_EVENTS

    def test_below_threshold_skips(self):
        d = BLT.decide_business_line_analysis(2, None, threshold=3)
        assert d.should_run is False
        assert d.reason == BLT.SKIP_BELOW_THRESHOLD
        assert d.new_events == 2 and d.threshold == 3

    def test_at_or_above_threshold_triggers(self):
        assert BLT.decide_business_line_analysis(3, None, threshold=3).should_run is True
        assert BLT.decide_business_line_analysis(9, None, threshold=3).reason == BLT.TRIGGER_TRIGGERED

    def test_no_time_throttle_because_the_tick_already_throttles(self):
        """判据里**没有** interval 层：刚分析完但又有 ≥3 条新事件 ⇒ 照跑。

        复盘那边另有一条「距上次 < interval ⇒ 节流」；这里刻意没有 —— 节流由复盘的
        6h tick 天然提供，再立一个 interval 就是给同一个事实造第二套时钟。
        """
        from datetime import datetime

        d = BLT.decide_business_line_analysis(
            3, datetime.now(), threshold=3      # 0 秒前刚分析过
        )
        assert d.should_run is True
        assert d.seconds_since_last_analysis == pytest.approx(0.0, abs=5)

    def test_threshold_layer_can_be_switched_off(self):
        """``threshold <= 0`` ⇒ 关掉阈值层（有新事件就分析），与复盘同语义。"""
        assert BLT.decide_business_line_analysis(1, None, threshold=0).should_run is True
        loose: Any = "很多"                      # 非法值 ⇒ 退回默认阈值门
        assert BLT.decide_business_line_analysis(3, None, threshold=loose).should_run is True
        assert BLT.decide_business_line_analysis(1, None, threshold=loose).should_run is False

    def test_nothing_is_reused_from_the_review_criterion(self):
        """两类判据**各有一处实现**：分析侧数事件，复盘侧数会话。"""
        assert BLT.decide_business_line_analysis is not lt.decide_review
        assert BLT.AnalysisDecision is not lt.ReviewDecision
        # 数的是两个不同的事实（误用同一个判据一眼可见）
        assert "new_event_count" in inspect.signature(
            BLT.decide_business_line_analysis
        ).parameters
        assert "new_session_count" in inspect.signature(lt.decide_review).parameters


class TestCountNewEvents:
    def test_first_run_counts_the_whole_corpus(self):
        """没有水位线 ⇒ 整份语料都算「新」（分析器读全量，无滑窗语义）。"""
        rows = [missed_msg("a"), missed_msg("b")]
        assert BLT.count_new_events(rows, None) == 2
        assert BLT.count_new_events([], None) == 0

    def test_counts_only_events_after_the_watermark(self):
        from datetime import datetime, timedelta

        rows = [missed_msg("old", minutes=120), missed_msg("new", minutes=1)]
        assert BLT.count_new_events(rows, datetime.now() - timedelta(minutes=60)) == 1

    def test_malformed_timestamp_counts_as_new(self):
        """坏行不计恩怨：宁可多跑一轮，不可因畸形时间戳丢素材。"""
        from datetime import datetime

        rows = [hit(ts="", decision="none"), hit(ts="不是时间", decision="none")]
        assert BLT.count_new_events(rows, datetime.now()) == 2


# ══ E2 · 水位线是自己的（一个事实一个来源）═════════════════════════════


class TestAnalysisClock:
    def test_watermark_roundtrip_and_own_event_type(self, env):
        assert BLT.analysis_watermark_at(ANALYZER_AGENT) is None
        row_id = BLT.record_analysis_tick(ANALYZER_AGENT, detail={"analyzed": 3})
        assert row_id
        assert BLT.analysis_watermark_at(ANALYZER_AGENT) is not None

        rows = _clock_rows(ANALYZER_AGENT)
        assert len(rows) == 1 and rows[0]["id"] == row_id
        assert rows[0]["detail"]["analyzed"] == 3

    def test_review_clock_does_not_move_it_and_vice_versa(self, env):
        """两条时钟**各读各的行**：复盘那一行不动分析水位线，反之亦然。"""
        lt.record_review_tick(ANALYZER_AGENT, detail={"interval_hours": 6})
        assert BLT.analysis_watermark_at(ANALYZER_AGENT) is None
        assert lt.review_watermark_at(ANALYZER_AGENT) is not None

        BLT.record_analysis_tick(ANALYZER_AGENT)
        assert BLT.analysis_watermark_at(ANALYZER_AGENT) is not None
        # 复盘水位线仍是它自己那一条（没有被分析行顶掉/混入）
        assert len(_clock_rows(ANALYZER_AGENT)) == 1
        assert len([r for r in _all_event_types(ANALYZER_AGENT)
                    if r == lt.REVIEW_CLOCK_EVENT]) == 1

    def test_outcome_is_amended_into_the_same_row(self, env):
        row_id = BLT.record_analysis_tick(ANALYZER_AGENT, detail={"analyzed": 5})
        run = BLT.AnalysisRun(outcome=BLT.OUTCOME_NO_FINDING, analyzed=5, tick_row=row_id)
        line = BLT.trace_analysis_outcome(ANALYZER_AGENT, run)
        assert "outcome=no-finding" in line

        detail = _clock_rows(ANALYZER_AGENT)[0]["detail"]
        assert detail["outcome"] == BLT.OUTCOME_NO_FINDING
        assert detail["analyzed"] == 5            # 先写的字段保留

    def test_unwritable_clock_still_leaves_the_readable_half(self, monkeypatch, capsys):
        """库不可写 ⇒ 可查的那半没有，但**给人看的那一行照打**。"""
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", "/nonexistent-dir/runtime.db")
        assert BLT.analysis_watermark_at(ANALYZER_AGENT) is None
        run = BLT.AnalysisRun(outcome=BLT.OUTCOME_SKIPPED, reason=BLT.SKIP_NO_EVENTS,
                              tick_row=None)
        line = BLT.trace_analysis_outcome(ANALYZER_AGENT, run)
        assert "outcome=skipped" in line and "业务线留痕" in line
        assert "业务线留痕" in capsys.readouterr().out


def _all_event_types(profile_id: str) -> list[str]:
    conn = sqlite3.connect(BLT.runtime_db_path())
    try:
        rows = conn.execute(
            "SELECT event_type FROM learning_events WHERE profile_id = ?", (profile_id,)
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


# ══ E1 · 门控（核心接入点）═══════════════════════════════════════════════


class TestGate:
    def test_other_profile_is_not_applicable_and_touches_nothing(self, env, capsys):
        """非指定者 ⇒ not-applicable：**不读语料、不写收件箱、不打留痕**。"""
        rows = alias_corpus()
        run = BLT.run_business_line_analysis("other-agent", events=rows)

        assert run.outcome == BLT.OUTCOME_NOT_APPLICABLE
        assert run.applicable is False
        assert run.reason == BLT.SKIP_NOT_DESIGNATED
        assert _trace_lines(capsys.readouterr().out) == []
        assert _clock_rows("other-agent") == []
        assert ri.pending_count("other-agent") == 0

    def test_not_applicable_carries_no_review_side_extra(self):
        """不接这条路径 ⇒ 复盘留痕里不捎带任何业务线字段（别人的行保持干净）。"""
        run = BLT.AnalysisRun(outcome=BLT.OUTCOME_NOT_APPLICABLE)
        assert run.to_trace_extra() == {}

    def test_designated_profile_runs(self, env):
        run = BLT.run_business_line_analysis(ANALYZER_AGENT, events=alias_corpus())
        assert run.outcome == BLT.OUTCOME_RAN
        assert run.analyzed == 6 and run.suggestions >= 1
        assert run.tick_row

    def test_gate_off_runs_nobody(self, env):
        """总开关关掉 ⇒ 连指定者也不跑（可关 · 可摘除）。"""
        (env["home"] / "defaults.yaml").write_text(
            "business_line:\n  analyzer:\n    enabled: false\n", encoding="utf-8"
        )
        run = BLT.run_business_line_analysis(
            ANALYZER_AGENT, events=alias_corpus(), base_dir=str(env["home"])
        )
        assert run.outcome == BLT.OUTCOME_NOT_APPLICABLE


# ══ E3 · 三态留痕 + 建议落点 + 不自动回写 ════════════════════════════════


class TestOutcomes:
    def test_skipped_reason_is_queryable_on_the_review_row(self, env, capsys):
        """态一：无新事件 ⇒ 跳过（带原因）；分析侧无自己的行，避免顶掉水位线。"""
        rows = [none_row(minutes=3), none_row(minutes=2), none_row(minutes=1)]
        first = BLT.run_business_line_analysis(ANALYZER_AGENT, events=rows)
        assert first.outcome == BLT.OUTCOME_NO_FINDING   # 首次运行：整份语料都算「新」
        capsys.readouterr()

        run2 = BLT.run_business_line_analysis(ANALYZER_AGENT, events=rows)
        assert run2.outcome == BLT.OUTCOME_SKIPPED
        assert run2.reason == BLT.SKIP_NO_EVENTS

        lines = _trace_lines(capsys.readouterr().out)
        assert len(lines) == 1 and "outcome=skipped" in lines[0]
        assert f"reason={BLT.SKIP_NO_EVENTS}" in lines[0]
        # 跳过不推水位线 ⇒ 只有第一轮那一行
        assert len(_clock_rows(ANALYZER_AGENT)) == 1
        # 但复盘那一行可以捎带它（可查的去处）
        assert run2.to_trace_extra()["business_line_outcome"] == BLT.OUTCOME_SKIPPED

    def test_no_finding_is_silent_but_recorded(self, env, capsys):
        """态二：跑了但没建议 ⇒ no-finding（按设计沉默，**不是**故障）。"""
        run = BLT.run_business_line_analysis(
            ANALYZER_AGENT, events=[none_row(minutes=1), none_row(minutes=2), none_row(minutes=3)]
        )
        assert run.outcome == BLT.OUTCOME_NO_FINDING
        assert run.analyzed == 3 and run.suggestions == 0

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "outcome=no-finding" in line and "outcome=failed" not in line
        assert _clock_rows(ANALYZER_AGENT)[0]["detail"]["outcome"] == BLT.OUTCOME_NO_FINDING
        assert ri.pending_count(ANALYZER_AGENT) == 0

    def test_unmeasurable_outcome_is_visible_in_the_trace(self, env, capsys):
        """D3 · 生产读数处：结局全 unknown ⇒ 留痕与 trace **明说「不可测」**。

        最要紧的一条：不看它，「跑了但没出建议」会被读成「一切正常」—— 而它真实的
        含义可能是「纠正率压根没有信号」（今天正是如此）。档位建议也据此不出。
        """
        run = BLT.run_business_line_analysis(
            ANALYZER_AGENT, events=[auto_row(minutes=3), auto_row(minutes=2), auto_row(minutes=1)]
        )

        assert run.correction_measurable is False
        detail = _clock_rows(ANALYZER_AGENT)[0]["detail"]
        assert detail["correction_rate_measurable"] is False        # 可查的那一半
        assert "纠正率不可测" in _trace_lines(capsys.readouterr().out)[0]   # 可读的那一半

    def test_measurable_corpus_is_not_marked_unmeasurable(self, env, capsys):
        """有结局信号 ⇒ 不写「不可测」（标注不许滥用，否则等于没标）。"""
        run = BLT.run_business_line_analysis(
            ANALYZER_AGENT,
            events=[auto_row(minutes=m, outcome="executed") for m in (3, 2, 1)],
        )

        assert run.correction_measurable is True
        assert _clock_rows(ANALYZER_AGENT)[0]["detail"]["correction_rate_measurable"] is True
        assert "纠正率不可测" not in _trace_lines(capsys.readouterr().out)[0]

    def test_ran_queues_suggestions_into_the_inbox(self, env, capsys):
        """态三：有建议 ⇒ ran；建议落在**复盘结论收件箱**（供智能体回注）。"""
        run = BLT.run_business_line_analysis(ANALYZER_AGENT, events=alias_corpus())

        assert run.outcome == BLT.OUTCOME_RAN
        assert run.findings >= 1 and run.suggestions >= 1
        assert run.queued_id

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "outcome=ran" in line and "suggestions=" in line

        pending = ri.take_pending(ANALYZER_AGENT)
        assert pending["total"] >= 1
        texts = [it["text"] for it in pending["items"]]
        assert all(it["kind"] == "suggestion" for it in pending["items"])
        # 文本自解释：说清「谁建议什么」+ **回写前提**（绝不自动回写）
        assert any("apply_suggestion" in t for t in texts), texts
        assert any("需人工确认" in t for t in texts), texts
        # 依据事件行可回溯（引用具体行号）
        assert any("依据事件行" in t for t in texts), texts

    def test_identical_suggestion_is_not_requeued(self, env, capsys):
        """同一句建议不重复入队（内容指纹）—— 但那一轮仍算 ran（产出过建议）。"""
        rows = alias_corpus()
        first = BLT.run_business_line_analysis(ANALYZER_AGENT, events=rows)
        assert first.queued_id
        capsys.readouterr()

        # 水位线之后又来了 3 条新事件（结论一模一样）⇒ 该跑还是跑，
        # 但指纹相同 ⇒ 不入队；「没入队」这件事要看得见（duplicates）
        fresh = [none_row(ts=_ts_ahead(5)), none_row(ts=_ts_ahead(6)), none_row(ts=_ts_ahead(7))]
        second = BLT.run_business_line_analysis(ANALYZER_AGENT, events=rows + fresh)
        assert second.outcome == BLT.OUTCOME_RAN
        assert second.queued_id is None
        assert second.duplicates >= 1
        assert ri.pending_count(ANALYZER_AGENT) == 1     # 只有第一轮那一批

    def test_rollback_suggestion_also_reaches_the_inbox(self, env, capsys):
        """验证层「效果为负」的回滚建议**有出口**（否则它谁也不到）。"""
        rows = (
            [_aliased_auto("v1")] * 3                                   # v1：命中率 100%
            + [missed_msg("巡检", version="v2")] * 4                    # v2：全没归属
        )
        run = BLT.run_business_line_analysis(ANALYZER_AGENT, events=rows)
        assert run.outcome == BLT.OUTCOME_RAN
        texts = [it["text"] for it in ri.take_pending(ANALYZER_AGENT)["items"]]
        assert any("rollback" in t and "回滚" in t for t in texts), texts
        assert any("拒绝 rollback" in t for t in texts), texts

    def test_no_writeback_touches_the_yaml(self, env, tmp_path, capsys):
        """态四（最要紧）：跑完之后业务线 YAML **零字节改动**。"""
        defs = _defs(tmp_path)
        before = (defs / "ops-check.yaml").read_bytes()

        run = BLT.run_business_line_analysis(
            ANALYZER_AGENT, events=alias_corpus(), dirs=[str(defs)]
        )
        assert run.outcome == BLT.OUTCOME_RAN
        assert (defs / "ops-check.yaml").read_bytes() == before
        # 也没有回写留痕（回写唯一入口仍是 apply_suggestion，本模块不碰它）
        assert not (Path(BLT.runtime_db_path()).parent / "business_line_trail.jsonl").exists()


def _aliased_auto(version: str) -> dict:
    return hit(ts="2026-10-11T20:00:00+0800", profile="p", chat_id="c1", msg="巡检",
               host="linux", candidates=[{"line": "ops-check", "matched_by": "巡检",
                                          "span": [0, 2], "confidence": BL.CONFIDENCE_HIGH}],
               decision="auto", chosen="ops-check", outcome="unknown", rule_version=version)


# ══ E4-2 · 旁路（分析失败不改写复盘主链路 / 与静默分得开）══════════════════


class TestBypass:
    def test_analyzer_exception_is_contained_and_traced(self, env, monkeypatch, capsys):
        """分析器抛异常 ⇒ ``failed`` 留痕；**不外抛**（调用方无需 try 也能活）。"""
        def boom(*a, **kw):
            raise RuntimeError("语料炸了")

        monkeypatch.setattr(AN, "analyze", boom)
        run = BLT.run_business_line_analysis(ANALYZER_AGENT, events=alias_corpus())

        assert run.outcome == BLT.OUTCOME_FAILED
        assert "语料炸了" in run.error
        line = _trace_lines(capsys.readouterr().out)[0]
        assert "outcome=failed" in line and "语料炸了" in line
        assert "outcome=no-finding" not in line      # 静默与故障分得开
        # 失败不推水位线 ⇒ 这批事件留给后面的轮次
        assert _clock_rows(ANALYZER_AGENT) == []

    def test_broken_clock_db_does_not_break_the_run(self, env, monkeypatch):
        """时钟库坏了 ⇒ 水位线读不到（首次运行语义），分析照跑、建议照入队。"""
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", "/nonexistent-dir/runtime.db")
        run = BLT.run_business_line_analysis(ANALYZER_AGENT, events=alias_corpus())
        assert run.outcome in (BLT.OUTCOME_RAN, BLT.OUTCOME_NO_FINDING)
        assert run.tick_row is None

    def test_delivery_failure_is_contained(self, env, monkeypatch, capsys):
        """收件箱写不进去也不外抛（建议落点同样是旁路）。"""
        def boom(*a, **kw):
            raise sqlite3.OperationalError("inbox down")

        monkeypatch.setattr(BLT.inbox, "deliver", boom)
        run = BLT.run_business_line_analysis(ANALYZER_AGENT, events=alias_corpus())
        assert run.outcome == BLT.OUTCOME_FAILED
        assert "inbox down" in run.error


# ══ 取值域完整性（查询 / 分流的前提）═══════════════════════════════════


class TestVocabulary:
    def test_outcome_vocabulary_is_complete_and_distinct(self):
        assert set(BLT.ANALYSIS_OUTCOMES) == {
            "ran", "no-finding", "skipped", "failed", "not-applicable",
        }
        assert len(set(BLT.ANALYSIS_OUTCOMES)) == 5
        assert BLT.OUTCOME_SKIPPED == lt.OUTCOME_SKIPPED       # 与复盘同名同义
        assert BLT.OUTCOME_NO_FINDING != lt.OUTCOME_NO_INSIGHT  # 但口径各说各的
