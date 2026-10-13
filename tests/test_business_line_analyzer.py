"""业务线成长闭环（归因分析器）—— 批次 3a 验收单测。

设计依据 · Design: docs/design/business-line.md
  §6.3 三类负样本（落选 / 误命中 / 漏命中）
  §6.4 指标定义（**不用「所有消息」当分母**）
  §6.5 归因与建议（只出建议；每条挂证据；阈值门）
  §6.6 回写、验证与置信档（留痕 · rule_version 可回溯 · 效果为负要报）
  §6.8 运行位置与开关（可开关 + 指定执行者，默认牧羊人）

硬约束逐条对应：
  1 不另造字段      —— 语料行键集恒等于 ``BusinessLineHit.to_dict()``
  2 证据说话        —— 空证据的结论构造即抛（``_finding``）
  3 回写必须人工确认 —— ``apply_suggestion(confirmed_by="")`` 拒写、零字节改动
  4 留痕可回溯      —— trail 记 建议/依据事件/确认人/改前改后/rule_version
  5 不越界          —— rollback 明确拒绝（人工动作）；ownership **解禁**（批次 3b 落地）
  6 只读旧件        —— 命名统一 ``track_level``（源码里不出现 ``maturity``）
  边界             —— 空语料、坏行、缺文件三种都不许炸
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shepherd.flow import business_line as BL
from shepherd.flow.business_line import BusinessLineHit
from shepherd.flow.business_line_events import BusinessLineEventLog
from shepherd.learning import business_line_analyzer as AN

# ── 构造语料：键集与事件模型**同源**（不另造字段）──────────────────────


def hit(**kw) -> dict:
    """一条事件行 —— 从 ``BusinessLineHit().to_dict()`` 出发，只覆盖取值。"""
    row = BusinessLineHit().to_dict()
    row.update(kw)
    return row


def cand(line: str, matched_by: str = "", span=(0, 2), confidence: str = BL.CONFIDENCE_HIGH) -> dict:
    return {"line": line, "matched_by": matched_by or line, "span": list(span), "confidence": confidence}


def auto(line, *, msg="", host="linux", outcome="unknown", version="v1", chat="c1", confidence=BL.CONFIDENCE_HIGH):
    return hit(
        ts="2026-10-11T20:00:00+0800", profile="p", chat_id=chat, msg=msg, host=host,
        candidates=[cand(line, confidence=confidence)], decision="auto", chosen=line,
        outcome=outcome, rule_version=version,
    )


def asked_miss(*, msg="", host="linux", version="v1", chat="c1"):
    """漏命中反问的落盘形态：``decision == asked`` 且候选为空。"""
    return hit(ts="t", profile="p", chat_id=chat, msg=msg, host=host, candidates=[],
               decision="asked", chosen="", rule_version=version)


def asked_multi(a, b, *, version="v1", chat="c1"):
    return hit(ts="t", profile="p", chat_id=chat, msg="做一次巡检", host="linux",
               candidates=[cand(a), cand(b)], decision="asked", chosen="", rule_version=version)


def selected(line, rejected, *, version="v1", chat="c1", cands=None):
    return hit(ts="t", profile="p", chat_id=chat, msg=line, host="linux",
               candidates=cands if cands is not None else [cand(line)] + [cand(x) for x in rejected],
               decision="selected", chosen=line, rejected=list(rejected), rule_version=version)


def _defs(tmp_path: Path, *, hosts=("linux",), checklists=None, aliases=()):
    """写一份带注释的业务线定义（注释保留是回写测试的判据之一）。"""
    d = tmp_path / "defs"
    d.mkdir(parents=True, exist_ok=True)
    ck = ""
    if checklists:
        ck = "checklists:\n" + "".join(
            f"  {h}:\n" + "".join(f"    - {n}\n" for n in names) for h, names in checklists.items()
        )
    al = ""
    if aliases:
        al = "aliases:\n" + "".join(f"  - {a}\n" for a in aliases)
    (d / "ops-check.yaml").write_text(
        "# 注释不应丢失 · comment must survive\n"
        f"key: ops-check\nname: 运维检查\nskeleton: ops-flow\n"
        f"host_profiles: [{', '.join(hosts)}]\ndefault_host: {hosts[0]}\n"
        f"{ck}tracking: full\ntrack_level: \"\"\n{al}priority: 50\n",
        encoding="utf-8",
    )
    return d


# ══ C1 · 归因（读的腿）══════════════════════════════════════════════════


class TestAttribution:
    def test_row_keyset_is_the_event_model(self):
        """硬约束 1：构造语料与事件模型**同源**（避免「命中 A、分析到 B」）。"""
        from shepherd.flow.business_line_events import hit_keys

        assert tuple(hit().keys()) == hit_keys()

    def test_missed_is_asked_without_candidates_and_carries_original_text(self):
        rows = [asked_miss(msg="需要做一次日常维护") for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        finding = next(f for f in report.findings if f.kind == AN.ATTR_MISSED)
        assert len(finding.evidence) == 3
        ev = finding.evidence[0]
        assert ev.msg == "需要做一次日常维护"          # 原话（别名挖掘的唯一依据）
        assert ev.matched_by == "" and ev.span == AN.NO_SPAN   # 没有词面 = 缺口本身
        assert ev.rule_version == "v1"                # 版本可回溯

    def test_rejected_answers_who_beat_whom(self):
        rows = [selected("line-a", ["line-b"]) for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        finding = next(f for f in report.findings if f.kind == AN.ATTR_REJECTED)
        assert finding.line == "line-a"
        assert "line-b" in finding.summary
        assert len(finding.evidence) == 3
        assert finding.evidence[0].matched_by == "line-a"   # 依据哪个词

    def test_false_hit_is_auto_with_corrected_outcome(self):
        rows = [auto("ops-check", msg="检查一下", outcome="corrected"),
                auto("ops-check", msg="检查一下", outcome="abandoned"),
                auto("ops-check", msg="检查一下")]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        finding = next(f for f in report.findings if f.kind == AN.ATTR_FALSE_HIT)
        assert len(finding.evidence) == 2
        assert {e.outcome for e in finding.evidence} == {"corrected", "abandoned"}

    def test_low_confidence_auto_is_flagged(self):
        rows = [auto("line-a", confidence=BL.CONFIDENCE_LOW) for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        finding = next(f for f in report.findings if f.kind == AN.ATTR_LOW_CONFIDENCE)
        assert len(finding.evidence) == 3
        assert all(e.confidence == BL.CONFIDENCE_LOW for e in finding.evidence)

    def test_all_four_attribution_kinds_reachable(self):
        """四类判据都真实可达（域值不是摆设）—— 下批复用这套语料形状。"""
        rows = [
            asked_miss(msg="需要做一次日常维护"),
            selected("line-a", ["line-b"]),
            auto("line-a", outcome="corrected"),
            auto("line-c", confidence=BL.CONFIDENCE_LOW),
        ]
        kinds = {f.kind for f in AN.analyze(rows, min_samples=3, dirs=[]).findings}
        assert kinds == AN.ATTRIBUTION_KINDS

    def test_no_evidence_no_finding(self):
        """硬约束 2：空证据的结论**构造即抛**（模板代码也拦得住）。"""
        with pytest.raises(ValueError):
            AN._finding(AN.ATTR_MISSED, "", "空证据", [])

    def test_alias_gap_top_is_ranked(self):
        rows = [asked_miss(msg="需要做一次日常维护") for _ in range(2)] + [asked_miss(msg="来一个主机巡检")]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        assert report.alias_gap_top[0] == ("日常维护", 2)
        assert {p for p, _ in report.alias_gap_top} >= {"日常维护", "主机巡检"}

    def test_analyzer_is_read_only(self, tmp_path):
        """硬约束 3 的前半：**分析本身**不改定义、不留痕、不建文件。"""
        d = _defs(tmp_path, aliases=["巡检"])
        before = {p.name: p.read_text(encoding="utf-8") for p in d.iterdir()}
        fingerprint = BL.definitions_fingerprint(dirs=[str(d)])

        AN.analyze([asked_miss(msg="需要做一次日常维护")], min_samples=1, dirs=[str(d)])

        assert {p.name: p.read_text(encoding="utf-8") for p in d.iterdir()} == before
        assert BL.definitions_fingerprint(dirs=[str(d)]) == fingerprint
        assert not (d / AN.TRAIL_FILENAME).exists()


# ══ C2 · 带证据的建议（只出建议）════════════════════════════════════════


class TestSuggestions:
    def test_alias_suggestion_needs_confirm_chain_and_threshold(self):
        """漏命中反问 → 下一轮用户确认 ⇒ 上轮原话成为别名候选（≥ 阈值门才出）。"""
        rows = []
        for _ in range(3):
            rows += [asked_miss(msg="需要做一次日常维护"), selected("ops-check", [])]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        sug = next(s for s in report.suggestions if s.kind == AN.SUG_ALIAS)
        assert sug.payload["add_aliases"] == ["日常维护"]
        assert sug.sample_count == 3
        assert len(sug.rows) == 3                       # 只引用**漏命中**那几行（有据可查）
        assert all(rows[i]["decision"] == "asked" for i in sug.rows)

    def test_alias_suggestion_suppressed_below_threshold(self):
        rows = [asked_miss(msg="需要做一次日常维护"), selected("ops-check", [])]   # 仅 1 例
        report = AN.analyze(rows, min_samples=3, dirs=[])
        assert not [s for s in report.suggestions if s.kind == AN.SUG_ALIAS]

    def test_negative_suggestion_uses_the_word_that_hit(self):
        """误命中 ⇒ 把**真正命中的那个词面**（matched_by）建议加入 negative。"""
        rows = [
            hit(ts="t", profile="p", chat_id="c1", msg="帮我做代码检查", host="linux",
                candidates=[cand("ops-check", matched_by="检查", span=(3, 5))],
                decision="auto", chosen="ops-check", outcome="corrected", rule_version="v1")
            for _ in range(3)
        ]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        sug = next(s for s in report.suggestions if s.kind == AN.SUG_NEGATIVE)
        assert sug.payload["add_negative"] == ["检查"]
        assert sug.line == "ops-check"

    def test_priority_suggestion_requires_win_rate(self):
        win = [selected("line-a", ["line-b"]) for _ in range(3)]
        report = AN.analyze(win, min_samples=3, dirs=[])
        sug = next(s for s in report.suggestions if s.kind == AN.SUG_PRIORITY)
        assert sug.line == "line-a" and sug.payload["loser"] == "line-b"
        assert sug.payload["win_rate"] == 1.0

        # 对手还赢过别人 ⇒ 胜率 3/4 = 75% < 80% ⇒ 不出（噪声不调参）
        rows = win + [selected("line-c", ["line-b"])]
        report2 = AN.analyze(rows, min_samples=3, dirs=[])
        assert not [s for s in report2.suggestions if s.kind == AN.SUG_PRIORITY]

    def test_ownership_suggestion_flags_missing_checklist_for_host(self, tmp_path):
        d = _defs(tmp_path, hosts=("linux",), checklists=None)
        rows = [auto("ops-check", host="linux") for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[str(d)])

        sug = next(s for s in report.suggestions if s.kind == AN.SUG_OWNERSHIP)
        assert sug.payload["host"] == "linux"
        assert sug.payload["add_checklists"] == []      # 无同族清单可参照 ⇒ 不凭空命名

        # 已覆盖该 host ⇒ 无缺口 ⇒ 不出建议
        d2 = _defs(tmp_path / "x", hosts=("linux",), checklists={"linux": ["ops-check-linux-checklist"]})
        report2 = AN.analyze(rows, min_samples=3, dirs=[str(d2)])
        assert not [s for s in report2.suggestions if s.kind == AN.SUG_OWNERSHIP]

    def test_ownership_suggestion_derives_checklist_name_from_sibling_host(self, tmp_path):
        """同族既有清单做 host 词元替换 ⇒ 建议带上可回写的清单名（数据自证，不凭空命名）。"""
        d = _defs(tmp_path, hosts=("linux", "windows"),
                  checklists={"linux": ["ops-check-linux-checklist"]})
        rows = [auto("ops-check", host="windows") for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[str(d)])

        sug = next(s for s in report.suggestions if s.kind == AN.SUG_OWNERSHIP)
        assert sug.payload["host"] == "windows"
        assert sug.payload["add_checklists"] == ["ops-check-windows-checklist"]
        assert "ops-check-windows-checklist" in sug.summary

    def test_track_level_downgrades_on_high_correction(self, tmp_path):
        d = _defs(tmp_path)
        rows = [auto("ops-check", outcome="corrected"), auto("ops-check", outcome="corrected"),
                auto("ops-check")]
        report = AN.analyze(rows, min_samples=1, dirs=[str(d)])

        sug = next(s for s in report.suggestions if s.kind == AN.SUG_TRACK_LEVEL)
        assert sug.payload["track_level"] == AN.TRACK_LEVEL_LOW
        assert "降档" in sug.summary

    def test_track_level_upgrades_on_low_correction(self, tmp_path):
        """纠正率**可测**且为 0（结局已知且为 executed）⇒ 才允许升档。"""
        d = _defs(tmp_path)
        rows = [auto("ops-check", outcome="executed") for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[str(d)])

        sug = next(s for s in report.suggestions if s.kind == AN.SUG_TRACK_LEVEL)
        assert sug.payload["track_level"] == AN.TRACK_LEVEL_HIGH
        assert "升档" in sug.summary

    def test_sample_shortage_yields_no_suggestion(self):
        report = AN.analyze([auto("line-a")], min_samples=3, dirs=[])
        assert report.suggestions == ()


# ══ D3 · 结局不可测：读数如实标注（不许展示 0）══════════════════════════


class TestUnmeasurableOutcome:
    """🔴 结局不可测的读数纪律（设计 §6.4 / §6.6 / §十）。

    埋点入口（``build_hit``）接纳 ``outcome``，但**今天没有生产方** ——「用户否定 /
    绑定被改 / 任务被重开」三条都需要读自然语言或跨存储面归行，本卡裁定不猜
    ⇒ 语料里 outcome 恒为 ``unknown``。此形态下 ``corrected / with_chosen`` 恒为 ``0``，
    而 ``0`` 读起来正是「从未被纠正 = 命中很准」：**一个看着在正常工作、实则在报喜的
    数字**。所以：不可测就说不可测，且**不得据假 0 升档**（否则「越用越可信」滑成
    「不可逆地越用越自信」）。
    """

    def _unknown_rows(self, n: int = 3) -> list[dict]:
        return [auto("ops-check") for _ in range(n)]      # outcome 默认 unknown

    def test_all_unknown_is_unmeasurable_and_to_dict_gives_none(self):
        """全 unknown ⇒ 可测性为假；机器读方拿到 ``None``（不是看起来像结论的 0）。"""
        report = AN.analyze(self._unknown_rows(), min_samples=3, dirs=[])
        metrics = report.metrics

        assert metrics.with_chosen == 3 and metrics.corrected == 0
        assert metrics.outcomes_known == 0
        assert metrics.correction_unknown == 3
        assert metrics.correction_rate_measurable is False

        data = metrics.to_dict()
        assert data["correction_rate"] is None            # 不许展示 0
        assert data["correction_rate_measurable"] is False
        assert data["outcomes_known"] == 0 and data["correction_unknown"] == 3

    def test_report_says_unmeasurable_instead_of_zero(self):
        """D4.3：全 ``unknown`` 时渲染「不可测」而非 ``0``（误命中同样显式占位）。"""
        report = AN.analyze(self._unknown_rows(), min_samples=3, dirs=[])
        text = AN.format_report(report)

        assert "不可测" in text
        assert "纠正率 0%" not in text                    # 读数处不许出现假 0
        assert AN.OUTCOME_UNKNOWN in text                 # 「为什么不可测」要能读出来
        assert "[误命中] **不可测**" in text              # 空集 ≠ 一次没误命中
        assert report.note and report.note in text

    def test_no_track_level_suggestion_from_a_fake_zero(self):
        """假 0 不得推出置信档 —— 这条正是「自动降档（安全阀）」失灵的那一半。"""
        rows = self._unknown_rows(5)                      # 样本远超阈值门
        report = AN.analyze(rows, min_samples=3, dirs=[])

        assert report.metrics.correction_rate_measurable is False
        assert not [s for s in report.suggestions if s.kind == AN.SUG_TRACK_LEVEL]

    def test_measurable_outcomes_move_the_numerator(self):
        """D4.2：有结局信号时纠正率**不再恒 0**（分子真的动），误命中真的出现。"""
        rows = [
            auto("ops-check", outcome="corrected"),
            auto("ops-check", outcome="abandoned"),
            auto("ops-check", outcome="executed"),
            auto("ops-check"),                            # 这一条仍无结局（下界）
        ]
        report = AN.analyze(rows, min_samples=3, dirs=[])
        metrics = report.metrics

        assert metrics.outcomes_known == 3 and metrics.corrected == 2
        assert metrics.correction_rate_measurable is True
        assert metrics.correction_rate == pytest.approx(0.5)
        assert metrics.to_dict()["correction_rate"] == pytest.approx(0.5)
        assert AN.ATTR_FALSE_HIT in {f.kind for f in report.findings}
        # 可测时**不再**出现占位式「不可测」，且明说是**下界**（真值只可能更高）
        assert "[误命中] **不可测**" not in AN.format_report(report)
        assert "下界" in AN.format_report(report)

    def test_outcome_vocabulary_is_single_sourced(self):
        """可测性/否定结局的取值域**只有一处定义**（``flow.business_line``）。"""
        assert AN.KNOWN_OUTCOMES == BL.KNOWN_OUTCOMES
        assert AN.NEGATIVE_OUTCOMES <= AN.KNOWN_OUTCOMES
        assert BL.OUTCOME_UNKNOWN not in AN.KNOWN_OUTCOMES
        assert BL.OUTCOME_UNKNOWN in BL.OUTCOMES


# ══ C3 · 回写与留痕（必须人工确认）═════════════════════════════════════


class TestWriteback:
    def _alias_suggestion(self, tmp_path) -> AN.Suggestion:
        d = _defs(tmp_path, aliases=["巡检"])
        rows = []
        for _ in range(3):
            rows += [asked_miss(msg="需要做一次日常维护"), selected("ops-check", [])]
        report = AN.analyze(rows, min_samples=3, dirs=[str(d)])
        return next(s for s in report.suggestions if s.kind == AN.SUG_ALIAS)

    def test_writeback_without_confirmation_is_refused(self, tmp_path):
        """🔴 硬约束 3：``confirmed_by`` 为空 ⇒ 拒写，零字节改动、零留痕。"""
        sug = self._alias_suggestion(tmp_path)
        d = tmp_path / "defs"
        before = (d / "ops-check.yaml").read_text(encoding="utf-8")

        result = AN.apply_suggestion(sug, confirmed_by="  ", dirs=[str(d)],
                                    trail_path=str(tmp_path / "trail.jsonl"), register=False)

        assert result.ok is False
        assert "人工确认" in result.reason
        assert (d / "ops-check.yaml").read_text(encoding="utf-8") == before
        assert not (tmp_path / "trail.jsonl").exists()

    def test_writeback_updates_definition_and_leaves_trace(self, tmp_path):
        sug = self._alias_suggestion(tmp_path)
        d = tmp_path / "defs"
        trail = str(tmp_path / "trail.jsonl")

        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)],
                                     trail_path=trail, register=False)

        assert result.ok is True
        assert result.applied == ("aliases += 日常维护",)
        text = (d / "ops-check.yaml").read_text(encoding="utf-8")
        assert "# 注释不应丢失" in text                      # 行级编辑 ⇒ 注释与排版保留
        defs = BL.load_all(dirs=[str(d)])
        assert "日常维护" in defs["ops-check"].aliases and "巡检" in defs["ops-check"].aliases
        assert result.rule_version_before != result.rule_version_after   # C4 的判据基础

        entries = AN.read_trail(trail)
        assert len(entries) == 1
        entry = entries[0]
        assert entry["confirmed_by"] == "tester"
        assert entry["evidence_rows"] == list(sug.rows)     # 依据哪些事件
        assert entry["before"]["rule_version"] == result.rule_version_before
        assert entry["after"]["rule_version"] == result.rule_version_after
        assert entry["evidence_digest"]                      # 证据指纹

    def test_writeback_is_idempotent(self, tmp_path):
        sug = self._alias_suggestion(tmp_path)
        d = tmp_path / "defs"
        trail = str(tmp_path / "trail.jsonl")
        first = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)], trail_path=trail, register=False)
        second = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)], trail_path=trail, register=False)

        assert first.ok and first.applied
        assert second.ok is False and "幂等" in second.reason
        assert len(AN.read_trail(trail)) == 1

    def test_track_level_writeback_sets_quoted_scalar(self, tmp_path):
        d = _defs(tmp_path)
        sug = AN.Suggestion(
            kind=AN.SUG_TRACK_LEVEL, line="ops-check", summary="升档", rows=(0,),
            sample_count=3, counter_count=0, payload={"track_level": "high", "previous": ""},
        )
        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)],
                                     trail_path=str(tmp_path / "t.jsonl"), register=False)

        assert result.ok and result.applied == ('track_level = "high"',)
        assert BL.load_all(dirs=[str(d)])["ops-check"].track_level == "high"

    def test_rollback_is_still_refused(self, tmp_path):
        """回滚仍是人工动作 ⇒ **明确拒绝**（不留下半截子改动）。"""
        d = _defs(tmp_path)
        sug = AN.Suggestion(kind=AN.SUG_ROLLBACK, line="ops-check", summary="x", rows=(0,),
                            sample_count=9, counter_count=0, payload={})
        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)],
                                     trail_path=str(tmp_path / "t.jsonl"), register=False)
        assert result.ok is False and result.reason
        assert not (tmp_path / "t.jsonl").exists()

    def test_ownership_writeback_binds_checklist_for_host(self, tmp_path):
        """清单归属迁移（批次 3b 解禁）：经**同一个** apply_suggestion 入口回写 + 留痕。"""
        d = _defs(tmp_path, hosts=("linux", "windows"),
                  checklists={"linux": ["ops-check-linux-checklist"]})
        rows = [auto("ops-check", host="windows") for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[str(d)])
        sug = next(s for s in report.suggestions if s.kind == AN.SUG_OWNERSHIP)
        trail = str(tmp_path / "trail.jsonl")

        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)],
                                    trail_path=trail, register=False)

        assert result.ok is True
        assert result.applied == ("checklists[windows] += ops-check-windows-checklist",)
        text = (d / "ops-check.yaml").read_text(encoding="utf-8")
        assert "# 注释不应丢失" in text                      # 行级编辑 ⇒ 注释与排版保留
        defs = BL.load_all(dirs=[str(d)])
        assert defs["ops-check"].checklists["windows"] == ("ops-check-windows-checklist",)
        assert defs["ops-check"].checklists["linux"] == ("ops-check-linux-checklist",)  # 既有归属不动
        assert BL.resolve("ops-check", "windows", dirs=[str(d)]).checklists == (
            "ops-check-windows-checklist",
        )
        assert result.rule_version_before != result.rule_version_after

        entries = AN.read_trail(trail)                       # 留痕复用同一套
        assert len(entries) == 1
        assert entries[0]["confirmed_by"] == "tester"
        assert entries[0]["suggestion"]["kind"] == AN.SUG_OWNERSHIP
        assert entries[0]["evidence_rows"] == list(sug.rows)

    def test_ownership_writeback_without_derivable_name_is_refused(self, tmp_path):
        """无线索（同族没有可参照的清单名）⇒ 明确拒绝 + 还原文件，不凭空命名。"""
        d = _defs(tmp_path, hosts=("linux",), checklists=None)
        sug = AN.Suggestion(kind=AN.SUG_OWNERSHIP, line="ops-check", summary="x", rows=(0,),
                            sample_count=3, counter_count=0,
                            payload={"host": "linux", "add_checklists": []})
        before = (d / "ops-check.yaml").read_text(encoding="utf-8")

        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)],
                                     trail_path=str(tmp_path / "t.jsonl"), register=False)

        assert result.ok is False and "已还原" in result.reason
        assert (d / "ops-check.yaml").read_text(encoding="utf-8") == before
        assert not (tmp_path / "t.jsonl").exists()

    def test_ownership_writeback_is_idempotent(self, tmp_path):
        d = _defs(tmp_path, hosts=("linux", "windows"),
                  checklists={"linux": ["ops-check-linux-checklist"]})
        rows = [auto("ops-check", host="windows") for _ in range(3)]
        report = AN.analyze(rows, min_samples=3, dirs=[str(d)])
        sug = next(s for s in report.suggestions if s.kind == AN.SUG_OWNERSHIP)
        trail = str(tmp_path / "trail.jsonl")

        first = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)], trail_path=trail, register=False)
        second = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)], trail_path=trail, register=False)

        assert first.ok and first.applied
        assert second.ok is False and "幂等" in second.reason
        assert len(AN.read_trail(trail)) == 1

    def test_failed_edit_is_reverted(self, tmp_path, monkeypatch):
        """写坏了（校验不过）⇒ 还原文件、不留痕 —— 定义是仓库内资产，不许半截。"""
        sug = self._alias_suggestion(tmp_path)
        d = tmp_path / "defs"
        before = (d / "ops-check.yaml").read_text(encoding="utf-8")

        def boom(suggestion, path):
            path.write_text("key: [不是合法的定义\n", encoding="utf-8")
            return ["aliases += x"]

        monkeypatch.setattr(AN, "_apply_to_definition", boom)
        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(d)],
                                     trail_path=str(tmp_path / "t.jsonl"), register=False)

        assert result.ok is False and "已还原" in result.reason
        assert (d / "ops-check.yaml").read_text(encoding="utf-8") == before
        assert not (tmp_path / "t.jsonl").exists()

    def test_missing_definition_file_is_refused(self, tmp_path):
        sug = AN.Suggestion(kind=AN.SUG_ALIAS, line="nope", summary="x", rows=(0,),
                            sample_count=3, counter_count=0, payload={"add_aliases": ["x"]})
        result = AN.apply_suggestion(sug, confirmed_by="tester", dirs=[str(tmp_path / "empty")],
                                     trail_path=str(tmp_path / "t.jsonl"), register=False)
        assert result.ok is False and "找不到" in result.reason

    def test_trail_reader_skips_bad_lines(self, tmp_path):
        trail = tmp_path / "t.jsonl"
        trail.write_text('{"ok":1}\n{半截\n\n{"ok":2}\n', encoding="utf-8")
        assert [e["ok"] for e in AN.read_trail(str(trail))] == [1, 2]
        assert AN.read_trail(str(tmp_path / "nope.jsonl")) == []


# ══ C4 · 验证层（闭环的闭环）═══════════════════════════════════════════


class TestVerification:
    def test_single_version_is_insufficient(self):
        report = AN.analyze([auto("line-a")], min_samples=1, dirs=[])
        assert report.verification.verdict == AN.VERDICT_INSUFFICIENT

    def test_regression_is_reported_with_rollback_suggestion(self):
        """效果为负 ⇒ 明确报出（**不要只报成功**）。"""
        rows = [auto("line-a", version="v1") for _ in range(3)] + [
            asked_miss(version="v2") for _ in range(3)
        ]
        report = AN.analyze(rows, min_samples=3, dirs=[])

        ver = report.verification
        assert ver.verdict == AN.VERDICT_REGRESSED
        assert ver.baseline == "v1" and ver.current == "v2" and ver.delta < 0
        assert ver.rollback is not None and ver.rollback.kind == AN.SUG_ROLLBACK
        assert ver.rollback.payload["revert_to"] == "v1"
        assert "回落" in AN.format_report(report)

    def test_improvement_and_flat_are_distinguished(self):
        better = [asked_miss(version="v1") for _ in range(3)] + [auto("line-a", version="v2") for _ in range(3)]
        assert AN.analyze(better, min_samples=3, dirs=[]).verification.verdict == AN.VERDICT_IMPROVED

        flat = [auto("line-a", version="v1") for _ in range(3)] + [auto("line-a", version="v2") for _ in range(3)]
        assert AN.analyze(flat, min_samples=3, dirs=[]).verification.verdict == AN.VERDICT_UNCHANGED

    def test_metrics_use_judgement_denominator_not_all_messages(self):
        """设计 §6.4：**不用「所有消息」当分母** —— 闲聊不该拉低命中率。"""
        rows = [auto("line-a"), hit(msg="今天天气不错", decision="none"), hit(msg="在吗", decision="none")]
        metrics = AN.analyze(rows, min_samples=3, dirs=[]).metrics
        assert metrics.events == 3 and metrics.decisions == 1 and metrics.unmatched == 2
        assert metrics.hit_rate == 1.0


# ══ C5 · 配置接入 ══════════════════════════════════════════════════════


class TestConfig:
    def test_analyzer_only_runs_on_the_configured_agent(self, tmp_path):
        """设计 §6.8：可开关 + 指定执行者（默认牧羊人）；其他智能体（如 Hermes 侧）不跑。"""
        assert AN.analyzer_agent(base_dir=str(tmp_path)) == AN.ANALYZER_AGENT_DEFAULT
        assert AN.analyzer_should_run(AN.ANALYZER_AGENT_DEFAULT, base_dir=str(tmp_path)) is True
        assert AN.analyzer_should_run("other-agent", base_dir=str(tmp_path)) is False
        assert AN.analyzer_should_run("", base_dir=str(tmp_path)) is False

    def test_analyzer_can_be_switched_off(self, tmp_path):
        (tmp_path / "shared.yaml").write_text(
            "business_line:\n  analyzer:\n    enabled: false\n", encoding="utf-8"
        )
        assert AN.analyzer_enabled(base_dir=str(tmp_path)) is False
        assert AN.analyzer_should_run(AN.ANALYZER_AGENT_DEFAULT, base_dir=str(tmp_path)) is False

    def test_analyzer_can_be_repointed_and_threshold_configured(self, tmp_path):
        (tmp_path / "shared.yaml").write_text(
            "business_line:\n  analyzer:\n    agent: other-agent\n    min_samples: 7\n",
            encoding="utf-8",
        )
        assert AN.analyzer_should_run("other-agent", base_dir=str(tmp_path)) is True
        assert AN.analyzer_should_run(AN.ANALYZER_AGENT_DEFAULT, base_dir=str(tmp_path)) is False
        assert AN._threshold(AN.MIN_SAMPLES, base_dir=str(tmp_path)) == 7

    def test_tracking_defaults_to_full(self, tmp_path):
        """C5：``tracking`` 默认 ``full``（直接落结构）。"""
        line = BL.BusinessLine.from_dict(
            {"key": "k1", "name": "n", "skeleton": "ops-flow", "host_profiles": ["linux"]}
        )
        assert line.tracking == BL.TRACKING_FULL

    def test_naming_is_track_level_never_maturity(self):
        """命名纪律（设计 §6.6）：业务线侧统一 ``track_level``，**不出现** ``maturity``。"""
        source = Path(AN.__file__).read_text(encoding="utf-8")
        assert "maturity" not in source
        assert "track_level" in source


# ══ C6 · 边界：空语料 / 坏行 / 缺文件 ══════════════════════════════════


class TestBoundaries:
    def test_empty_corpus_is_graceful(self):
        report = AN.analyze([], min_samples=3, dirs=[])
        assert report.analyzed == 0
        assert report.findings == () and report.suggestions == ()
        assert report.verification.verdict == AN.VERDICT_INSUFFICIENT
        assert report.note                                        # 说明为何没结论
        assert report.note in AN.format_report(report)

    def test_missing_event_file_reads_empty(self, tmp_path):
        log = BusinessLineEventLog(path=str(tmp_path / "nope.jsonl"))
        report = AN.analyze_log(log=log, min_samples=3, dirs=[])
        assert report.analyzed == 0 and report.suggestions == ()

    def test_bad_rows_do_not_crash(self):
        """坏行（缺键 / 类型错 / 空 dict）一律宽容 —— 语料是人工可编辑的 JSONL。"""
        rows = [
            {},
            {"decision": None, "candidates": "not-a-list", "rejected": 3, "span": "x", "chosen": None},
            {"candidates": [{"confidence": "low"}], "decision": "auto"},
            {"decision": "asked", "candidates": [], "msg": None},
        ]
        report = AN.analyze(rows, min_samples=1, dirs=[])

        assert report.analyzed == 4
        assert isinstance(report.metrics, AN.Metrics)
        assert any(f.kind == AN.ATTR_LOW_CONFIDENCE for f in report.findings)
        assert AN.format_report(report)                            # 渲染不炸

    def test_end_to_end_real_log_file(self, tmp_path):
        """真实文件：写 → 读 → 归因（与网关落盘同一条腿）。"""
        defs = _defs(tmp_path, aliases=["巡检"])
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        log.record(BL.build_hit("巡检", "linux", definitions=BL.load_all(dirs=[str(defs)]),
                                profile="p", chat_id="c"))
        log.record(BL.build_hit("今天天气不错", "linux", definitions=BL.load_all(dirs=[str(defs)]),
                                profile="p", chat_id="c"))
        log.record(hit(decision="asked", candidates=[], msg="需要做一次日常维护", rule_version="v1"))

        report = AN.analyze_log(log=log, min_samples=1, dirs=[str(defs)])
        assert report.analyzed == 3
        assert report.metrics.with_chosen == 1
        assert {f.kind for f in report.findings} >= {AN.ATTR_MISSED}
        assert json.loads(json.dumps(report.to_dict()))            # 报告可序列化（供飞书 / 复盘）
