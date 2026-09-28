"""Learning background task — periodic Curator + SkillAutoCreator.

Runs every LEARNING_INTERVAL_HOURS (default 6).  On each tick:
  -0. Wait until due — the clock is **persisted in the DB**, so a Gateway
      restart does NOT reset it to zero (see ``seconds_until_due``)
  0. Check sessions table for new sessions since last review
  0.5 Apply the **trigger criterion** — a review round only runs when there are
      at least ``NEW_SESSION_THRESHOLD`` (3) new sessions, and never more often
      than once per interval (6h).  Below the threshold ⇒ skip this tick without
      running anything or sending anything (see ``decide_review``)
  1. CuratorReflector.reflect() → analyze sessions + skills
  2. SkillAutoCreator.scan() → detect repeated patterns
  3. Send bilingual summary to Feishu via adapter (only if substantive)
  3.5 Queue the **conclusion items** (contradiction / stale / suggestion) into the
      review-insight inbox — the agent itself reads them back into its context
      (``gateway/review_insight_inbox.py`` ⇒ ``run_feishu`` 注入通道 ⇒ Top N)
  4. Leave an **outcome trace**: the tick row is amended with the outcome
      (``skipped`` / ``no-insight`` / ``insight`` / ``not-delivered``) and one
      human-readable line is printed — so「正常静默」与「有见解但没送出去」分得开
      (``trace_review_outcome``)

This is the "💡 学习复盘 · Learning Review" that users see.

复盘时钟与「实质内容」口径见 docs/design/learning-loop.md 6.1；
结论回注（只回注 Top N）见 docs/design/learning-loop.md 6.2。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

LEARNING_INTERVAL_HOURS = 6  # 每 6 小时复盘一次 · Review every 6 hours

# ── 复盘触发判据 · Trigger criteria ──────────────────────────────────────
# 复盘是「周期 × 阈值」共同决定的后台任务，不是「到点必跑」：
#   ① **有新会话 ≥ NEW_SESSION_THRESHOLD** ⇒ 才值得复盘。1-2 条会话撑不起一整轮
#      分析：白跑一遍模型、产出多半就是那条不变的统计行（用户眼里的定时噪音）
#   ② **两次复盘之间至少隔一个 interval**（默认 6h）⇒ 最多 6h 一次，会话密集时
#      不会过度触发
#   ③ **无新会话 ⇒ 不跑、不发**（沉默即无事，见 docs/design/learning-loop.md 6.1）
# 判定与副作用分开（``decide_review`` 是纯函数），既能单测每个分支，也能拿真实
# 数据直接跑 —— 不启动服务、不发任何消息。
NEW_SESSION_THRESHOLD = 3

# 触发判定结果里的原因值 · reason codes（日志与测试共用，避免手写字面量）
TRIGGER_TRIGGERED = "triggered"
TRIGGER_NO_SESSIONS = "no-new-sessions"
TRIGGER_BELOW_THRESHOLD = "below-threshold"
TRIGGER_THROTTLED = "throttled"
RUNTIME_DB_PATH = os.path.expanduser(
    os.environ.get("SHEPHERD_RUNTIME_DB_PATH", "~/.shepherd/data/runtime.db")
)

# 复盘时钟的记录事件名 · learning_events.event_type for the review clock.
# 复用 learning_events（migrations/012_learning_loop.sql 已建）当持久化时钟：
# 「上次复盘时间」本身就是一条事件，顺带留下可审计的复盘历史。
REVIEW_CLOCK_EVENT = "reflection_run"

# ── 一轮复盘的结果三态 · Outcome of one review tick ─────────────────────
# 判据（docs/design/scheduling.md §1.3 第 2 条）：每次执行都落一次可查的留痕
# （成功 / 失败 / 跳过 / 被取消都算），且至少有一处人类可读。
#
# 在此之前 tick 只记 ``{"interval_hours": 6}`` —— 于是「**正常静默**（没见解）」
# 与「**故障**（有见解但没送出去）」在外部完全无法区分：两者都是「什么都没发」。
OUTCOME_SKIPPED = "skipped"          # 触发判据不满足（原因见 TRIGGER_*）
OUTCOME_NO_INSIGHT = "no-insight"    # 跑了，但无实质产出 ⇒ 按设计沉默
OUTCOME_INSIGHT = "insight"          # 有见解，且已送出 / 已入收件箱供回注
OUTCOME_NOT_DELIVERED = "not-delivered"  # 🔴 有见解但**没送出去** —— 这才是故障

# 结果三态（含失败态）的取值集合 —— 供查询/测试引用，避免手写字面量
REVIEW_OUTCOMES: tuple[str, ...] = (
    OUTCOME_SKIPPED, OUTCOME_NO_INSIGHT, OUTCOME_INSIGHT, OUTCOME_NOT_DELIVERED,
)

# 进程内兜底时钟：DB 写失败时仍让时钟前进，避免 delay<=0 → 空转热循环
_LAST_TICK_IN_PROCESS: dict[str, datetime] = {}


def _runtime_connect() -> sqlite3.Connection:
    """Open runtime.db with the repo's usual write-lock tolerance."""
    conn = sqlite3.connect(RUNTIME_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_review_clock_schema(conn: sqlite3.Connection) -> None:
    """Self-heal the event table — **与 migrations/012 同构**（老库缺表时补建）。

    版本化迁移是新鲜安装的权威 schema；生产 runtime.db 由本函数自愈 —— 与
    ``cron/storage.py`` 的既有模式一致，两边 DDL 必须逐字同构。

    ⚠️ ``CREATE TABLE IF NOT EXISTS`` 对**已存在但 schema 漂移**的表是空操作：
    实测生产库里的 ``learning_events`` 是旧形态（``id INT``、``created_at TEXT``
    **无 DEFAULT**）。所以写入时间戳**不能依赖表默认值**（见 ``record_review_tick``），
    否则 created_at 落成 NULL，时钟永远读不回来。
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
    """Parse a runtime.db timestamp ('YYYY-MM-DD HH:MM:SS', local time)."""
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


def load_last_review_at(profile_id: str) -> Optional[datetime]:
    """上次复盘时间 · Last review time — 持久在 DB，**重启不重置**。

    Returns ``None`` when this profile has never been reviewed.
    """
    remembered = _LAST_TICK_IN_PROCESS.get(profile_id)
    if not os.path.isfile(RUNTIME_DB_PATH):
        return remembered
    try:
        conn = _runtime_connect()
        try:
            _ensure_review_clock_schema(conn)
            row = conn.execute(
                "SELECT MAX(created_at) AS last FROM learning_events "
                "WHERE event_type = ? AND profile_id = ?",
                (REVIEW_CLOCK_EVENT, profile_id),
            ).fetchone()
            stored = _parse_tick_ts(row["last"] if row else None)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Learning clock: load failed: %s", exc)
        stored = None
    if stored and remembered:
        return max(stored, remembered)
    return stored or remembered


def record_review_tick(profile_id: str, *, detail: Optional[dict] = None) -> Optional[int]:
    """落一次「已到点」记录 · Persist the review clock tick.

    调用时机 = 每轮真的跑过（无论发不发消息）。写入失败不致命，但**进程内兜底
    时钟仍会前进** —— 否则下一轮 delay 又算成 0，会退化成空转热循环。

    Returns:
        这一行 ``learning_events`` 的 rowid（供 :func:`amend_review_tick` 稍后把
        **结果三态**补进同一行）；库不可写时返回 ``None``。
    """
    _LAST_TICK_IN_PROCESS[profile_id] = datetime.now()
    if not os.path.isfile(RUNTIME_DB_PATH):
        return None
    try:
        conn = _runtime_connect()
        try:
            _ensure_review_clock_schema(conn)
            # 时间戳**显式写入**，不依赖列默认值：老库的表可能没有 DEFAULT
            # （实测生产库 created_at TEXT 无默认 ⇒ 不显式写就落 NULL）。
            cur = conn.execute(
                "INSERT INTO learning_events"
                "(event_type, profile_id, summary_json, created_at) "
                "VALUES (?, ?, ?, datetime('now', 'localtime'))",
                (REVIEW_CLOCK_EVENT, profile_id,
                 json.dumps(detail or {}, ensure_ascii=False)),
            )
            row_id = cur.lastrowid
            conn.commit()
            return int(row_id) if row_id is not None else None
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Learning clock: record failed: %s", exc)
        return None


def amend_review_tick(row_id: Optional[int], outcome: dict) -> bool:
    """把**结果三态**补进那一轮的事件行 · Amend the tick row with its outcome.

    tick 行在**干活之前**就落了（时钟先走，见 ``run_learning_loop`` 的 Step -0）——
    那时结果还不知道。所以结果是**回填**进同一行的 ``summary_json``：一轮复盘
    始终只有一行留痕，且这一行能回答「跑了没 / 跳过为什么 / 有见解几条」。

    返回是否写入成功；失败只记日志（留痕的可见那一半由 ``print`` 保证）。
    """
    if not row_id:
        return False
    if not os.path.isfile(RUNTIME_DB_PATH):
        return False
    try:
        conn = _runtime_connect()
        try:
            _ensure_review_clock_schema(conn)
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
    except Exception as exc:
        logger.warning("Learning clock: outcome amend failed: %s", exc)
        return False


def trace_review_outcome(
    profile_id: str,
    *,
    outcome: str,
    row_id: Optional[int] = None,
    reason: str = "",
    new_sessions: int = 0,
    insights: int = 0,
    conclusions: int = 0,
    queued_id: Optional[int] = None,
    extra: Optional[dict] = None,
) -> str:
    """复盘一轮的**结果留痕**：先回填那一行事件（可查），再打一行给人看（可读）。

    三态（+ 一个失败态）各留一行 —— 这正是本卡要区分的东西：

    - ``skipped``       —— 触发判据不满足，``reason`` 复用 ``decide_review`` 的取值
      （``no-new-sessions`` / ``below-threshold`` / ``throttled``），**不另立判据**
    - ``no-insight``    —— 跑了，但无实质产出 ⇒ 按设计沉默（不是故障）
    - ``insight``       —— 有见解 N 条，已送出、结论已入收件箱供回注
    - ``not-delivered`` —— 🔴 有见解但没送出去（**故障**，与上面那条静默完全不同）

    🔴 ``print`` 级而不是 ``logger.*``：本仓网关不调 ``logging.basicConfig``，
    只靠 logger 的痕迹在生产（journald）看不见（团队约定见
    ``shepherd/gateway/storm_fuse.py`` 的模块注释）。既有 ``logger.*`` 行逐字保留。

    Returns:
        实际打印的那一行（测试直接断言它，不必去抓 stdout）。
    """
    payload = {
        "outcome": outcome,
        "new_sessions": int(new_sessions),
        "insights": int(insights),
        "conclusions": int(conclusions),
        "queued_id": queued_id,
        "reason": reason or None,
    }
    payload.update(extra or {})
    amend_review_tick(row_id, payload)

    if outcome == OUTCOME_SKIPPED:
        line = (
            f"⏭️ [learning] 复盘留痕 · review trace — outcome=skipped reason={reason} "
            f"new_sessions={int(new_sessions)} profile={profile_id} "
            f"（这一轮不跑、不发 · skipped by design）"
        )
    elif outcome == OUTCOME_NO_INSIGHT:
        line = (
            f"💤 [learning] 复盘留痕 · review trace — outcome=no-insight "
            f"new_sessions={int(new_sessions)} insights=0 profile={profile_id} "
            f"（跑了但无实质产出 ⇒ 按设计沉默 · ran, nothing substantive ⇒ silent by design）"
        )
    elif outcome == OUTCOME_NOT_DELIVERED:
        line = (
            f"⚠️ [learning] 复盘留痕 · review trace — outcome=not-delivered "
            f"new_sessions={int(new_sessions)} insights={int(insights)} "
            f"profile={profile_id} error={reason or '(未知)'} "
            f"（有见解但**没送出去** ⇒ 这是故障，不是静默 · produced but NOT delivered）"
        )
    else:
        line = (
            f"💡 [learning] 复盘留痕 · review trace — outcome=insight "
            f"new_sessions={int(new_sessions)} insights={int(insights)} "
            f"conclusions={int(conclusions)} "
            f"queued={queued_id if queued_id else '(无)'} profile={profile_id} "
            f"（已送出，结论已入收件箱供回注 · delivered, conclusions queued for re-injection）"
        )
    print(line, flush=True)
    return line


def seconds_until_due(
    profile_id: str,
    interval_seconds: float,
    *,
    now: Optional[datetime] = None,
) -> float:
    """到点还有多少秒 · Seconds until the next review is due.

    语义 = ``interval - (now - 上次复盘时间)``，**接着算**而不是每次重启重新计时。
    没有历史记录 → 等满一个 interval（首次运行与旧行为一致，间隔不回归）。
    时钟被未来时间戳污染时上限仍是一个 interval（不会长时间卡死）。
    """
    interval_seconds = float(interval_seconds)
    last = load_last_review_at(profile_id)
    if last is None:
        return interval_seconds
    now = now or datetime.now()
    remaining = interval_seconds - (now - last).total_seconds()
    if remaining <= 0:
        return 0.0
    return min(remaining, interval_seconds)


# ═══════════════════════════════════════════════════════════
# 触发判据 · Trigger criterion（纯函数：不读库、不发消息）
# ═══════════════════════════════════════════════════════════


@dataclass(frozen=True)
class ReviewDecision:
    """一轮复盘的触发判定 · Outcome of the trigger criterion."""

    should_run: bool                            # True = 跑这一轮（发不发仍由产物门控决定）
    reason: str                                 # 命中/跳过原因，见 TRIGGER_* 常量
    new_sessions: int                           # 自上次整理以来的新会话数
    threshold: int                              # 生效阈值（0 = 阈值层被关掉，回到旧行为）
    seconds_since_last_review: Optional[float]   # 距上次复盘多少秒（None = 从未复盘过）


def _normalize_threshold(value) -> int:
    """阈值规范化：``<= 0`` / 非法值 ⇒ 0，表示**这一层被关掉**（回到旧行为）。

    这是新增层的「可摘除」开关：
    ``deployment.learning_review.new_session_threshold: 1``（或 ``0``）即可让
    判据退回「有新会话就复盘」；其余两条（时钟节流 / 无会话不跑）不受影响。
    """
    try:
        threshold = int(value)
    except (TypeError, ValueError):
        return NEW_SESSION_THRESHOLD
    return threshold if threshold > 0 else 0


def decide_review(
    new_session_count: int,
    last_review_at: Optional[datetime],
    *,
    threshold: int = NEW_SESSION_THRESHOLD,
    interval_seconds: float = LEARNING_INTERVAL_HOURS * 3600,
    now: Optional[datetime] = None,
) -> ReviewDecision:
    """触发判据 · Trigger criterion —— 复盘该不该跑。

    判据按顺序判定（顺序即优先级）：

    1. **无新会话** ⇒ 不跑（``no-new-sessions``）—— 没有素材，沉默即无事
    2. **新会话数 < 阈值**（默认 3）⇒ 不跑（``below-threshold``）—— 攒着，留给后面的轮次
    3. **距上次复盘 < 一个 interval**（默认 6h）⇒ 不跑（``throttled``）—— 最多 6h 一次
    4. 其余 ⇒ 跑（``triggered``）

    ``last_review_at`` 用**持久化的复盘时钟**（``load_last_review_at``，重启不重置）。
    ``None``（从未复盘过）不触发节流 —— 首次运行「先等满一个 interval」的节流语义
    由外层（``seconds_until_due`` 的睡眠）保证，与既有行为一致。
    """
    effective = _normalize_threshold(threshold)
    now = now or datetime.now()
    elapsed = (
        None if last_review_at is None else (now - last_review_at).total_seconds()
    )

    if new_session_count <= 0:
        return ReviewDecision(False, TRIGGER_NO_SESSIONS, 0, effective, elapsed)
    if effective > 0 and new_session_count < effective:
        return ReviewDecision(
            False, TRIGGER_BELOW_THRESHOLD, new_session_count, effective, elapsed
        )
    if elapsed is not None and elapsed < float(interval_seconds):
        return ReviewDecision(
            False, TRIGGER_THROTTLED, new_session_count, effective, elapsed
        )
    return ReviewDecision(
        True, TRIGGER_TRIGGERED, new_session_count, effective, elapsed
    )


def should_review_now(
    profile_id: str,
    new_session_count: int,
    *,
    threshold: int = NEW_SESSION_THRESHOLD,
    interval_seconds: float = LEARNING_INTERVAL_HOURS * 3600,
    now: Optional[datetime] = None,
) -> ReviewDecision:
    """把**持久化时钟**接进纯判据（外部调用方/测试的入口）。

    节流用的「上次复盘时间」来自 DB（``load_last_review_at``）而不是进程内存 ——
    所以「最多 6h 一次」在重启后仍然成立。
    """
    return decide_review(
        new_session_count,
        load_last_review_at(profile_id),
        threshold=threshold,
        interval_seconds=interval_seconds,
        now=now,
    )


async def run_learning_loop(
    adapter,
    chat_id: str,
    *,
    backend=None,
    skills_dir: str = "",
    skill_scan_dirs: "list[str] | None" = None,
    profile_id: str = "",
    interval_hours: int = LEARNING_INTERVAL_HOURS,
    new_session_threshold: int = NEW_SESSION_THRESHOLD,
    store_insights: bool = True,
) -> None:
    """Background coroutine — never returns. Runs curator + skill creator periodically.

    Args:
        adapter: PlatformAdapter for sending results to Feishu.
        chat_id: Feishu chat to send results to.
        backend: MemoryBackend instance.
        skills_dir: Path to skills directory —— **自创技能落点**（写入侧）。
        skill_scan_dirs: 技能**评估扫描**范围（读取侧），优先级顺序
            L3 → L2 → L1。缺省 ⇒ 退化为 ``[skills_dir]``（与旧行为逐字一致）。
            分开的理由：写入必须单点（L3），评估必须全层可见 —— 否则 L2/L1
            的技能永远进不了复盘视野。
        profile_id: Agent profile name.
        interval_hours: How often to run (default 6h).
        new_session_threshold: 触发阈值 —— 有新会话 ≥ 该值才复盘（默认 3；
            ``<= 0`` 表示关掉这一层、回到「有新会话就复盘」）。
        store_insights: 把**结论条目**写入复盘结论收件箱（供回注上下文）。
            缺省开；关掉 = 回到接线前（不写收件箱，模型上下文不受影响）。
    """
    # ── 职责移交自查（缺省关闭 ⇒ 既有行为逐字不变）──────────────────────
    # 复盘已改为**独立执行体**时（``deployment.execution_bodies.review.enabled``），
    # 本进程**不跑**：两处并行 = 两套排班各写一份状态；「网关里顺手做」的路径
    # 必须没有（见 docs/design/learning-loop.md 6.3）。
    # 缺省关 ⇒ 这一行不改变任何既有行为；自查本身失败也绝不影响既有路径。
    try:
        from shepherd.process.execution_body import (
            BODY_REVIEW,
            adopted_by_independent_body,
        )

        if adopted_by_independent_body(BODY_REVIEW):
            logger.info(
                "Learning loop: 复盘已移交独立执行体，本进程不跑 · "
                "review adopted by an independent execution body — not running here"
            )
            return
    except Exception as exc:  # noqa: BLE001 - 自查失败不得影响既有路径
        logger.debug("Learning loop: 执行体自查失败 · body self-check failed: %s", exc)

    if backend is None:
        logger.warning("Learning loop: no backend, skipping")
        return
    if not skills_dir:
        logger.warning("Learning loop: no skills_dir, skipping")
        return

    interval = interval_hours * 3600
    logger.info(
        "Learning loop started — interval=%dh profile=%s", interval_hours, profile_id
    )

    while True:
        try:
            # ── Step -0: 到点判断（持久化时钟 · 重启接着算）──────────
            # 旧实现是「每次进程起来都先睡满 interval」⇒ Gateway 频繁重启时
            # 计时反复归零，6h 永远攒不满，复盘几乎从不真正执行（实测：启动
            # 记录 09-19 18:41 / 09-20 00:57 / 01:01 / 06:45 / 08:19 / 16:47 …）。
            delay = seconds_until_due(profile_id, interval)
            if delay < interval:
                logger.info(
                    "Learning loop: resuming persisted clock — due in %.0fs "
                    "(interval=%dh profile=%s)",
                    delay, interval_hours, profile_id,
                )
            await asyncio.sleep(delay)

            # 已到点 —— 先落库再干活：随后任何分支（含 continue/异常/进程退出）
            # 都让时钟从这里接着算，且下一步 delay 不会再算成 0（防空转）。
            # ⚠️ 触发判定要用的「上次复盘时间」必须是**落库之前**的值：落库之后
            # 距离变成 0，判定会永远命中节流（throttled）。
            last_review_at = load_last_review_at(profile_id)
            tick_row = record_review_tick(
                profile_id, detail={"interval_hours": interval_hours}
            )

            # ── Step 0: New session detection ─────────
            new_session_count = _count_new_sessions()
            if new_session_count == 0:
                logger.info("Learning loop: no new sessions, skipping")
                # 留痕（跳过态）—— reason 复用判据的取值集合，不另立一套判据
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_SKIPPED, row_id=tick_row,
                    reason=TRIGGER_NO_SESSIONS, new_sessions=0,
                    extra={"interval_hours": interval_hours},
                )
                continue  # skip this cycle entirely

            # ── Step 0.5: 触发判据（有新会话 ≥ 阈值 且 距上次复盘 ≥ 一个 interval）
            # 不满足 ⇒ 本轮**不跑、不发**：白跑一遍模型只在产出那条不变的统计行
            # 时才被发现（那是用户眼里的定时噪音），宁可不跑。
            # 时钟已在上面落库 ⇒ 跳过不会造成 delay=0 的空转热循环。
            decision = decide_review(
                new_session_count,
                last_review_at,
                threshold=new_session_threshold,
                interval_seconds=interval,
            )
            if not decision.should_run:
                elapsed_text = (
                    "never"
                    if decision.seconds_since_last_review is None
                    else f"{decision.seconds_since_last_review:.0f}s"
                )
                logger.info(
                    "Learning loop: review skipped (%s) — new_sessions=%d "
                    "threshold=%d since_last_review=%s profile=%s",
                    decision.reason,
                    decision.new_sessions,
                    decision.threshold,
                    elapsed_text,
                    profile_id,
                )
                # 留痕（跳过态）：带原因 —— 「没跑」也要能回答「为什么没跑」
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_SKIPPED, row_id=tick_row,
                    reason=decision.reason, new_sessions=decision.new_sessions,
                    extra={
                        "interval_hours": interval_hours,
                        "threshold": decision.threshold,
                        "since_last_review": (
                            None if decision.seconds_since_last_review is None
                            else round(float(decision.seconds_since_last_review))
                        ),
                    },
                )
                continue  # 触发判据不满足：不跑、不发

            # ── Step 1: Curator Reflection ────────────
            curator_report = None
            try:
                from shepherd.learning.curator_reflector import CuratorReflector
                curator = CuratorReflector(
                    backend=backend,
                    # 评估扫描全层（L3+L2+L1）；写入落点仍是 skills_dir（L3）。
                    skills_dir=skill_scan_dirs or skills_dir,
                    profile_id=profile_id,
                    runtime_db_path=RUNTIME_DB_PATH,
                )
                curator_report = await curator.reflect()
            except Exception as exc:
                logger.warning("CuratorReflector failed: %s", exc)

            # ── Step 2: Skill Auto-Creator ─────────────
            skill_candidates = []
            try:
                # SkillAutoCreator requires a TrajectoryStore (get_recent interface).
                # If backend supports it, scan for patterns. Otherwise skip silently.
                if hasattr(backend, 'get_recent') and callable(getattr(backend, 'get_recent')):
                    from shepherd.learning.skill_autocreator import SkillAutoCreator
                    creator = SkillAutoCreator(
                        trajectory_db=backend,
                        output_dir=skills_dir,
                    )
                    skill_candidates = await creator.scan()
            except Exception as exc:
                logger.debug("SkillAutoCreator not available (backend lacks get_recent): %s", exc)

            # ── Step 3: Build bilingual summary (guard: only if substantive) ────────
            # 内容分两类收集，理由见 docs/design/learning-loop.md 6.1：
            #   stat_parts    = 指标（会话数 / 平均轮次）—— 只是数字
            #   insight_parts = 见解（技能 / 矛盾 / 过时 / 建议 / 候选技能）
            #
            # 判据：**只有 stat 不算「有实质内容」**。旧实现把 `if parts:` 当门控，
            # 而会话统计行几乎永远非空 ⇒ 每轮都发一条「会话 N 次, 平均 X 轮/次」，
            # 内容不变、无话可说，用户只会把它当定时噪音（卡片用户质疑）。
            # 现在：有 insight 才发，且 stat 行作为上下文一并展示；没有 insight 就
            # 静默跳过（对齐文档里「沉默即无事」的设计）。
            stat_parts: list[str] = []
            insight_parts: list[str] = []

            if curator_report:
                sp = curator_report.session_patterns
                if sp and sp.total_sessions > 0:
                    stat_parts.append(
                        f"📊 会话 {sp.total_sessions} 次, "
                        f"平均 {sp.avg_turns:.1f} 轮/次 · "
                        f"Sessions {sp.total_sessions}, "
                        f"avg {sp.avg_turns:.1f} turns"
                    )
                if curator_report.skill_evaluations:
                    skills_ok = sum(
                        1 for s in curator_report.skill_evaluations
                        if s.recommendation == "keep"
                    )
                    skills_warn = sum(
                        1 for s in curator_report.skill_evaluations
                        if s.recommendation != "keep"
                    )
                    insight_parts.append(
                        f"🛠️ 技能 {skills_ok} 正常, "
                        f"{skills_warn} 需关注 · "
                        f"Skills {skills_ok} OK, {skills_warn} need attention"
                    )
                if curator_report.contradictions_detected > 0:
                    insight_parts.append(
                        f"🔄 记忆矛盾 {curator_report.contradictions_detected} 处 · "
                        f"Contradictions {curator_report.contradictions_detected}"
                    )
                if curator_report.stale_items > 0:
                    insight_parts.append(
                        f"📦 标记过时 {curator_report.stale_items} 条 · "
                        f"Stale {curator_report.stale_items} items"
                    )
                for suggestion in curator_report.suggestions[:3]:
                    insight_parts.append(f"💡 {suggestion}")

            if skill_candidates:
                insight_parts.append(
                    f"🔧 发现 {len(skill_candidates)} 个可创建技能 · "
                    f"Found {len(skill_candidates)} skill candidates"
                )
                for c in skill_candidates[:3]:  # show top 3
                    insight_parts.append(
                        f"  • {c.name} (出现 {c.session_count} 次 · {c.session_count} uses)"
                    )

            parts: list[str] = stat_parts + insight_parts if insight_parts else []

            # ── Step 3.5: 结论条目 ⇒ 复盘结论收件箱（供**回注上下文**）──────
            # 复盘产物此前**只发飞书给人看** ⇒ 智能体自己拿不到任何一条结论
            # （「复盘修好了也不会变聪明」）。这里把**结论性条目**（矛盾 / 过时 /
            # 建议）落进收件箱，由入站侧取走 **Top N** 并回注进模型上下文
            # （``gateway/review_insight_inbox.py`` ⇒ ``run_feishu`` 既有注入通道）。
            # 🔴 只放结论，不放指标（会话数 / 平均轮次是数字，不是结论）；一批条数
            #    有界，回注上限由入站侧决定 —— **超出部分不进上下文**。
            # 旁路：写失败只记日志，绝不影响复盘与消息主链路。
            queued_id: Optional[int] = None
            conclusion_count = 0
            if store_insights:
                _conclusions = review_conclusion_items(curator_report)
                if _conclusions:
                    conclusion_count = len(_conclusions)
                    try:
                        from shepherd.gateway.review_insight_inbox import deliver

                        _queued = deliver(
                            profile_id,
                            _conclusions,
                            source=_insight_source(curator_report),
                        )
                        if _queued:
                            queued_id = int(_queued)
                            logger.info(
                                "Review conclusions queued: %d items (row=%s) profile=%s",
                                len(_conclusions), _queued, profile_id,
                            )
                    except Exception as exc:
                        logger.warning("Review conclusion queue failed: %s", exc)

            # Only send if there's substantive output
            delivered = False
            send_error = ""
            if parts:
                title = "💡 学习复盘 · Learning Review\n"
                summary = title + "\n".join(parts)

                # ── Step 4: Send to Feishu ─────────────────
                try:
                    await adapter.send_message(chat_id, summary)
                    logger.info("Learning summary sent to %s", chat_id[:16])
                    delivered = True
                except Exception as exc:
                    logger.warning("Learning summary send failed: %s", exc)
                    send_error = f"{type(exc).__name__}: {exc}"
            else:
                logger.info(
                    "Learning loop: no substantive output (stats only=%d, insights=%d), "
                    "skipping message",
                    len(stat_parts), len(insight_parts),
                )

            # ── Step 5: 结果留痕 · Outcome trace ────────────────────────
            # 三态 + 一个失败态，各一行人类可读留痕（判据见模块顶部注释）：
            #   skipped（判据不满足）/ no-insight（跑了但没料）/ insight（有料且已送）/
            #   not-delivered（有料但没送出去 —— 这才是故障，与静默必须分得开）
            if not parts:
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_NO_INSIGHT, row_id=tick_row,
                    new_sessions=new_session_count, insights=0,
                    extra={"interval_hours": interval_hours,
                           "stats": len(stat_parts)},
                )
            elif delivered:
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_INSIGHT, row_id=tick_row,
                    new_sessions=new_session_count,
                    insights=len(insight_parts),
                    conclusions=conclusion_count, queued_id=queued_id,
                    extra={"interval_hours": interval_hours,
                           "stats": len(stat_parts)},
                )
            else:
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_NOT_DELIVERED, row_id=tick_row,
                    reason=send_error or "(未知)",
                    new_sessions=new_session_count,
                    insights=len(insight_parts),
                    conclusions=conclusion_count, queued_id=queued_id,
                    extra={"interval_hours": interval_hours,
                           "stats": len(stat_parts)},
                )

        except asyncio.CancelledError:
            logger.info("Learning loop cancelled")
            break
        except Exception as exc:
            logger.error("Learning loop error: %s", exc)
            # Wait a bit before retrying on unexpected errors
            await asyncio.sleep(60)


def _count_new_sessions() -> int:
    """Count sessions created since the last curator review completed.

    Queries runtime.db sessions table and cron_run_log for the last
    'sys-curator' job completion time. Falls back to last 6 hours
    on first run when no cron_run_log record exists.

    Returns:
        Number of new sessions (0 means no new sessions to review).
    """
    if not os.path.isfile(RUNTIME_DB_PATH):
        logger.debug("runtime.db not found, assuming no new sessions")
        return 0

    conn = sqlite3.connect(RUNTIME_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        # Find the last completed sys-curator review
        last = conn.execute(
            "SELECT completed_at FROM cron_run_log "
            "WHERE job_id='sys-curator' AND status='ok' "
            "ORDER BY completed_at DESC LIMIT 1"
        ).fetchone()
        since = last["completed_at"] if last else None

        if since:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM sessions WHERE created_at > ?",
                (since,)
            ).fetchone()
        else:
            # First run — no cron_run_log record yet, fallback to last 6 hours
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM sessions "
                "WHERE created_at > datetime('now', '-6 hours', 'localtime')"
            ).fetchone()

        return row["cnt"] if row else 0
    except Exception as exc:
        logger.warning("_count_new_sessions: query failed: %s", exc)
        return 0
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════
# 复盘结论抽取 · Conclusion items（供回注上下文）
# ═══════════════════════════════════════════════════════════
# 回注到模型上下文的只有**结论性条目**：矛盾 / 过时 / 建议。
# 指标（会话数 / 平均轮次 / 技能正常数）**不**回注 —— 它们是数字不是结论，
# 塞进上下文只会污染并稀释注意力（卡片约束：不得把整份报告塞进上下文）。
# 落库条数由收件箱统一有界（``review_insight_inbox.MAX_ITEMS``），
# **回注条数**另由入站侧的 Top N 决定 —— 两者是两件事，超出回注上限的部分
# 留在收件箱里（留痕可查），不进上下文。


def review_conclusion_items(report, *, limit: int = 0) -> list[dict]:
    """抽取**结论性条目**（矛盾 / 过时 / 建议）· Conclusion items to re-inject.

    Args:
        report: ``ReflectionReport``（``None`` ⇒ 空列表）。
        limit: 本地条数上限（``0`` = 不在此处截断，由收件箱统一有界）。

    Returns:
        ``[{"kind": "contradiction", "count": n}, {"kind": "stale", "count": n},
        {"kind": "suggestion", "text": s}, …]``。
        顺序即优先级：**矛盾**（记忆正确性）> **过时**（内容时效）> **建议**（改进动作）。
    """
    if report is None:
        return []
    items: list[dict] = []

    try:
        contradictions = int(getattr(report, "contradictions_detected", 0) or 0)
    except (TypeError, ValueError):
        contradictions = 0
    if contradictions > 0:
        items.append({"kind": "contradiction", "count": contradictions})

    try:
        stale = int(getattr(report, "stale_items", 0) or 0)
    except (TypeError, ValueError):
        stale = 0
    if stale > 0:
        items.append({"kind": "stale", "count": stale})

    for suggestion in list(getattr(report, "suggestions", None) or []):
        text = str(suggestion or "").strip()
        if text:
            items.append({"kind": "suggestion", "text": text})

    if limit and int(limit) > 0:
        items = items[: int(limit)]
    return items


def _insight_source(report) -> str:
    """结论来源标注（复盘周期 + 生成时刻）· Source stamp for the audit trail.

    留痕要求「来源必须可查」：它既写进收件箱行（``source`` 列），也随注入块
    一起回显给模型（脚注），事后能回答「这条结论是哪一轮复盘的产物」。
    """
    if report is None:
        return ""
    parts: list[str] = []
    for attr in ("period", "generated_at"):
        value = str(getattr(report, attr, "") or "").strip()
        if attr == "generated_at":
            value = value[:19]
        if value:
            parts.append(value)
    return " · ".join(parts)[:120]
