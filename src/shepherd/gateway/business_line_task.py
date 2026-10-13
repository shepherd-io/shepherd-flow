"""业务线归因分析的**调度接线** —— 把「已建好但没通电」的分析器接上复盘 tick。

机制（为什么是这份形态）：

- **复用 tick，不起第二个定时器**：本模块**没有**循环、``sleep``、线程与 cron 条目 ——
  它是 ``gateway/learning_task.run_learning_loop`` 里的一步（Step 2.5，
  ``CuratorReflector`` 之后、发消息之前）。多一套排班 = 多一套漂移源。
- **判据与复盘判据分开**（设计 §6.5 / §6.7）：复盘的「到点」看**新会话数**，
  分析器的「到点」看**自上次分析以来的事件条数**（阈值 = ``min_samples``）。
  两者**不合成一个判据**、也不复用 ``decide_review``：口径不同，合成一个就会互相
  绑架（复盘攒够 3 条会话时业务线语料可能一条都没有，反之亦然）。
- **自己的水位线**（:func:`analysis_watermark_at`）：分析器用**自己**的事件行
  （``learning_events`` 里 ``event_type = business_line_analysis``）当水位线，
  不读复盘时钟（``reflection_run``）—— 一个事实一个来源；两套时钟漂移正是
  ``learning_task.review_watermark_at`` 文档里那次事故的成因。
- **门控**：只对 :func:`analyzer_should_run` 为真的执行者跑（默认牧羊人）。别的
  profile（Hermes 侧）连语料都不读、留痕也不打 —— 返回 ``not-applicable``：
  「本执行者不接这条路径」**不是**「跳过」，两者必须分得开。
- **旁路**：整段失败只留痕（``failed``），绝不影响复盘主链路（对齐 Step 3.5
  「结论入收件箱」的既有旁路纪律）。
- **绝不自动回写**（设计 §6.5 硬约束 3）：本模块**不调用** ``apply_suggestion``。
  建议的唯一落点是**复盘结论收件箱**（``review_insight_inbox.deliver``，``kind=suggestion``）：
  智能体读回上下文，人决定要不要 ``apply_suggestion(confirmed_by=…)``。

留痕（三态 + 失败态 + 不适用态 · 对齐 ``trace_review_outcome`` 的纪律）：

    ran             跑了，产出建议并已入收件箱
    no-finding      跑了，但无建议 ⇒ 按设计沉默
    skipped         判据不满足，带原因（``no-new-events`` / ``below-threshold``）
    failed          🔴 跑了出错 —— 与「静默」必须分得开
    not-applicable  本执行者不是指定者（不打留痕，连语料都不读）

写库失败不致命：水位线没前进 ⇒ 下一轮重跑，收件箱按**内容指纹**去重 ⇒ 不会重复打扰。

Design: docs/design/business-line.md §6.7（埋点纪律）/ §6.8（运行位置与开关）
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence

from ..flow.business_line_events import BusinessLineEventLog, ts_epoch
from ..learning import business_line_analyzer as analyzer
from ..paths import get_runtime_db_path
from . import review_insight_inbox as inbox

logger = logging.getLogger(__name__)

# ── 水位线事件名 · Watermark event type ──────────────────────────────────
# 与复盘时钟共用**同一张** ``learning_events``（migrations/012），行按 event_type
# 区分：``reflection_run`` = 复盘时钟，``business_line_analysis`` = 分析时钟。
# 「自上次分析以来有多少条事件」是**另一个事实**，所以是另一组行。
ANALYSIS_CLOCK_EVENT = "business_line_analysis"

# ── 判据原因值 · Skip/trigger reason codes（日志与测试共用，避免手写字面量）──
SKIP_NO_EVENTS = "no-new-events"
SKIP_BELOW_THRESHOLD = "below-threshold"
SKIP_NOT_DESIGNATED = "not-designated-agent"
TRIGGER_TRIGGERED = "triggered"

# ── 一轮分析的结果取值 · Outcomes of one analysis tick ───────────────────
OUTCOME_RAN = "ran"
OUTCOME_NO_FINDING = "no-finding"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"
OUTCOME_NOT_APPLICABLE = "not-applicable"

#: 结果取值集合 —— 供查询 / 测试引用，避免手写字面量。
ANALYSIS_OUTCOMES: tuple[str, ...] = (
    OUTCOME_RAN,
    OUTCOME_NO_FINDING,
    OUTCOME_SKIPPED,
    OUTCOME_FAILED,
    OUTCOME_NOT_APPLICABLE,
)

#: 建议文本上限 —— 与收件箱同一口径（``review_insight_inbox.FIELD_LIMIT``），
#: 收件箱是「结论」不是原文转录；指纹按**截断后**的文本算，故这里先截。
ITEM_TEXT_LIMIT = inbox.FIELD_LIMIT

#: 一屏证据行数上限（建议文本里列出依据事件行）· Evidence rows shown.
_EVIDENCE_ROWS_SHOWN = 8


# ═══════════════════════════════════════════════════════════
# 分析时钟 · The analysis clock（持久化水位线，重启不重置）
# ═══════════════════════════════════════════════════════════
# 🔴 为什么本模块自带一份时钟实现，而不是复用 ``learning_task`` 的那一份：
#    ``learning_task`` 的时钟把「复盘这一个事实」写死在实现里（事件名硬编码
#    ``REVIEW_CLOCK_EVENT``、进程内兜底字典 ``_LAST_TICK_IN_PROCESS`` 只按
#    profile 键）。要让两者共用一份实现，就得给两边都加维度（事件名 + 兜底键），
#    于是两条**本该互不相干**的旁路被绑在一起 —— 而这正是本卡要避免的耦合。
#    表是同一张（``learning_events``）、DDL 与 ``migrations/012`` 逐字同构，
#    差别只在 ``event_type``：一个事实一个来源。
#
# 与复盘时钟的两处刻意差异（都是「因为事实不同」）：
#   ① 无进程内兜底：分析器**不做节流**（节流由复盘的 6h tick 天然提供），
#      没有 delay 计算 ⇒ 不存在「兜底时钟防空转热循环」的需求；
#   ② tick 行在**分析成功之后**才落：写失败的代价只是下一轮重跑（收件箱按内容
#      指纹去重 ⇒ 重复入队不会打扰人）。复盘必须先落（它要用时钟算 delay）。


def runtime_db_path(db_path: str = "") -> str:
    """运行库路径 · Resolve runtime.db（参数 > ``SHEPHERD_RUNTIME_DB_PATH`` > 默认）。

    与 ``paths.get_runtime_db_path`` **同一出口**；每次调用重新解析（不缓存），
    测试与多部署切换 env 立即生效。
    """
    return os.path.expanduser(db_path) if db_path else os.path.expanduser(get_runtime_db_path())


def _runtime_connect(path: str) -> sqlite3.Connection:
    """建连（与 ``learning_task._runtime_connect`` 同款写锁容忍）。"""
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_analysis_clock_schema(conn: sqlite3.Connection) -> None:
    """自愈事件表 —— **与 migrations/012 及 learning_task 同构**（老库缺表时补建）。

    ⚠️ 与复盘时钟同一张表：``CREATE TABLE IF NOT EXISTS`` 对已存在但 schema 漂移的
    表是空操作，所以写入时间戳**显式给值**，绝不依赖列默认值（老库的
    ``created_at TEXT`` 没有 DEFAULT ⇒ 靠默认值会落成 NULL、水位线永远读不回来）。
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_learning_events_profile "
        "ON learning_events(profile_id, event_type)"
    )


