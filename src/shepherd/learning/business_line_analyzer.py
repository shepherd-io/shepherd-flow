"""业务线成长闭环 —— 归因分析器（读的腿 · 只出建议，不自动改规则）。

机制（为什么是这份形态）：

- **六步闭环的第 ②③⑥ 步**（设计 §6.1）：② 归因 → ③ 建议 → ⑥ 验证。
  采集（①）与回写（⑤）分别在 ``flow/business_line_events``（批次 2）与
  :func:`apply_suggestion`（本模块，**必须人工确认**）里。
- **只读一份语料**：入口恒为 ``BusinessLineEventLog.read_all()`` —— 不新造读取方式、
  不另存副本（设计 §6.2 三条落地纪律之「字段同源」）。
- **证据说话**（设计 §6.5 算法纪律）：**结构化字段优先**（``candidates`` / ``chosen`` /
  ``rejected`` / ``outcome``），文本挖掘只用于「别名候选」一类，且**只做
  标点切分 + 请求脚手架前缀剥离**（不是裸 n-gram —— 后者会在专名内部与跨分句处误报）。
  **无证据的结论不输出**：每条 :class:`Finding` / :class:`Suggestion` 都带
  :class:`Evidence`（原话 + ``matched_by`` / ``span`` + ``rule_version``）。
- **只出建议**（设计 §6.5）：分析器**不得**直接修改业务线定义 ⇒ 建议与回写分离，
  回写入口是 :func:`apply_suggestion`，**``confirmed_by`` 为空即拒绝**（硬约束 3）。
- **阈值门**（设计 §6.5）：样本数低于 ``min_samples`` 一律不出建议（少样本 ⇒ 结论不可信）。
- **验证层**（设计 §6.6）：按 ``rule_version`` 分段对比命中率；效果为负 ⇒ 明确报出
  **回滚建议**，不只报成功。没有这一步，闭环会退化成「不断加词，永远不知道加对了没有」。
- **回写留痕**（设计 §6.6）：每次改动记「哪次建议 / 依据哪些事件 / 谁确认 / 改前改后 /
  ``rule_version`` 变化」，落 ``$SHEPHERD_HOME/data/business_line_trail.jsonl``。
- **结局不可测就说不可测**（设计 §6.4 / §6.6 / §十）：纠正率的分子挂在 ``outcome`` 上，
  而**结局字段今天没有生产方**（没有闸门决策 / 显式否定的机械信号 ⇒ 语料里全是
  ``unknown``）。此形态下 ``corrected / with_chosen`` 恒为 ``0``，但 ``0`` 读起来正是
  「从未被纠正 = 命中很准」——**一个看着在正常工作、实则在报喜的数字**。
  ⇒ 本模块的读数纪律：**结局已知的行数为 0 时，纠正率与误命中一律标「不可测」，不出数字**；
  并**不据假 0 推导置信档**（否则闭环会从「越用越可信」滑成「不可逆地越用越自信」）。
  可测性判据的唯一来源是 :data:`~shepherd.flow.business_line.KNOWN_OUTCOMES`。

归因四类判据（本批定死，下批复用）：

===================  ==============================================================
漏命中 ``missed``      ``decision == "asked"`` 且 ``candidates == []``
                      —— 这是**弱信号反问**在事件里的形态（§5.6：反问当轮记 ``asked``），
                      即「有弱信号却没有任何触发词/别名覆盖到」。**没有词面**就是缺口本身。
落选 ``rejected``      ``rejected[]`` 非空 —— 谁击败了谁、被谁击败（§6.3 零成本负样本）。
误命中 ``false-hit``   ``decision ∈ {auto, selected}`` 且 ``outcome ∈ {corrected, abandoned}``
                      —— 最重要的反向指标（§6.3）。**结局全未知 ⇒ 无从判定**：
                      此时报「不可测」，不得读作「0 次误命中」。
低置信 ``low-confidence`` ``decision == "auto"`` 但候选 ``confidence == "low"``
                      —— 别名（低可靠）走了直通，应降档走反问。
===================  ==============================================================

Design: docs/design/business-line.md §6.3（三类负样本）/ §6.4（指标）/ §6.5（归因与建议）/
        §6.6（回写、验证与置信档）/ §6.8（运行位置与开关）
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

import yaml

from ..config_loader import load_config_value, load_feature_flag
from ..flow.business_line import (
    CONFIDENCE_LOW,
    KNOWN_OUTCOMES,
    NEGATIVE_OUTCOMES,
    OUTCOME_UNKNOWN,
    BusinessLine,
    definitions_fingerprint,
    load_all,
)
from ..flow.business_line_events import BusinessLineEventLog, default_log
from ..paths import get_data_dir

# ── 归因类别（判据见模块 docstring）· Attribution kinds ──────────────────

ATTR_MISSED = "missed"
ATTR_REJECTED = "rejected"
ATTR_FALSE_HIT = "false-hit"
ATTR_LOW_CONFIDENCE = "low-confidence"

#: 四类齐全的判据集（测试用：域值不是摆设）。
ATTRIBUTION_KINDS = frozenset({ATTR_MISSED, ATTR_REJECTED, ATTR_FALSE_HIT, ATTR_LOW_CONFIDENCE})

# ── 建议类别（设计 §6.5 四类）· Suggestion kinds ────────────────────────

SUG_ALIAS = "alias"            # 补别名（治漏命中）
SUG_NEGATIVE = "negative"      # 加否定词（治误命中）
SUG_PRIORITY = "priority"      # 调 priority（治多命中选错）
SUG_OWNERSHIP = "ownership"    # 拆清单归属（治环境覆盖缺口）
SUG_TRACK_LEVEL = "track-level"  # 置信档升降（§6.6）
SUG_ROLLBACK = "rollback"      # 回滚建议（§6.6 验证层）

# ── 阈值与档位 · Thresholds & levels ────────────────────────────────────

#: 样本门：低于此数一律不出建议（设计 §6.5「样本数低于阈值不出建议」）。
MIN_SAMPLES = 3

#: 消歧胜率门：某线对某线的胜率低于此值 ⇒ 不调 priority（可能是噪声）。
MIN_WIN_RATE = 0.8

#: 纠正率上界：高于此值 ⇒ 低档（每次反问）。设计 §6.6。
CORRECTION_HIGH = 0.3

#: 置信档（设计 §6.6）：低档 = 每次反问（裸容器）；高档 = 直通；空 = 未定（走保守）。
TRACK_LEVEL_LOW = "low"
TRACK_LEVEL_HIGH = "high"

#: 命中率比较的容差（浮点）。
_EPS = 1e-9

#: 未命中的占位证据坐标（漏命中类**没有词面** —— 那正是缺口本身）。
NO_SPAN = (-1, -1)

#: 事件字段缺失时的取值（坏行防御：语料是「人工可编辑的 JSONL」）。
_EMPTY = ""

# ── 配置（C5 · 设计 §6.8 运行位置与开关）────────────────────────────────

#: 分析器默认执行者 —— 框架的编排智能体（设计 §6.8: 默认牧羊人）。
ANALYZER_AGENT_DEFAULT = "muyangren"

#: 配置键（默认值只写在 ``config_loader.DEFAULT_CONFIG``，本模块不另抄一份）。
_CFG_ENABLED = "business_line.analyzer.enabled"
_CFG_AGENT = "business_line.analyzer.agent"
_CFG_MIN_SAMPLES = "business_line.analyzer.min_samples"


def analyzer_agent(*, base_dir: str | None = None) -> str:
    """分析器**指定的执行者**（设计 §6.8：可配置改指，默认牧羊人）。"""
    return str(load_config_value(_CFG_AGENT, base_dir=base_dir) or "").strip() or ANALYZER_AGENT_DEFAULT


def analyzer_enabled(*, base_dir: str | None = None) -> bool:
    """分析器总开关（设计 §6.8：可关闭 —— 并非所有部署都启用编排智能体）。"""
    return bool(load_feature_flag(_CFG_ENABLED, base_dir=base_dir))


def analyzer_should_run(running_agent: str, *, base_dir: str | None = None) -> bool:
    """分析器**是否在本执行者侧运行**（设计 §6.8 + 用户裁定 3）。

    两个条件同时成立才跑：① 总开关打开；② **执行者正是指定者**。
    ⇒ 「只在牧羊人侧生效」：Hermes 侧不接这条路径（本函数不会被 Hermes 调用），
    即使误调，执行者不匹配也会返回 ``False``。
    """
    if not analyzer_enabled(base_dir=base_dir):
        return False
    return (running_agent or "").strip() == analyzer_agent(base_dir=base_dir)


def _threshold(default: int, *, base_dir: str | None = None) -> int:
    try:
        value = int(load_config_value(_CFG_MIN_SAMPLES, base_dir=base_dir))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def analyzer_min_samples(*, base_dir: str | None = None) -> int:
    """分析器的**样本门**（设计 §6.5）：低于此值的语料一律不出建议。

    与 :func:`analyze` 的 ``min_samples`` **同源**（:func:`_threshold` + 配置
    ``business_line.analyzer.min_samples``）—— 投放侧要拿同一个数当「到点判据」
    （批次 4 的调度接线），两处各读各的配置就会漂移出两个阈值。
    """
    return _threshold(MIN_SAMPLES, base_dir=base_dir)


# ── 证据 · Evidence ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Evidence:
    """一条结论的证据 —— **引用具体事件行**（没有证据的结论不许输出）。

    Attributes:
        row: 事件在语料里的行号（``read_all()`` 顺序，0-based ⇒ 可回放）。
        ts: 事件时间戳。
        msg: 消息**原文**（漏命中类唯一的依据 —— 别名挖掘必须知道用户原话）。
        decision: 当时的判定。
        outcome: 当时的结局。
        matched_by: **依据哪个词**（无候选的漏命中类为空 —— 那正是缺口）。
        span: 命中区间（原文坐标）；无词面时为 :data:`NO_SPAN`。
        confidence: 候选置信（``high`` / ``low``）；无候选时为空。
        rule_version: 当时生效的定义版本（验证期分段比对的键）。
    """

    row: int
    ts: str = _EMPTY
    msg: str = _EMPTY
    decision: str = _EMPTY
    outcome: str = _EMPTY
    matched_by: str = _EMPTY
    span: tuple[int, int] = NO_SPAN
    confidence: str = _EMPTY
    rule_version: str = _EMPTY

    def to_dict(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "ts": self.ts,
            "msg": self.msg,
            "decision": self.decision,
            "outcome": self.outcome,
            "matched_by": self.matched_by,
            "span": [self.span[0], self.span[1]],
            "confidence": self.confidence,
            "rule_version": self.rule_version,
        }


def _span_of(cand: Any) -> tuple[int, int]:
    """候选的 ``span`` → ``(int, int)``；畸形 / 缺失 ⇒ :data:`NO_SPAN`。"""
    if isinstance(cand, dict):
        raw = cand.get("span")
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            try:
                return int(raw[0]), int(raw[1])
            except (TypeError, ValueError):
                return NO_SPAN
    return NO_SPAN


def _evidence(row: dict[str, Any], index: int, *, cand: Optional[dict[str, Any]] = None) -> Evidence:
    """由一条事件行（+ 可选候选）构造证据；对坏行宽容（缺失键取空、绝不抛）。"""
    cand = cand if isinstance(cand, dict) else {}
    return Evidence(
        row=index,
        ts=str(row.get("ts", "") or ""),
        msg=str(row.get("msg", "") or ""),
        decision=str(row.get("decision", "") or ""),
        outcome=str(row.get("outcome", "") or ""),
        matched_by=str(cand.get("matched_by", "") or ""),
        span=_span_of(cand),
        confidence=str(cand.get("confidence", "") or ""),
        rule_version=str(row.get("rule_version", "") or ""),
    )


# ── 指标 · Metrics（设计 §6.4）──────────────────────────────────────────


@dataclass(frozen=True)
class Metrics:
    """一段语料（全部 / 某一 ``rule_version`` / 某条业务线）上的可测指标。

    ⚠️ **不用「所有消息」当分母**（设计 §6.4）：``hit_rate`` 的分母 ``decisions``
    只数「需要判定」的消息（``decision != none``）—— 闲聊 / 提问本来就不该命中，
    把它们算进分母得到的数没有意义。
    """

    events: int = 0
    decisions: int = 0          # decision != none（命中率分母）
    with_chosen: int = 0
    with_candidates: int = 0
    adopted_with_candidates: int = 0
    candidate_slots: int = 0
    asked: int = 0
    selected: int = 0
    corrected: int = 0
    multi_asked: int = 0
    multi_selected: int = 0
    miss_asked: int = 0
    unmatched: int = 0          # decision == none（未命中，未过弱信号闸）
    #: 有归属且**结局已知**（``outcome ∈ KNOWN_OUTCOMES``）的行数 —— 纠正率能否读数的
    #: **唯一判据**。为 0 ⇒ 纠正率不可测（见 :attr:`correction_rate_measurable`）。
    outcomes_known: int = 0

    def _rate(self, num: int, den: int) -> float:
        return (num / den) if den else 0.0

    @property
    def hit_rate(self) -> float:
        """命中率 = 有归属的消息 / 需要判定的消息（设计 §6.4）。"""
        return self._rate(self.with_chosen, self.decisions)

    @property
    def ask_hit_rate(self) -> float:
        """反问命中率 = 反问被确认 / 反问总次数（漏命中率的高值 ⇒ 别名覆盖不足）。"""
        return self._rate(self.selected, self.asked)

    @property
    def adoption_rate(self) -> float:
        """采用率 = 有归属 / 有候选（低 ⇒ 候选质量差）。"""
        return self._rate(self.adopted_with_candidates, self.with_candidates)

    @property
    def correction_unknown(self) -> int:
        """有归属但**结局未知**的行数 —— 纠正率里「没有信号」的那部分。"""
        return max(self.with_chosen - self.outcomes_known, 0)

    @property
    def correction_rate_measurable(self) -> bool:
        """纠正率**是否可测**：结局已知的行数 > 0。

        🔴 不可测时 :attr:`correction_rate` 的 ``0.0`` **不是「没有误命中」**，而是
        「没人告诉我们误没误」—— 读数方必须据此走「不可测」分支（设计 §6.4 / §十），
        不得把它当证据（尤其不得据此升置信档）。
        """
        return self.outcomes_known > 0

    @property
    def correction_rate(self) -> float:
        """纠正率 = 被纠正 / 有归属（高 ⇒ 命中不可信，须降档）。

        ⚠️ 读数前先查 :attr:`correction_rate_measurable`：不可测时本值是**下界 0**，
        不是结论。部分行结局未知时它同样是**下界**（真值只可能更高）。
        """
        return self._rate(self.corrected, self.with_chosen)

    @property
    def disambiguation_accuracy(self) -> float:
        """消歧准确率 = 多命中选对 / 多命中总次数（低 ⇒ 需调 priority / 补 negative）。"""
        return self._rate(self.multi_selected, self.multi_asked)

    def to_dict(self) -> dict[str, Any]:
        return {
            "events": self.events,
            "decisions": self.decisions,
            "with_chosen": self.with_chosen,
            "asked": self.asked,
            "selected": self.selected,
            "corrected": self.corrected,
            "unmatched": self.unmatched,
            "outcomes_known": self.outcomes_known,
            "correction_unknown": self.correction_unknown,
            "correction_rate_measurable": self.correction_rate_measurable,
            "hit_rate": round(self.hit_rate, 4),
            "ask_hit_rate": round(self.ask_hit_rate, 4),
            "adoption_rate": round(self.adoption_rate, 4),
            # 🔴 纠正率**不可测时给 ``None``**，不给 ``0`` —— 机器读方也不该拿到一个
            # 看着像「没有误命中」的数（同一条纪律在渲染层体现为「不可测」字样）。
            "correction_rate": (
                round(self.correction_rate, 4) if self.correction_rate_measurable else None
            ),
            "disambiguation_accuracy": round(self.disambiguation_accuracy, 4),
        }


def _collect_metrics(rows: Sequence[dict[str, Any]]) -> Metrics:
    """把事件行攒成指标（纯函数；坏行按字段缺失宽容处理）。"""
    events = decisions = with_chosen = with_candidates = adopted = slots = 0
    asked = selected = corrected = multi_asked = multi_selected = miss_asked = unmatched = 0
    outcomes_known = 0
    for row in rows:
        events += 1
        decision = str(row.get("decision", "") or "")
        cands = row.get("candidates")
        cands = cands if isinstance(cands, list) else []
        chosen = str(row.get("chosen", "") or "")
        outcome = str(row.get("outcome", "") or "")
        if decision == "none":
            unmatched += 1
        else:
            decisions += 1
        if chosen:
            with_chosen += 1
            if outcome in KNOWN_OUTCOMES:
                outcomes_known += 1          # 这一行的结局**有信号** ⇒ 计入可测性
        if cands:
            with_candidates += 1
            slots += len(cands)
            if chosen:
                adopted += 1
        if decision == "asked":
            asked += 1
            if len(cands) > 1:
                multi_asked += 1
            if not cands:
                miss_asked += 1
        if decision == "selected":
            selected += 1
            if chosen:
                multi_selected += 1 if cands else 0
        if chosen and outcome in NEGATIVE_OUTCOMES:
            corrected += 1
    # 消歧准确率的分母是「多命中总次数」，不是全部 selected ⇒ 单独回填
    return Metrics(
        events=events,
        decisions=decisions,
        with_chosen=with_chosen,
        with_candidates=with_candidates,
        adopted_with_candidates=adopted,
        candidate_slots=slots,
        asked=asked,
        selected=selected,
        corrected=corrected,
        outcomes_known=outcomes_known,
        multi_asked=multi_asked,
        multi_selected=multi_selected,
        miss_asked=miss_asked,
        unmatched=unmatched,
    )


# ── 结论与建议 · Findings & suggestions ─────────────────────────────────


@dataclass(frozen=True)
class Finding:
    """一条归因结论 —— **必然带证据**（:func:`_finding` 构造时拦截空证据）。"""

    kind: str
    line: str
    summary: str
    evidence: tuple[Evidence, ...]
    counter_evidence: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "line": self.line,
            "summary": self.summary,
            "counter_evidence": self.counter_evidence,
            "evidence": [e.to_dict() for e in self.evidence],
        }


def _finding(kind: str, line: str, summary: str, evidence: Iterable[Evidence], counter: int = 0) -> Finding:
    ev = tuple(evidence)
    if not ev:
        raise ValueError(f"结论缺证据（kind={kind}）· finding without evidence is not allowed")
    return Finding(kind=kind, line=line, summary=summary, evidence=ev, counter_evidence=counter)


@dataclass(frozen=True)
class Suggestion:
    """一条建议 —— 引用 C1 的事件行；**回写必须人工确认**（硬约束 3）。"""

    kind: str
    line: str
    summary: str
    rows: tuple[int, ...]
    sample_count: int
    counter_count: int
    payload: dict[str, Any] = field(default_factory=dict)
    rule_version: str = _EMPTY

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "line": self.line,
            "summary": self.summary,
            "rows": list(self.rows),
            "sample_count": self.sample_count,
            "counter_count": self.counter_count,
            "payload": dict(self.payload),
            "rule_version": self.rule_version,
        }


# ── 别名候选的文本挖掘（结构化切分，不是裸 n-gram）────────────────────────

#: 请求脚手架前缀 —— 剥离后才得到「用户真正在说的那件事」（结构化，非 n-gram）。
_SCAFFOLD_PREFIXES = (
    "帮我", "帮忙", "麻烦", "需要", "请", "我要", "我想", "给我",
    "做一次", "来一次", "搞一次", "跑一次", "来个", "来一个", "做一下", "一下",
)

#: 纯脚手架词（剥不掉的整词）⇒ 不成候选。
_SCAFFOLD_WORDS = frozenset({"帮我", "帮忙", "麻烦", "需要", "请", "一下", "一个", "这个", "那个", "然后", "现在"})

_CLAUSE_SPLIT_RE = re.compile(r"[，。！？；、,\.\?!;:\n\r\t ]+")


def _strip_scaffold(clause: str) -> str:
    """循环剥掉请求脚手架前缀 ⇒ 「日常维护」（而非「帮我做一次日常维护」）。"""
    out = clause.strip()
    changed = True
    while changed and out:
        changed = False
        for prefix in _SCAFFOLD_PREFIXES:
            if out.startswith(prefix) and len(out) > len(prefix):
                out = out[len(prefix):].strip()
                changed = True
                break
    return out


def alias_clauses(text: str) -> list[str]:
    """从「漏命中原话」里抽出别名候选短语（**标点切分 + 脚手架剥离**）。

    ⚠️ 刻意**不做裸 n-gram 滑窗**（设计 §6.5 算法纪律：n-gram 会在专名内部与跨分句处
    误报）。切分以标点为界、只剥前缀 ⇒ 候选是**用户真说过的一段话**，可人工判断。
    """
    out: list[str] = []
    for part in _CLAUSE_SPLIT_RE.split(text or ""):
        clause = _strip_scaffold(part)
        if not clause or clause in _SCAFFOLD_WORDS:
            continue
        if not (2 <= len(clause) <= 20):
            continue
        if not re.search(r"[\u4e00-\u9fff]|[A-Za-z0-9]{3,}", clause):
            continue
        if clause not in out:
            out.append(clause)
    return out


# ── 验证层 · Verification（设计 §6.6）───────────────────────────────────


@dataclass(frozen=True)
class Verification:
    """上一批改动的效果 —— 按 ``rule_version`` 分段对比（闭环的闭环）。"""

    versions: tuple[str, ...]
    metrics_by_version: dict[str, Metrics]
    baseline: str
    current: str
    verdict: str                      # improved / regressed / unchanged / insufficient
    rollback: Optional[Suggestion] = None

    @property
    def delta(self) -> float:
        if self.baseline in self.metrics_by_version and self.current in self.metrics_by_version:
            return self.metrics_by_version[self.current].hit_rate - self.metrics_by_version[
                self.baseline
            ].hit_rate
        return 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "versions": list(self.versions),
            "baseline": self.baseline,
            "current": self.current,
            "verdict": self.verdict,
            "delta": round(self.delta, 4),
            "metrics_by_version": {k: v.to_dict() for k, v in self.metrics_by_version.items()},
            "rollback": self.rollback.to_dict() if self.rollback else None,
        }


VERDICT_IMPROVED = "improved"
VERDICT_REGRESSED = "regressed"
VERDICT_UNCHANGED = "unchanged"
VERDICT_INSUFFICIENT = "insufficient"


def verify_versions(rows: Sequence[dict[str, Any]], *, min_samples: int = MIN_SAMPLES) -> Verification:
    """分段验证：按 ``rule_version`` 首现顺序切段，比对**最近一段 vs 上一段**命中率。

    首现顺序 ≈ 时间顺序（语料 append-only）⇒ 不需要额外的时间字段。
    少于两段（或任一段样本不足）⇒ ``insufficient``（**不编造结论**）。
    """
    order: list[str] = []
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        version = str(row.get("rule_version", "") or "") or "unknown"
        if version not in buckets:
            buckets[version] = []
            order.append(version)
        buckets[version].append(row)
    metrics = {v: _collect_metrics(buckets[v]) for v in order}
    if len(order) < 2:
        return Verification(tuple(order), metrics, "", order[-1] if order else "", VERDICT_INSUFFICIENT)

    baseline, current = order[-2], order[-1]
    before, after = metrics[baseline], metrics[current]
    if before.decisions < min_samples or after.decisions < min_samples:
        return Verification(tuple(order), metrics, baseline, current, VERDICT_INSUFFICIENT)

    delta = after.hit_rate - before.hit_rate
    if delta < -_EPS:
        rollback = Suggestion(
            kind=SUG_ROLLBACK,
            line="",
            summary=(
                f"命中率回落 {abs(delta):.1%}（{baseline} → {current}）"
                f" ⇒ 建议回滚到上一版定义（人工执行）"
            ),
            rows=tuple(i for i, r in enumerate(rows) if str(r.get("rule_version", "") or "") == current),
            sample_count=after.decisions,
            counter_count=before.decisions,
            payload={"revert_to": baseline, "delta": round(delta, 4)},
            rule_version=current,
        )
        return Verification(tuple(order), metrics, baseline, current, VERDICT_REGRESSED, rollback)
    if delta > _EPS:
        return Verification(tuple(order), metrics, baseline, current, VERDICT_IMPROVED)
    return Verification(tuple(order), metrics, baseline, current, VERDICT_UNCHANGED)


# ── 置信档推荐 · Track level（设计 §6.6）────────────────────────────────


def recommend_track_level(samples: int, correction_rate: float, *, min_samples: int = MIN_SAMPLES) -> str:
    """由统计推导置信档：样本少 **或** 纠正率高 ⇒ 低档；样本足 **且** 纠正率低 ⇒ 高档。

    低档 = 每次反问（裸容器）；高档 = 直通。纠正率回升 ⇒ 自动降档（安全的自动回退）。

    🔴 **前置条件**：``correction_rate`` 必须是**可测的**读数
    （:attr:`Metrics.correction_rate_measurable` 为真）。结局全未知时传入的 ``0.0``
    是**下界**而不是「没有误命中」—— 据它升档就是把「越用越可信」变成
    「不可逆地越用越自信」。调用方（:func:`_suggest_track_level`）必须先过这一关；
    本函数**不替调用方猜**测性（少一个隐式兜底就少一处漂移）。
    """
    if samples < min_samples or correction_rate > CORRECTION_HIGH:
        return TRACK_LEVEL_LOW
    return TRACK_LEVEL_HIGH


# ── 报告 · Report ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class AnalysisReport:
    """一次归因分析的产物（只读 —— 不带任何副作用）。"""

    analyzed: int
    metrics: Metrics
    by_version: dict[str, Metrics]
    findings: tuple[Finding, ...]
    suggestions: tuple[Suggestion, ...]
    verification: Verification
    alias_gap_top: tuple[tuple[str, int], ...] = ()
    note: str = _EMPTY

    @property
    def has_suggestions(self) -> bool:
        return bool(self.suggestions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "analyzed": self.analyzed,
            "note": self.note,
            "metrics": self.metrics.to_dict(),
            "by_version": {k: v.to_dict() for k, v in self.by_version.items()},
            "findings": [f.to_dict() for f in self.findings],
            "suggestions": [s.to_dict() for s in self.suggestions],
            "alias_gap_top": [list(p) for p in self.alias_gap_top],
            "verification": self.verification.to_dict(),
        }


# ── 归因 · Analyzer ─────────────────────────────────────────────────────


def _rows_of(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if isinstance(r, dict)]


def _chosen_of(row: dict[str, Any]) -> str:
    return str(row.get("chosen", "") or "")


def _cands_of(row: dict[str, Any]) -> list[dict[str, Any]]:
    cands = row.get("candidates")
    return [c for c in cands if isinstance(c, dict)] if isinstance(cands, list) else []


def _cand_of(row: dict[str, Any], line: str) -> Optional[dict[str, Any]]:
    for cand in _cands_of(row):
        if str(cand.get("line", "") or "") == line:
            return cand
    return None


def _find_missed(rows: list[dict[str, Any]]) -> list[Finding]:
    """漏命中：``decision == 'asked'`` 且候选为空（弱信号反问的落盘形态）。"""
    hits = [(i, r) for i, r in enumerate(rows) if r.get("decision") == "asked" and not _cands_of(r)]
    if not hits:
        return []
    ev = [_evidence(r, i) for i, r in hits]
    return [
        _finding(
            ATTR_MISSED,
            "",
            f"{len(ev)} 条消息过了弱信号闸却**没有任何触发词/别名命中** ⇒ 覆盖缺口",
            ev,
        )
    ]


def _find_rejected(rows: list[dict[str, Any]]) -> list[Finding]:
    """落选：``rejected[]`` 非空 —— 谁击败了谁、被谁击败（零成本负样本）。"""
    out: list[Finding] = []
    beat: dict[tuple[str, str], list[int]] = {}
    for i, row in enumerate(rows):
        chosen = _chosen_of(row)
        rejected = row.get("rejected")
        rejected = [str(x) for x in rejected if str(x)] if isinstance(rejected, list) else []
        if not (chosen and rejected):
            continue
        for loser in rejected:
            beat.setdefault((chosen, loser), []).append(i)
    for (winner, loser), idxs in sorted(beat.items()):
        ev = [_evidence(rows[i], i, cand=_cand_of(rows[i], winner)) for i in idxs]
        out.append(
            _finding(
                ATTR_REJECTED,
                winner,
                f"「{winner}」在多命中消歧中 {len(idxs)} 次击败「{loser}」",
                ev,
            )
        )
    return out


def _find_false_hits(rows: list[dict[str, Any]]) -> list[Finding]:
    """误命中：走了自动归属，但结局是 ``corrected`` / ``abandoned``（最重要的反向指标）。

    🔴 结局全未知（``outcome == unknown``）时本函数返回空 —— **那不是「没有误命中」**，
    只是「没人告诉我们」。渲染侧必须据 :attr:`Metrics.correction_rate_measurable`
    把这个空集标成「不可测」（设计 §6.4 / §十）。
    """
    hits = [
        (i, r)
        for i, r in enumerate(rows)
        if r.get("decision") in ("auto", "selected")
        and _chosen_of(r)
        and str(r.get("outcome", "") or "") in NEGATIVE_OUTCOMES
    ]
    if not hits:
        return []
    ev = [_evidence(r, i, cand=_cand_of(r, _chosen_of(r))) for i, r in hits]
    return [
        _finding(
            ATTR_FALSE_HIT,
            "",
            f"{len(ev)} 次自动归属随后被纠正/放弃（outcome ∈ corrected|abandoned）",
            ev,
        )
    ]


def _find_low_confidence(rows: list[dict[str, Any]]) -> list[Finding]:
    """低置信：候选是 ``low``（别名）却走了 ``auto`` 直通 ⇒ 应降档走反问。"""
    hits: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for i, row in enumerate(rows):
        if row.get("decision") != "auto":
            continue
        for cand in _cands_of(row):
            if str(cand.get("confidence", "") or "") == CONFIDENCE_LOW:
                hits.append((i, row, cand))
    if not hits:
        return []
    ev = [_evidence(r, i, cand=c) for i, r, c in hits]
    return [
        _finding(
            ATTR_LOW_CONFIDENCE,
            "",
            f"{len(ev)} 次低置信候选（别名）走了直通 ⇒ 应降档反问",
            ev,
        )
    ]


# ── 建议生成 · Suggestions（只出建议，不自动改）─────────────────────────


def _flag(reason: str) -> str:
    return f" · 起因 {reason}" if reason else ""


def _suggest_alias(rows: list[dict[str, Any]], *, min_samples: int) -> list[Suggestion]:
    """补别名：漏命中反问 → **同一会话下一轮被确认**（链条）⇒ 上轮原话即别名样本。

    只认「紧邻下一条是同会话的 ``selected``」—— 那正是反问答复当轮消费的落盘形态。
    """
    by_chat: dict[tuple[str, str], list[int]] = {}
    for i, row in enumerate(rows):
        key = (str(row.get("profile", "") or ""), str(row.get("chat_id", "") or ""))
        by_chat.setdefault(key, []).append(i)

    phrase_rows: dict[tuple[str, str], list[int]] = {}
    for idxs in by_chat.values():
        for pos, i in enumerate(idxs[:-1]):
            miss_row = rows[i]
            if miss_row.get("decision") != "asked" or _cands_of(miss_row):
                continue
            nxt = rows[idxs[pos + 1]]
            if nxt.get("decision") != "selected":
                continue
            line = _chosen_of(nxt)
            if not line:
                continue
            for clause in alias_clauses(str(miss_row.get("msg", "") or "")):
                phrase_rows.setdefault((line, clause), []).append(i)

    out: list[Suggestion] = []
    for (line, phrase), idxs in sorted(phrase_rows.items()):
        if len(idxs) < min_samples:
            continue
        out.append(
            Suggestion(
                kind=SUG_ALIAS,
                line=line,
                summary=(
                    f"「{phrase}」在 {len(idxs)} 条漏命中消息里出现，随后用户确认是「{line}」"
                    f" ⇒ 建议加入 aliases"
                ),
                rows=tuple(sorted(set(idxs))),
                sample_count=len(idxs),
                counter_count=0,
                payload={"add_aliases": [phrase]},
                rule_version=str(rows[idxs[-1]].get("rule_version", "") or ""),
            )
        )
    return out


def _suggest_negative(rows: list[dict[str, Any]], *, min_samples: int) -> list[Suggestion]:
    """加否定词：误命中里**真正命中的那个词面**（``matched_by``）反复导致纠正 ⇒ 排除它。"""
    words: dict[tuple[str, str], list[int]] = {}
    for i, row in enumerate(rows):
        if row.get("decision") not in ("auto", "selected"):
            continue
        line = _chosen_of(row)
        if not line or str(row.get("outcome", "") or "") not in NEGATIVE_OUTCOMES:
            continue
        cand = _cand_of(row, line)
        word = str((cand or {}).get("matched_by", "") or "")
        if word:
            words.setdefault((line, word), []).append(i)

    out: list[Suggestion] = []
    for (line, word), idxs in sorted(words.items()):
        if len(idxs) < min_samples:
            continue
        out.append(
            Suggestion(
                kind=SUG_NEGATIVE,
                line=line,
                summary=(
                    f"「{word}」命中「{line}」后被纠正/放弃 {len(idxs)} 次 ⇒ 建议加入 negative"
                    f"{_flag('误命中')}"
                ),
                rows=tuple(sorted(set(idxs))),
                sample_count=len(idxs),
                counter_count=0,
                payload={"add_negative": [word]},
                rule_version=str(rows[idxs[-1]].get("rule_version", "") or ""),
            )
        )
    return out


def _suggest_priority(
    rows: list[dict[str, Any]],
    definitions: dict[str, BusinessLine],
    *,
    min_samples: int,
) -> list[Suggestion]:
    """调 priority：多命中消歧中某线对某线稳定取胜 ⇒ 抬高优先级（或让对手更具体）。"""
    beat: dict[tuple[str, str], list[int]] = {}
    for i, row in enumerate(rows):
        line = _chosen_of(row)
        rejected = row.get("rejected")
        if not (line and isinstance(rejected, list)):
            continue
        for loser in (str(x) for x in rejected if str(x)):
            beat.setdefault((line, loser), []).append(i)

    # 对手输赢总数（算胜率：只统计赢它 ≥ 阈值比例的情况）
    lost: dict[str, int] = {}
    for (_winner, loser), idxs in beat.items():
        lost[loser] = lost.get(loser, 0) + len(idxs)

    out: list[Suggestion] = []
    for (winner, loser), idxs in sorted(beat.items()):
        total = lost.get(loser, 0)
        if len(idxs) < min_samples or not total:
            continue
        rate = len(idxs) / total
        if rate < MIN_WIN_RATE:
            continue
        winner_line = definitions.get(winner)
        suggested = None
        if winner_line is not None:
            suggested = min(100, int(winner_line.priority) + 10)
        out.append(
            Suggestion(
                kind=SUG_PRIORITY,
                line=winner,
                summary=(
                    f"多命中消歧中「{winner}」对「{loser}」胜率 {rate:.0%}"
                    f"（{len(idxs)}/{total}） ⇒ 建议抬高「{winner}」priority"
                    + (f" 至 {suggested}" if suggested is not None else "")
                ),
                rows=tuple(sorted(set(idxs))),
                sample_count=len(idxs),
                counter_count=total - len(idxs),
                payload={
                    "set_priority": {"line": winner, "value": suggested},
                    "loser": loser,
                    "win_rate": round(rate, 4),
                },
                rule_version=str(rows[idxs[-1]].get("rule_version", "") or ""),
            )
        )
    return out


def _checklist_names_for_host(line: BusinessLine, host: str) -> list[str]:
    """由**同族既有清单**推导该 host 的清单名（host 词元替换，如
    ``ops-check-linux-checklist`` → ``ops-check-windows-checklist``）。

    只从**已绑定**的其它 host 清单推导（数据自证，不凭空命名）；无线索 ⇒ 空列表
    （此时建议仍出，但回写会明确拒绝「需人工指定清单名」，不做半截子改动）。
    """
    derived: list[str] = []
    for other, names in line.checklists.items():
        if other == host:
            continue
        token = f"-{other}-"
        for name in names:
            if token not in name:
                continue
            candidate = name.replace(token, f"-{host}-")
            if candidate not in derived:
                derived.append(candidate)
    return derived


def _suggest_ownership(
    rows: list[dict[str, Any]],
    definitions: dict[str, BusinessLine],
    *,
    min_samples: int,
) -> list[Suggestion]:
    """拆清单归属：某线在某 host 上被命中，但 ``checklists`` 未覆盖该 host ⇒ 归属缺口。

    建议带上**可推导的清单名**（同族既有清单做 host 词元替换）⇒ 人工确认后可经
    :func:`apply_suggestion` 回写（设计 §6.5 四类建议之「环境信号权重」）。
    """
    hits: dict[tuple[str, str], list[int]] = {}
    for i, row in enumerate(rows):
        line = _chosen_of(row)
        host = str(row.get("host", "") or "").strip().lower()
        if not (line and host):
            continue
        definition = definitions.get(line)
        if definition is None or host not in definition.host_profiles:
            continue
        if definition.checklists.get(host):
            continue  # 该 host 已有清单 ⇒ 无缺口
        hits.setdefault((line, host), []).append(i)

    out: list[Suggestion] = []
    for (line, host), idxs in sorted(hits.items()):
        if len(idxs) < min_samples:
            continue
        names = _checklist_names_for_host(definitions[line], host)
        tail = (
            f" ⇒ 建议补清单归属：{'、'.join(names)}"
            if names
            else " ⇒ 建议补清单归属（同族清单无线索，需人工指定清单名）"
        )
        out.append(
            Suggestion(
                kind=SUG_OWNERSHIP,
                line=line,
                summary=(
                    f"「{line}」在 host={host} 上被归属 {len(idxs)} 次，但 checklists 未覆盖该环境"
                    + tail
                ),
                rows=tuple(sorted(set(idxs))),
                sample_count=len(idxs),
                counter_count=0,
                payload={"host": host, "add_checklists": names},
                rule_version=str(rows[idxs[-1]].get("rule_version", "") or ""),
            )
        )
    return out


def _suggest_track_level(
    rows: list[dict[str, Any]],
    definitions: dict[str, BusinessLine],
    *,
    min_samples: int,
) -> list[Suggestion]:
    """置信档升降：按每条线自己的样本 + 纠正率推导（§6.6）。

    🔴 **纠正率不可测 ⇒ 一条档位建议都不出**（不是「不出升档」而已，是整条线的档位
    建议都不出）：唯一判据（纠正率）缺信号时，升档与降档**同样**没有依据。这正是
    §6.6「纠正率回升 ⇒ 自动降档」那条安全阀的现状 —— 信号没接上，安全阀就不会动作，
    于是任何线一旦凭假 0 升到高档（直通、不再反问），**再也不会因为它开始出错了退回来**。
    宁可不出建议（维持模板静态档），也不拿假 0 当证据。
    """
    stats: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        line = _chosen_of(row)
        if line:
            stats.setdefault(line, []).append(row)

    out: list[Suggestion] = []
    for line, line_rows in sorted(stats.items()):
        metrics = _collect_metrics(line_rows)
        # 阈值门：样本不足 ⇒ 不出建议（少样本 ⇒ 结论不可信；低档本来就是保守现状）
        if metrics.with_chosen < min_samples:
            continue
        # 测性关：结局全未知 ⇒ 纠正率是下界而非读数 ⇒ 不出档位建议（设计 §6.4 / §十）
        if not metrics.correction_rate_measurable:
            continue
        # 样本数 = 该线的归属次数（with_chosen）；纠正率取自同一段
        level = recommend_track_level(metrics.with_chosen, metrics.correction_rate, min_samples=min_samples)
        definition = definitions.get(line)
        current = (definition.track_level if definition is not None else "") or ""
        if current == level:
            continue
        direction = "升档（直通）" if level == TRACK_LEVEL_HIGH else "降档（每次反问）"
        out.append(
            Suggestion(
                kind=SUG_TRACK_LEVEL,
                line=line,
                summary=(
                    f"「{line}」样本 {metrics.with_chosen} 次、纠正率 {metrics.correction_rate:.0%}"
                    f" ⇒ 建议{direction} track_level={level}"
                ),
                rows=tuple(i for i, r in enumerate(rows) if _chosen_of(r) == line),
                sample_count=metrics.with_chosen,
                counter_count=metrics.corrected,
                payload={"track_level": level, "previous": current},
                rule_version=str(line_rows[-1].get("rule_version", "") or ""),
            )
        )
    return out


def _alias_gap_top(findings: Sequence[Finding], *, limit: int = 5) -> tuple[tuple[str, int], ...]:
    """别名缺口 TOP-N：漏命中里出现频次最高的短语（排序的影响面之一）。"""
    counter: dict[str, int] = {}
    for finding in findings:
        if finding.kind != ATTR_MISSED:
            continue
        for ev in finding.evidence:
            for clause in alias_clauses(ev.msg):
                counter[clause] = counter.get(clause, 0) + 1
    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    return tuple(ranked[:limit])


# ── 入口 · analyze ──────────────────────────────────────────────────────


def analyze(
    rows: Optional[Sequence[dict[str, Any]]] = None,
    *,
    log: Optional[BusinessLineEventLog] = None,
    definitions: Optional[dict[str, BusinessLine]] = None,
    dirs: Optional[Iterable[str]] = None,
    min_samples: Optional[int] = None,
    base_dir: str | None = None,
) -> AnalysisReport:
    """归因 + 建议 + 验证（**纯读** —— 不写任何东西）。

    语料入口恒为 :meth:`BusinessLineEventLog.read_all`（传 ``rows`` 仅测试 / 回放）。

    Args:
        rows: 事件行（缺省走 ``log.read_all()``）。
        log: 事件日志（缺省 :func:`default_log`）。
        definitions: 业务线定义集（缺省 ``load_all``）；仅部分建议需要它。
        dirs: 定义目录覆盖（测试 / 多部署）。
        min_samples: 样本门（缺省读配置，再缺省 :data:`MIN_SAMPLES`）。

    Returns:
        :class:`AnalysisReport` —— 空语料 ⇒ 零结论零建议（不报错、不产垃圾建议）。
    """
    if rows is None:
        rows = (log or default_log()).read_all()
    data = _rows_of(rows)
    if min_samples is None:
        min_samples = analyzer_min_samples(base_dir=base_dir)
    if definitions is None:
        try:
            definitions = load_all(dirs=dirs)
        except Exception:  # noqa: BLE001 - 定义坏了不阻断分析（建议让位于证据）
            definitions = {}

    if not data:
        return AnalysisReport(
            analyzed=0,
            metrics=Metrics(),
            by_version={},
            findings=(),
            suggestions=(),
            verification=verify_versions(()),
            note="语料为空（尚无消息流过网关 / 事件日志未生成）⇒ 不产生任何结论与建议",
        )

    findings: list[Finding] = []
    findings += _find_missed(data)
    findings += _find_rejected(data)
    findings += _find_false_hits(data)
    findings += _find_low_confidence(data)
    findings.sort(key=lambda f: (-len(f.evidence), f.kind, f.line))

    suggestions: list[Suggestion] = []
    suggestions += _suggest_alias(data, min_samples=min_samples)
    suggestions += _suggest_negative(data, min_samples=min_samples)
    suggestions += _suggest_priority(data, definitions, min_samples=min_samples)
    suggestions += _suggest_ownership(data, definitions, min_samples=min_samples)
    suggestions += _suggest_track_level(data, definitions, min_samples=min_samples)
    suggestions.sort(key=lambda s: (-s.sample_count, s.kind, s.line))

    by_version: dict[str, list[dict[str, Any]]] = {}
    for row in data:
        version = str(row.get("rule_version", "") or "") or "unknown"
        by_version.setdefault(version, []).append(row)
    metrics_by_version = {v: _collect_metrics(rs) for v, rs in by_version.items()}
    metrics = _collect_metrics(data)

    return AnalysisReport(
        analyzed=len(data),
        metrics=metrics,
        by_version=metrics_by_version,
        findings=tuple(findings),
        suggestions=tuple(suggestions),
        verification=verify_versions(data, min_samples=min_samples),
        alias_gap_top=_alias_gap_top(findings),
        note=_unmeasurable_note(metrics),
    )


def analyze_log(
    log: Optional[BusinessLineEventLog] = None,
    **kwargs: Any,
) -> AnalysisReport:
    """便捷入口：默认从缺省事件日志读（``$SHEPHERD_HOME/data/business_line_events.jsonl``）。"""
    return analyze(log=log or default_log(), **kwargs)


# ── 报告渲染 · Format（供复盘 / 飞书）───────────────────────────────────

_KIND_LABEL = {
    ATTR_MISSED: "漏命中",
    ATTR_REJECTED: "落选",
    ATTR_FALSE_HIT: "误命中",
    ATTR_LOW_CONFIDENCE: "低置信",
    SUG_ALIAS: "补别名",
    SUG_NEGATIVE: "加否定词",
    SUG_PRIORITY: "调 priority",
    SUG_OWNERSHIP: "拆清单归属",
    SUG_TRACK_LEVEL: "置信档",
    SUG_ROLLBACK: "回滚",
}

_VERDICT_LABEL = {
    VERDICT_IMPROVED: "📈 命中率提升",
    VERDICT_REGRESSED: "📉 命中率回落",
    VERDICT_UNCHANGED: "➖ 基本持平",
    VERDICT_INSUFFICIENT: "⚠️ 样本不足，暂无法判定",
}


def _unmeasurable_note(metrics: Metrics) -> str:
    """结局不可测时的**一句话说明**（读数纪律的载体 · 设计 §6.4 / §十）。

    测性可测 ⇒ 空串（正常报告不加噪音）。不可测 ⇒ 明确说「不可测」并说明为什么 ——
    这条说明是给**人和机器读方**共用的：谁都不许把 ``correction_rate`` 的 0
    当「没有误命中」。
    """
    if metrics.correction_rate_measurable:
        return ""
    if metrics.with_chosen:
        reason = (
            f"语料里 {metrics.with_chosen} 条归属行的 outcome **全为 {OUTCOME_UNKNOWN}**"
            f"（结局已知 0 条）"
        )
    else:
        reason = "语料里尚无归属行"
    return (
        f"结局不可测（outcome unmeasurable）：{reason} ⇒ 纠正率与误命中**不可测**"
        f"（不得把 0 读作「没有误命中」）· 本次不出置信档建议"
    )


def _correction_display(metrics: Metrics) -> str:
    """纠正率的**显示**：不可测就说「不可测」，**不许展示 0**（设计 §6.4 / §十）。"""
    if not metrics.correction_rate_measurable:
        return "不可测"
    return f"{metrics.correction_rate:.0%}"


def format_report(report: AnalysisReport, *, max_evidence: int = 3) -> str:
    """把报告渲染成人类可读文本（**效果不达预期也照报** —— 不只报成功）。"""
    if not report.analyzed:
        return f"🧭 业务线归因 · Business-line analysis\n\n{report.note}"

    m = report.metrics
    lines = [
        "🧭 业务线归因报告 · Business-line analysis",
        "",
        f"样本 {report.analyzed} 条 · 命中率 {m.hit_rate:.0%} · 反问命中率 {m.ask_hit_rate:.0%}"
        f" · 纠正率 {_correction_display(m)} · 消歧准确率 {m.disambiguation_accuracy:.0%}",
    ]
    if report.note:
        # 全不可测：analyze 已备好说明（含「为什么」与「不许读作 0」）
        lines.append("")
        lines.append(f"🔴 {report.note}")
    elif m.correction_unknown:
        # 部分可测：数字照给，但**标明它是下界**（还有行没结局）
        lines.append("")
        lines.append(
            f"⚠️ 结局部分可测：归属行 {m.with_chosen} 条里 {m.correction_unknown} 条 outcome 未知"
            f" ⇒ 纠正率 {m.correction_rate:.0%} 是**下界**（真值只可能更高）"
        )

    ver = report.verification
    lines.append(
        f"\n▌验证（上一批效果）：{_VERDICT_LABEL.get(ver.verdict, ver.verdict)}"
        + (f"  Δ={ver.delta:+.1%}（{ver.baseline} → {ver.current}）" if ver.baseline else "")
    )
    if ver.rollback is not None:
        lines.append(f"   🔴 {ver.rollback.summary}")

    lines.append(f"\n▌归因（{len(report.findings)} 类）")
    for finding in report.findings:
        lines.append(f"· [{_KIND_LABEL.get(finding.kind, finding.kind)}] {finding.summary}")
        for ev in finding.evidence[:max_evidence]:
            where = f"#{ev.row}"
            what = f"「{ev.matched_by}」" if ev.matched_by else "（无词面）"
            lines.append(f"    - {where} {what} {ev.msg[:40]} · v={ev.rule_version}")
    if not m.correction_rate_measurable:
        # 误命中在「无结局信号」时必然是空集 —— 空集会被读成「一次没误命中」，
        # 所以这里**显式占位**：不可测就是不可测，不留给读者想象空间（设计 §6.3 / §十）。
        lines.append(
            f"· [误命中] **不可测** —— 归因判据挂在 outcome 上，而语料里 outcome 全为 "
            f"{OUTCOME_UNKNOWN} ⇒ 不得读作「0 次误命中」"
        )

    if report.alias_gap_top:
        top = "、".join(f"{p}×{n}" for p, n in report.alias_gap_top)
        lines.append(f"\n▌别名缺口 TOP-N：{top}")

    lines.append(f"\n▌建议（{len(report.suggestions)} 条 · 需人工确认后才回写）")
    if not report.suggestions:
        lines.append("· （无 —— 样本未过阈值或未见稳定模式）")
    for sug in report.suggestions:
        lines.append(
            f"· [{_KIND_LABEL.get(sug.kind, sug.kind)}] {sug.summary}"
            f"（样本 {sug.sample_count} / 反例 {sug.counter_count}；依据事件行 {list(sug.rows)}）"
        )
    return "\n".join(lines)


# ── 回写与留痕 · Writeback & trail（C3 · 必须人工确认）──────────────────

TRAIL_FILENAME = "business_line_trail.jsonl"

#: 路径覆盖环境变量（测试 / 多部署）· Path override.
TRAIL_PATH_ENV = "SHEPHERD_BUSINESS_LINE_TRAIL"


def default_trail_path() -> str:
    """缺省留痕路径 · ``$SHEPHERD_HOME/data/business_line_trail.jsonl``。"""
    override = os.environ.get(TRAIL_PATH_ENV, "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(get_data_dir(), TRAIL_FILENAME)


@dataclass(frozen=True)
class WritebackResult:
    """回写结果（含留痕去向；``ok=False`` 时 ``reason`` 说明为何被拒）。"""

    ok: bool
    kind: str
    line: str
    path: str = _EMPTY
    applied: tuple[str, ...] = ()
    rule_version_before: str = _EMPTY
    rule_version_after: str = _EMPTY
    trail_path: str = _EMPTY
    reason: str = _EMPTY

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "kind": self.kind,
            "line": self.line,
            "path": self.path,
            "applied": list(self.applied),
            "rule_version_before": self.rule_version_before,
            "rule_version_after": self.rule_version_after,
            "trail_path": self.trail_path,
            "reason": self.reason,
        }


#: 仍**拒绝**自动回写的建议类（人工动作，不做半截子改动）。
_REFUSED_KINDS = {
    SUG_ROLLBACK: "回滚由人工执行（改回定义 / git revert）· rollback is a human action",
}


def _definition_file(key: str, dirs: Optional[Iterable[str]]) -> Optional[Path]:
    """定位某业务线的定义文件（``dirs`` 顺序 = 加载优先级；只找已存在的那一个）。"""
    from ..flow.business_line import DEFINITION_SUFFIXES, definition_dirs

    for base in definition_dirs(dirs):
        root = Path(base)
        if not root.is_dir():
            continue
        for suffix in DEFINITION_SUFFIXES:
            candidate = root / f"{key}{suffix}"
            if candidate.is_file():
                return candidate
    return None


def _append_list_items(lines: list[str], key: str, items: Sequence[str]) -> tuple[list[str], list[str]]:
    """在 ``key:`` 列表块里追加条目（**行级编辑 ⇒ 保留注释与既有排版**）。

    Returns:
        ``(新行列表, 实际追加的条目)``。
    """
    existing: set[str] = set()
    out = list(lines)
    start = None
    for i, raw in enumerate(out):
        if re.match(rf"^{re.escape(key)}\s*:", raw):
            start = i
            break
    pending = [it for it in items if it and it not in existing]

    if start is None:
        if not pending:
            return out, []
        block = [f"\n{key}:\n"] + [f"  - {it}\n" for it in pending]
        return out + block, list(pending)

    header = out[start]
    # 行内形态 ``key: []`` / ``key:``
    value = header.split(":", 1)[1].strip()
    if value and not value.startswith("#"):
        # 行内非空列表（``key: [a, b]``）⇒ 改成块形态，保留既有项
        inline = value.strip("[]")
        existing = {x.strip().strip("\"'") for x in inline.split(",") if x.strip()}
        pending = [it for it in items if it and it not in existing]
        if not pending:
            return out, []
        out[start] = f"{key}:\n"
        body = [f"  - {it}\n" for it in sorted(existing)] + [f"  - {it}\n" for it in pending]
        return out[: start + 1] + body + out[start + 1:], list(pending)

    # 块形态：扫到下一个顶层键为止，收集既有条目
    end = start + 1
    while end < len(out) and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*:", out[end]):
        item = out[end].strip()
        if item.startswith("- "):
            existing.add(item[2:].strip().strip("\"'"))
        end += 1
    pending = [it for it in items if it and it not in existing]
    if not pending:
        return out, []
    insert_at = end
    while insert_at > start + 1 and not out[insert_at - 1].strip():
        insert_at -= 1
    return out[:insert_at] + [f"  - {it}\n" for it in pending] + out[insert_at:], list(pending)


def _set_scalar(lines: list[str], key: str, value: str) -> tuple[list[str], bool]:
    """替换顶层标量（``track_level`` / ``priority``）；不存在则追加。"""
    for i, raw in enumerate(lines):
        if re.match(rf"^{re.escape(key)}\s*:", raw):
            if raw.rstrip("\n") == f"{key}: {value}":
                return lines, False
            return lines[:i] + [f"{key}: {value}\n"] + lines[i + 1:], True
    return lines + [f"\n{key}: {value}\n"], True


def _top_level_key_index(lines: list[str], key: str) -> Optional[int]:
    """找顶层键（行首 ``key:``，不带缩进）的行号。"""
    for i, raw in enumerate(lines):
        if re.match(rf"^{re.escape(key)}\s*:", raw):
            return i
    return None


def _set_checklist_host(lines: list[str], host: str, names: Sequence[str]) -> tuple[list[str], list[str]]:
    """在 ``checklists:`` 映射里补一条 ``host: [清单名...]``（**行级编辑 ⇒ 保留注释与排版**）。

    - 无 ``checklists:`` 键 ⇒ 追加整块
    - 已有该 host 条目 ⇒ **幂等**（返回空 ⇒ 无改动）
    - 行内形态（``checklists: {}`` / ``checklists: {linux: [x]}``）⇒ 展开为块形态后追加

    Returns:
        ``(新行列表, 实际补入的清单名)``。
    """
    out = list(lines)
    pending = [str(n).strip() for n in names if str(n).strip()]
    start = _top_level_key_index(out, "checklists")

    if start is None:
        block = ["\n", "checklists:\n", f"  {host}:\n"] + [f"    - {n}\n" for n in pending]
        return out + block, list(pending)

    header = out[start]
    inline = header.split(":", 1)[1].strip()
    if inline and not inline.startswith("#"):
        # 行内形态：展开为块形态（保留既有条目），再加新 host
        if inline.startswith("{") or inline.startswith("["):
            parsed = yaml.safe_load(inline) or {}
            if not isinstance(parsed, dict):
                raise ValueError(f"checklists 行内形态不是映射 · inline checklists is not a mapping: {inline}")
            existing = {str(k).strip().lower(): [str(n).strip() for n in (v or [])] for k, v in parsed.items()}
        else:
            raise ValueError(f"checklists 行内形态无法解析 · cannot parse inline checklists: {inline}")
        if host in existing:
            return out, []
        body: list[str] = []
        for key, values in existing.items():
            body.append(f"  {key}:\n")
            body += [f"    - {n}\n" for n in values]
        body += [f"  {host}:\n"] + [f"    - {n}\n" for n in pending]
        return out[:start] + [f"{header.split(':', 1)[0]}:\n"] + body + out[start + 1:], list(pending)

    # 块形态：扫到下一个顶层键为止
    end = start + 1
    while end < len(out) and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*:", out[end]):
        end += 1
    for raw in out[start + 1:end]:
        if re.match(rf"^\s+{re.escape(host)}\s*:", raw):
            return out, []  # 已有该 host ⇒ 幂等

    insert_at = end
    while insert_at > start + 1 and not out[insert_at - 1].strip():
        insert_at -= 1
    block = [f"  {host}:\n"] + [f"    - {n}\n" for n in pending]
    return out[:insert_at] + block + out[insert_at:], list(pending)


def _apply_to_definition(suggestion: Suggestion, path: Path) -> list[str]:
    """按建议类型改定义文件（返回实际改动描述；不做任何 IO 外的副作用）。"""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    applied: list[str] = []

    if suggestion.kind == SUG_ALIAS:
        lines, added = _append_list_items(lines, "aliases", suggestion.payload.get("add_aliases", []))
        applied += [f"aliases += {a}" for a in added]
    elif suggestion.kind == SUG_NEGATIVE:
        lines, added = _append_list_items(lines, "negative", suggestion.payload.get("add_negative", []))
        applied += [f"negative += {a}" for a in added]
    elif suggestion.kind == SUG_PRIORITY:
        target = suggestion.payload.get("set_priority") or {}
        value = target.get("value")
        if value is not None:
            lines, changed = _set_scalar(lines, "priority", str(int(value)))
            if changed:
                applied.append(f"priority = {int(value)}")
    elif suggestion.kind == SUG_TRACK_LEVEL:
        value = str(suggestion.payload.get("track_level", "") or "")
        if value:
            lines, changed = _set_scalar(lines, "track_level", f'"{value}"')
            if changed:
                applied.append(f'track_level = "{value}"')
    elif suggestion.kind == SUG_OWNERSHIP:
        target_host = str(suggestion.payload.get("host", "") or "").strip().lower()
        names = [str(n) for n in (suggestion.payload.get("add_checklists") or []) if str(n).strip()]
        if not target_host:
            raise ValueError("ownership 建议缺少 host · missing host")
        if not names:
            raise ValueError(
                "ownership 建议未给出清单名（同族既有清单无线索）⇒ 需人工指定 · no checklist name derived"
            )
        lines, added = _set_checklist_host(lines, target_host, names)
        applied += [f"checklists[{target_host}] += {n}" for n in added]
    else:
        raise ValueError(f"不支持的建议类型 · unsupported suggestion kind: {suggestion.kind}")

    if applied:
        path.write_text("".join(lines), encoding="utf-8")
    return applied


def _append_trail(entry: dict[str, Any], trail_path: str) -> None:
    """留痕（append-only JSONL；失败静默 —— 统计不阻塞主流程）。"""
    try:
        Path(trail_path).parent.mkdir(parents=True, exist_ok=True)
        with open(trail_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:  # noqa: BLE001 - 留痕是附加数据
        pass


def read_trail(path: Optional[str] = None) -> list[dict[str, Any]]:
    """读取留痕（坏行跳过保其余，与事件日志同策）。"""
    target = Path(path or default_trail_path())
    if not target.is_file():
        return []
    out: list[dict[str, Any]] = []
    with open(target, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def apply_suggestion(
    suggestion: Suggestion,
    *,
    confirmed_by: str,
    dirs: Optional[Iterable[str]] = None,
    trail_path: Optional[str] = None,
    register: bool = True,
) -> WritebackResult:
    """把一条建议**在人工确认后**回写进业务线定义 + 登记表，并留痕（C3）。

    🔴 **硬约束 3**：``confirmed_by`` 为空（或纯空白）⇒ **拒绝**，一个字节都不写。
    分析器自己不得改定义 —— 本函数是唯一回写入口，且必须显式带上确认人。

    流程：改 ``business_lines/*.yaml``（行级编辑、保注释）→ **重新解析校验**（坏定义绝不落盘）
    → 登记 ``business_lines`` 表 → 追加留痕（建议 / 依据事件行 / 确认人 / 改前改后 /
    ``rule_version`` 变化）→ 返回结果。

    Returns:
        :class:`WritebackResult`；被拒时 ``ok=False`` 且 ``reason`` 说明原因。
    """
    trail = trail_path or default_trail_path()
    before = definitions_fingerprint(dirs=dirs)

    who = (confirmed_by or "").strip()
    if not who:
        return WritebackResult(
            ok=False,
            kind=suggestion.kind,
            line=suggestion.line,
            rule_version_before=before,
            trail_path=trail,
            reason="回写必须人工确认：confirmed_by 为空 ⇒ 拒绝（设计 §6.5 只出建议）",
        )

    if suggestion.kind in _REFUSED_KINDS:
        return WritebackResult(
            ok=False,
            kind=suggestion.kind,
            line=suggestion.line,
            rule_version_before=before,
            trail_path=trail,
            reason=_REFUSED_KINDS[suggestion.kind],
        )

    path = _definition_file(suggestion.line, dirs)
    if path is None:
        return WritebackResult(
            ok=False,
            kind=suggestion.kind,
            line=suggestion.line,
            rule_version_before=before,
            trail_path=trail,
            reason=f"找不到业务线定义文件 · no definition file for '{suggestion.line}'",
        )

    original = path.read_text(encoding="utf-8")
    try:
        applied = _apply_to_definition(suggestion, path)
        # 校验：坏定义绝不落盘（定义是仓库内可审阅资产，改坏必须响亮）
        load_all(dirs=dirs)
    except Exception as exc:  # noqa: BLE001 - 回写失败 ⇒ 还原文件，绝不留下半截改动
        path.write_text(original, encoding="utf-8")
        return WritebackResult(
            ok=False,
            kind=suggestion.kind,
            line=suggestion.line,
            path=str(path),
            rule_version_before=before,
            trail_path=trail,
            reason=f"回写未生效（已还原）· writeback reverted: {exc}",
        )

    if not applied:
        return WritebackResult(
            ok=False,
            kind=suggestion.kind,
            line=suggestion.line,
            path=str(path),
            rule_version_before=before,
            trail_path=trail,
            reason="定义里已有同样的条目 ⇒ 无改动（幂等）· no change needed",
        )

    after = definitions_fingerprint(dirs=dirs)
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "suggestion": suggestion.to_dict(),
        "evidence_rows": list(suggestion.rows),
        "evidence_digest": _evidence_digest(suggestion),
        "confirmed_by": who,
        "before": {"rule_version": before},
        "after": {"rule_version": after},
        "applied": applied,
        "path": str(path),
    }
    _append_trail(entry, trail)

    if register:
        try:
            from ..flow import business_line_store

            business_line_store.register_all(dirs=dirs, created_by=who)
            # 一行诊断（设计 §三.2 的读方）：回写之后「生效的是哪层 / 哪版 / 什么指纹」当场可查
            business_line_store.report(suggestion.line, dirs=dirs)
        except Exception as exc:  # noqa: BLE001 - 登记失败不改写结论（定义已落地，可重登记）
            print(
                "⚠️ [business-line] 登记/诊断失败 ⇒ 定义已落地、表可重登记 "
                f"(registry sync failed): {exc}",
                flush=True,
            )

    return WritebackResult(
        ok=True,
        kind=suggestion.kind,
        line=suggestion.line,
        path=str(path),
        applied=tuple(applied),
        rule_version_before=before,
        rule_version_after=after,
        trail_path=trail,
        reason="",
    )


def _evidence_digest(suggestion: Suggestion) -> str:
    """建议所依据事件行的指纹（「依据哪些事件」可回溯且抗篡改）。"""
    payload = json.dumps(
        {"rows": list(suggestion.rows), "rule_version": suggestion.rule_version},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