def _parse_tick_ts(value) -> Optional[datetime]:
    """解析 runtime.db 时间戳（``YYYY-MM-DD HH:MM:SS``，本地时间）。"""
    if not value:
        return None
    text = str(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def analysis_watermark_at(profile_id: str, *, db_path: str = "") -> Optional[datetime]:
    """分析水位线 · Analysis watermark — 「自上次分析以来」的**唯一真源**。

    取 ``learning_events`` 里 ``event_type = business_line_analysis`` 且
    ``profile_id`` 匹配的 ``MAX(created_at)``。纯 DB 读（不含任何进程内兜底）。
    从未分析过 / 库不存在 / 查询失败 ⇒ ``None``（调用方按「首次运行」处理）。
    """
    path = runtime_db_path(db_path)
    if not os.path.isfile(path):
        return None
    try:
        conn = _runtime_connect(path)
        try:
            _ensure_analysis_clock_schema(conn)
            row = conn.execute(
                "SELECT MAX(created_at) AS last FROM learning_events "
                "WHERE event_type = ? AND profile_id = ?",
                (ANALYSIS_CLOCK_EVENT, profile_id),
            ).fetchone()
            return _parse_tick_ts(row["last"] if row else None)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 读不到水位线 ⇒ 视作首次运行
        logger.warning("Business-line analysis: watermark load failed: %s", exc)
        return None


def record_analysis_tick(
    profile_id: str, *, detail: Optional[dict] = None, db_path: str = ""
) -> Optional[int]:
    """落一次「分析已跑」记录 · Persist the analysis clock tick.

    只在**分析真的跑过**之后调用（见本段顶部第 ② 条差异）—— 跳过与失败都不落行，
    于是水位线不前进、那批事件留给后面的轮次。``detail`` 先存下本轮的事实（样本数 /
    阈值），结果三态稍后由 :func:`amend_analysis_tick` 回填同一行。

    Returns:
        这一行的 rowid；库不可写 ⇒ ``None``（不致命：下一轮重跑，收件箱去重兜底）。
    """
    path = runtime_db_path(db_path)
    if not os.path.isfile(path):
        return None
    try:
        conn = _runtime_connect(path)
        try:
            _ensure_analysis_clock_schema(conn)
            cur = conn.execute(
                "INSERT INTO learning_events"
                "(event_type, profile_id, summary_json, created_at) "
                "VALUES (?, ?, ?, datetime('now', 'localtime'))",
                (ANALYSIS_CLOCK_EVENT, profile_id,
                 json.dumps(detail or {}, ensure_ascii=False)),
            )
            row_id = cur.lastrowid
            conn.commit()
            return int(row_id) if row_id is not None else None
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 水位线是旁路数据
        logger.warning("Business-line analysis: tick record failed: %s", exc)
        return None


def amend_analysis_tick(row_id: Optional[int], outcome: dict, *, db_path: str = "") -> bool:
    """把**结果三态**补进那一轮的分析行 · Amend the tick row with its outcome.

    一轮分析始终只有一行留痕，且这一行能回答「跑了没 / 跳过为什么 / 出没出建议」。
    返回是否写入成功；失败只记日志（给人看的那一半由 ``print`` 保证）。
    """
    if not row_id:
        return False
    path = runtime_db_path(db_path)
    if not os.path.isfile(path):
        return False
    try:
        conn = _runtime_connect(path)
        try:
            _ensure_analysis_clock_schema(conn)
            row = conn.execute(
                "SELECT summary_json FROM learning_events WHERE id = ?", (int(row_id),)
            ).fetchone()
            if row is None:
                return False
            try:
                merged = json.loads(row["summary_json"] or "{}")
                if not isinstance(merged, dict):
                    merged = {}
            except Exception:  # noqa: BLE001 - 旧行不是 JSON ⇒ 以新结果为准
                merged = {}
            merged.update({k: v for k, v in (outcome or {}).items() if v is not None})
            conn.execute(
                "UPDATE learning_events SET summary_json = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), int(row_id)),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 留痕写失败不改写结论
        logger.warning("Business-line analysis: outcome amend failed: %s", exc)
        return False


# ═══════════════════════════════════════════════════════════
# 到点判据 · Trigger criterion（纯函数：不读库、不写任何东西）
# ═══════════════════════════════════════════════════════════


@dataclass(frozen=True)
class AnalysisDecision:
    """一轮业务线分析的触发判定 · Outcome of the trigger criterion.

    🔴 **不是** ``ReviewDecision`` 的复用：那边数的是**新会话**，这边数的是
    **新事件**（业务线语料条数），阈值也来自各自的配置。
    """

    should_run: bool
    reason: str
    new_events: int
    threshold: int
    seconds_since_last_analysis: Optional[float]


def _effective_threshold(threshold) -> int:
    """阈值规范化：``<= 0`` / 非法 ⇒ 0，表示**阈值层被关掉**（有新事件就分析）。

    与复盘的 ``_normalize_threshold`` 同语义（可摘除的层），但取值来源是
    ``business_line.analyzer.min_samples``。
    """
    try:
        value = int(threshold)
    except (TypeError, ValueError):
        return analyzer.MIN_SAMPLES
    return value if value > 0 else 0


def count_new_events(rows: Sequence[dict[str, Any]], since: Optional[datetime]) -> int:
    """自 ``since`` 以来落盘的事件条数 · Events landed since the watermark.

    ``since is None`` ⇒ **整份语料都算「新」**（首次运行）。这与复盘的「首次静默」
    刻意不同：复盘若用「最近 N 小时」这类**滑动窗口**会复活它的历史 bug，而分析器
    读的是**整份 append-only 语料**（没有窗口语义），首轮直接分析既安全、也避免
    「装好了永远不跑」。

    时间戳按 :func:`business_line_events.ts_epoch` 解析（与保留策略**同一份实现**）；
    解析不出来的行按「新」计（宁可多跑一轮，不可因畸形时间戳丢素材）。
    """
    rows = list(rows or [])
    if since is None:
        return len(rows)
    cutoff = since.timestamp()
    return sum(
        1 for row in rows
        if ts_epoch((row or {}).get("ts", "")) > cutoff
    )


def decide_business_line_analysis(
    new_event_count: int,
    last_analysis_at: Optional[datetime],
    *,
    threshold: int = analyzer.MIN_SAMPLES,
    now: Optional[datetime] = None,
) -> AnalysisDecision:
    """到点判据 · Trigger criterion —— 业务线分析该不该跑（**纯函数**）。

    按序判定（顺序即优先级）：

    1. **无新事件** ⇒ 不跑（``no-new-events``）—— 语料没长，重跑只会得到同一份结论
    2. **新事件数 < 阈值**（默认 ``min_samples`` = 3）⇒ 不跑（``below-threshold``）
       —— 少样本的结论不可信，攒着留给后面的轮次
    3. 其余 ⇒ 跑（``triggered``）

    🔴 **没有时间节流**：节流由复盘的 6h tick 天然提供（本函数只被 tick 调用），
    再立一个 interval 就是给同一个事实造第二套时钟 —— 那正是要避免的漂移。
    ``last_analysis_at`` 只用于留痕（「距上次分析多久」），不参与判定。
    """
    effective = _effective_threshold(threshold)
    now = now or datetime.now()
    elapsed = (
        None if last_analysis_at is None
        else (now - last_analysis_at).total_seconds()
    )

    if new_event_count <= 0:
        return AnalysisDecision(False, SKIP_NO_EVENTS, 0, effective, elapsed)
    if effective > 0 and new_event_count < effective:
        return AnalysisDecision(
            False, SKIP_BELOW_THRESHOLD, new_event_count, effective, elapsed
        )
    return AnalysisDecision(
        True, TRIGGER_TRIGGERED, new_event_count, effective, elapsed
    )


# ═══════════════════════════════════════════════════════════
# 一轮分析的产物 · Result of one analysis tick
# ═══════════════════════════════════════════════════════════


@dataclass(frozen=True)
class AnalysisRun:
    """一轮分析的结果（返回值 —— 供调用方留痕 / 测试断言，不做副作用）。"""

    outcome: str
    reason: str = ""
    new_events: int = 0
    threshold: int = 0
    analyzed: int = 0
    findings: int = 0
    suggestions: int = 0
    queued_id: Optional[int] = None
    duplicates: int = 0
    tick_row: Optional[int] = None
    error: str = ""
    #: 本轮语料的**纠正率可测性**（``report.metrics.correction_rate_measurable``）。
    #: ``None`` = 这一轮没读到语料（跳过 / 不适用）⇒ 无从谈起；``False`` = 读了，
    #: 但结局全未知 ⇒ 纠正率与误命中不可测，读数方必须照此展示（设计 §6.4 / §十）。
    correction_measurable: Optional[bool] = None

    @property
    def applicable(self) -> bool:
        """本执行者是否接这条路径（``not-applicable`` = 门控未过）。"""
        return self.outcome != OUTCOME_NOT_APPLICABLE

    def to_trace_payload(self) -> dict[str, Any]:
        """回填进分析行的结果字段（对齐 ``trace_review_outcome`` 的 payload）。"""
        return {
            "outcome": self.outcome,
            "reason": self.reason or None,
            "new_events": int(self.new_events),
            "threshold": int(self.threshold),
            "analyzed": int(self.analyzed),
            "findings": int(self.findings),
            "suggestions": int(self.suggestions),
            "queued_id": self.queued_id,
            "duplicates": int(self.duplicates),
            "error": self.error or None,
            # 可测性一并留痕：事后能回答「那一轮为什么没出档位建议」（None 被 amend 丢弃）
            "correction_rate_measurable": self.correction_measurable,
        }

    def to_trace_extra(self) -> dict[str, Any]:
        """给复盘那一行**捎带**的字段（本执行者不接这条路径 ⇒ 空）。

        为什么捎带：跳过态没有自己的行（水位线不前进，见顶部的第 ② 条差异），
        于是「业务线这一轮为什么没跑」需要一个可查的去处 —— 复盘 tick 行就是那个
        去处。分析器自己跑过的那一轮有自己的行（``tick_row``），不靠这里。
        """
        if not self.applicable:
            return {}
        return {
            "business_line_outcome": self.outcome,
            "business_line_new_events": int(self.new_events),
            "business_line_suggestions": int(self.suggestions),
        }


# ═══════════════════════════════════════════════════════════
# 建议 ⇒ 收件箱 · Suggestions land in the review-insight inbox
# ═══════════════════════════════════════════════════════════


def suggestion_item(suggestion: analyzer.Suggestion) -> dict:
    """一条建议 ⇒ 收件箱条目（``kind=suggestion``，有界文本）。

    文本必须**自解释**（智能体读到的就是这一句）：类别 + 业务线 + 结论 + 样本 /
    反例 + 依据事件行 + **回写前提**。回写前提按类别区分 —— ``rollback`` 是人工
    动作（``apply_suggestion`` 明确拒绝），别的类别经 ``confirmed_by`` 确认后回写。
    """
    rows = list(suggestion.rows or ())
    shown = "、".join(str(r) for r in rows[:_EVIDENCE_ROWS_SHOWN])
    more = "…" if len(rows) > _EVIDENCE_ROWS_SHOWN else ""
    where = f"{suggestion.line}：" if suggestion.line else ""
    if suggestion.kind == analyzer.SUG_ROLLBACK:
        tail = "需人工回滚（`apply_suggestion` 拒绝 rollback）"
    else:
        tail = "需人工确认后由 `apply_suggestion(confirmed_by=…)` 回写"
    text = (
        f"🧭 业务线建议[{suggestion.kind}] {where}{suggestion.summary}"
        f"（样本 {suggestion.sample_count} / 反例 {suggestion.counter_count}；"
        f"依据事件行 [{shown}{more}]）—— {tail}"
    )
    return {"kind": "suggestion", "text": text[:ITEM_TEXT_LIMIT]}


def suggestion_items(report: analyzer.AnalysisReport) -> list[dict]:
    """一份分析报告 ⇒ 收件箱条目（**只放建议，不放指标**）。

    顺序即优先级：**回滚**（效果为负 ⇒ 最要紧，且它是验证层唯一的出口）＞
    补别名 / 加否定词 / 调 priority / 拆清单归属 / 置信档。
    指标（命中率 / 会话数那类数字）不进收件箱 —— 它们是数字不是结论。
    """
    ordered: list[analyzer.Suggestion] = []
    rollback = getattr(report.verification, "rollback", None)
    if rollback is not None:
        ordered.append(rollback)
    ordered.extend(report.suggestions)
    return [suggestion_item(s) for s in ordered]


def _source_stamp(report: analyzer.AnalysisReport) -> str:
    """收件箱的 ``source`` 标注：哪一轮分析、多少样本（事后能回答「这条哪来的」）。"""
    return (
        f"business-line · 样本 {int(report.analyzed)} 条 · "
        f"{time.strftime('%Y-%m-%dT%H:%M:%S')}"
    )


# ═══════════════════════════════════════════════════════════
# 留痕 · Outcome trace（可查的那半 = 分析行；可读的那半 = 一行字）
# ═══════════════════════════════════════════════════════════


def trace_analysis_outcome(
    profile_id: str, run: AnalysisRun, *, db_path: str = ""
) -> str:
    """业务线一轮的**结果留痕**：先回填那一行事件（可查），再打一行给人看（可读）。

    🔴 ``print`` 级而不是 ``logger.*``：本仓网关不调 ``logging.basicConfig``，
    只靠 logger 的痕迹在生产（journald）看不见（团队约定同 ``trace_review_outcome``）。

    Returns:
        实际打印的那一行（测试直接断言它，不必抓 stdout）。
    """
    amend_analysis_tick(run.tick_row, run.to_trace_payload(), db_path=db_path)

    # 结局不可测的**可读**那一半（设计 §6.4 / §十）：不写这句，「跑了但没出建议」
    # 会被读成「一切正常」—— 而它真实的含义可能是「纠正率压根没信号」。
    blind = (
        " · 🔴 纠正率不可测（outcome 全 unknown）⇒ 误命中无从判定、本次不出置信档建议"
        if run.correction_measurable is False
        else ""
    )

    if run.outcome == OUTCOME_SKIPPED:
        line = (
            f"⏭️ [business-line] 业务线留痕 · analysis trace — outcome=skipped "
            f"reason={run.reason} new_events={int(run.new_events)} "
            f"threshold={int(run.threshold)} profile={profile_id} "
            f"（这一轮不跑 · skipped by design）"
        )
    elif run.outcome == OUTCOME_NO_FINDING:
        line = (
            f"💤 [business-line] 业务线留痕 · analysis trace — outcome=no-finding "
            f"analyzed={int(run.analyzed)} suggestions=0 profile={profile_id} "
            f"（跑了但没出建议 ⇒ 按设计沉默 · ran, nothing to suggest）"
            f"{blind}"
        )
    elif run.outcome == OUTCOME_FAILED:
        line = (
            f"⚠️ [business-line] 业务线留痕 · analysis trace — outcome=failed "
            f"new_events={int(run.new_events)} profile={profile_id} "
            f"error={run.error or '(未知)'} "
            f"（分析失败 ⇒ 复盘主链路照常，与静默分得开 · analysis failed, "
            f"review loop unaffected）"
        )
    else:
        line = (
            f"💡 [business-line] 业务线留痕 · analysis trace — outcome=ran "
            f"analyzed={int(run.analyzed)} findings={int(run.findings)} "
            f"suggestions={int(run.suggestions)} "
            f"queued={run.queued_id if run.queued_id else '(无)'} "
            f"duplicates={int(run.duplicates)} profile={profile_id} "
            f"（建议已入复盘结论收件箱供回注；**未回写** —— 回写须人工确认）"
            f"{blind}"
        )
    print(line, flush=True)
    return line


# ═══════════════════════════════════════════════════════════
# 入口 · run（复盘 tick 的一步：门控 → 判据 → 分析 → 收件箱 → 留痕）
# ═══════════════════════════════════════════════════════════


def run_business_line_analysis(
    profile_id: str,
    *,
    events: Optional[Sequence[dict[str, Any]]] = None,
    log: Optional[BusinessLineEventLog] = None,
    dirs: Optional[Iterable[str]] = None,
    base_dir: Optional[str] = None,
    db_path: str = "",
    inbox_db_path: Optional[str] = None,
    threshold: Optional[int] = None,
) -> AnalysisRun:
    """跑一轮业务线归因分析（**只出建议，不写定义**）。

    Args:
        profile_id: 正在跑的**执行者**（= 进程 profile）。门控用它比对配置里的指定者。
        events: 事件语料（缺省按 :class:`BusinessLineEventLog` 读当前路径的全量）。
            传了就用传入的 —— 分析器是纯读的，回放/测试不需要碰落盘文件。
        log: 事件日志（缺省新建一个按**当前**路径解析的实例 —— 不用
            ``default_log()`` 单例：单例冻结首个环境，测试与多部署切换会读到错的文件）。
        dirs: 业务线定义目录覆盖（缺省走 ``load_all`` 的缺省目录）。
        base_dir: 配置根覆盖（缺省 ``SHEPHERD_HOME``）。
        db_path: 运行库覆盖（水位线所在库；缺省 ``get_runtime_db_path()``）。
        inbox_db_path: 收件箱库覆盖（缺省与入站侧同一出口）。
        threshold: 事件条数阈值（缺省 = 配置 ``business_line.analyzer.min_samples``）。

    Returns:
        :class:`AnalysisRun` —— 门控未过 ⇒ ``not-applicable``（不读语料、不留痕、
        不写收件箱）；判据不满足 ⇒ ``skipped``（带原因）；否则 ``ran`` /
        ``no-finding`` / ``failed``。**任何情况都不抛**（旁路）。
    """
    # ── 闸门：本执行者是不是指定者（默认牧羊人）────────────────────────
    # 非指定者 ⇒ 连语料都不读：Hermes 侧不接这条路径（设计 §6.8）。
    if not analyzer.analyzer_should_run(profile_id, base_dir=base_dir):
        return AnalysisRun(outcome=OUTCOME_NOT_APPLICABLE, reason=SKIP_NOT_DESIGNATED)

    effective = (
        _effective_threshold(threshold) if threshold is not None
        else analyzer.analyzer_min_samples(base_dir=base_dir)
    )

    new_events = 0
    tick_row: Optional[int] = None
    try:
        rows = (
            list(events) if events is not None
            else (log or BusinessLineEventLog()).read_all()
        )
        last_at = analysis_watermark_at(profile_id, db_path=db_path)
        new_events = count_new_events(rows, last_at)
        decision = decide_business_line_analysis(
            new_events, last_at, threshold=effective
        )
        if not decision.should_run:
            run = AnalysisRun(
                outcome=OUTCOME_SKIPPED,
                reason=decision.reason,
                new_events=decision.new_events,
                threshold=decision.threshold,
            )
            trace_analysis_outcome(profile_id, run, db_path=db_path)
            return run

        report = analyzer.analyze(
            rows, dirs=dirs, min_samples=effective, base_dir=base_dir
        )
        measurable = bool(report.metrics.correction_rate_measurable)
        # 分析跑过才推水位线（跳过 / 失败都留给后面的轮次重看这批事件）
        tick_row = record_analysis_tick(
            profile_id,
            detail={
                "analyzed": int(report.analyzed),
                "new_events": int(new_events),
                "threshold": int(decision.threshold),
                # 可测性（设计 §6.4 / §十）：结局全未知 ⇒ 纠正率与误命中不可测。
                # 落进留痕，事后能回答「那一轮为什么没有档位建议」。
                "correction_rate_measurable": measurable,
            },
            db_path=db_path,
        )

        # ── 建议落点：复盘结论收件箱（供智能体回注上下文）──────────────
        # 🔴 只入收件箱，**不调 apply_suggestion** —— 回写必须人工确认。
        items = suggestion_items(report)
        duplicates = 0
        queued_id: Optional[int] = None
        if items:
            # 入队前先按内容指纹比对（与 deliver 同一判据）：去重要留痕，
            # 否则「这一批为什么没入队」在生产里查不出来。
            duplicates = inbox.duplicate_count(
                profile_id, items, db_path=inbox_db_path
            )
            queued = inbox.deliver(
                profile_id, items,
                source=_source_stamp(report),
                db_path=inbox_db_path,
            )
            queued_id = int(queued) if queued else None

        run = AnalysisRun(
            outcome=OUTCOME_RAN if items else OUTCOME_NO_FINDING,
            reason=TRIGGER_TRIGGERED,
            new_events=new_events,
            threshold=decision.threshold,
            analyzed=int(report.analyzed),
            findings=len(report.findings),
            suggestions=len(items),
            queued_id=queued_id,
            duplicates=duplicates,
            tick_row=tick_row,
            correction_measurable=measurable,
        )
    except Exception as exc:  # noqa: BLE001 - 旁路：失败只留痕，绝不外抛
        logger.warning("Business-line analysis failed: %s", exc)
        run = AnalysisRun(
            outcome=OUTCOME_FAILED,
            reason=TRIGGER_TRIGGERED,
            new_events=new_events,
            threshold=effective,
            tick_row=tick_row,
            error=f"{type(exc).__name__}: {exc}",
        )

    trace_analysis_outcome(profile_id, run, db_path=db_path)
    return run
