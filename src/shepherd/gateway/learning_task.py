"""Learning background task — periodic Curator + SkillAutoCreator.

Runs every LEARNING_INTERVAL_HOURS (default 6).  On each tick:
  -0. Wait until due — the clock is **persisted in the DB**, so a Gateway
      restart does NOT reset it to zero (see ``seconds_until_due``)
  0. Count **root** sessions created since the last review — the watermark is the
      **same persisted review clock** the throttle uses (``review_watermark_at``);
      no watermark yet ⇒ 0 (never a sliding "last 6 hours" window)
  0.5 Apply the **trigger criterion** — a review round only runs when there are
      at least ``NEW_SESSION_THRESHOLD`` (3) new sessions, and never more often
      than once per interval (6h).  Below the threshold ⇒ skip this tick without
      running anything or sending anything (see ``decide_review``)
  1. CuratorReflector.reflect() → analyze sessions + skills
  2. SkillAutoCreator.scan() → detect repeated patterns
  2.5 业务线归因分析（成长闭环的执行者接线）—— **门控 + 旁路**的一步：
      仅当 `business_line_analyzer.analyzer_should_run(profile)` 为真才跑（默认牧羊人），
      判据是**自上次分析以来的事件条数**（不是会话数），水位线是它**自己**的
      （`gateway/business_line_task.py`）。建议入复盘结论收件箱供回注，**绝不自动回写**；
      失败只留痕，不影响本回路（见 docs/design/business-line.md §6.7 / §6.8）。
  3. Send bilingual summary to Feishu via adapter (only if substantive)
  3.5 Queue the **conclusion items** (contradiction / stale / suggestion) into the
      review-insight inbox — the agent itself reads them back into its context
      (``gateway/review_insight_inbox.py`` ⇒ ``run_feishu`` 注入通道 ⇒ Top N).
      **内容指纹去重**：同一结论（含已回注过的）不重复入队，日志记 ``duplicate``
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


def _runtime_connect(db_path: str = "") -> sqlite3.Connection:
    """Open runtime.db with the repo's usual write-lock tolerance.

    ``db_path`` 缺省 = 本模块的 ``RUNTIME_DB_PATH``；复盘器自带 ``runtime_db_path``，
    由它显式传入 —— 水位线只有一处实现，库路径不在这里各读各的。
    """
    path = os.path.expanduser(db_path) if db_path else RUNTIME_DB_PATH
    conn = sqlite3.connect(path, timeout=30)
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


def review_watermark_at(profile_id: str, *, db_path: str = "") -> Optional[datetime]:
    """复盘水位线 · Review watermark — 「自上次复盘以来」的**唯一真源**。

    🔴 与节流时钟**同源**：同一条持久化复盘时钟（``learning_events`` 的
    ``reflection_run`` / ``MAX(created_at)``）。旧实现把「上次复盘时间」读自
    ``cron_run_log`` 里 ``sys-curator`` 的最后一次成功 —— 那是**旧 cron 回路的
    遗迹**：新回路（进程内 6h 协程）从不写它，于是水位线冻在 2026-09-27 之后再
    也不动 ⇒「新会话数」恒为同一个数、复盘与有没有新素材彻底脱钩（每 6h 必跑）。
    **同一个事实只能有一个来源** —— 两套时钟漂移正是这次事故的成因。

    纯 DB 读（不含进程内兜底），复盘器等「只信持久层」的调用方用这个；
    循环内的到点/节流判定用 :func:`load_last_review_at`（含兜底）。

    ``db_path`` 缺省 = 本模块的 ``RUNTIME_DB_PATH``。
    """
    profile = (profile_id or "").strip()
    if not profile:
        logger.warning(
            "Learning clock: empty profile_id — refusing to read a watermark "
            "(never match unattributed rows)"
        )
        return None
    path = os.path.expanduser(db_path) if db_path else RUNTIME_DB_PATH
    if not os.path.isfile(path):
        return None
    try:
        conn = _runtime_connect(path)
        try:
            _ensure_review_clock_schema(conn)
            row = conn.execute(
                "SELECT MAX(created_at) AS last FROM learning_events "
                "WHERE event_type = ? AND profile_id = ?",
                (REVIEW_CLOCK_EVENT, profile),
            ).fetchone()
            return _parse_tick_ts(row["last"] if row else None)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Learning clock: watermark load failed: %s", exc)
        return None


def load_last_review_at(profile_id: str) -> Optional[datetime]:
    """上次复盘时间 · Last review time — 持久在 DB，**重启不重置**。

    Returns ``None`` when this profile has never been reviewed.
    """
    profile = (profile_id or "").strip()
    if not profile:
        return None
    remembered = _LAST_TICK_IN_PROCESS.get(profile)
    stored = review_watermark_at(profile)
    if stored and remembered:
        return max(stored, remembered)
    return stored or remembered


def record_review_tick(profile_id: str, *, detail: Optional[dict] = None) -> Optional[int]:
    """落一次「已到点」记录 · Persist the review clock tick.

    调用时机 = 每轮真的跑过（无论发不发消息）。写入失败不致命，但**进程内兜底
    时钟仍会前进** —— 否则下一轮 delay 又算成 0，会退化成空转热循环。

    ``profile_id`` 为空 ⇒ 拒绝落库（返回 ``None``）：缺失归属的时钟行不归任何
    个人复盘，也不该让 unattributed 行「冒充本 profile 的水位线」。

    Returns:
        这一行 ``learning_events`` 的 rowid（供 :func:`amend_review_tick` 稍后把
        **结果三态**补进同一行）；库不可写时返回 ``None``。
    """
    profile = (profile_id or "").strip()
    if not profile:
        logger.warning("Learning clock: empty profile_id — refusing to record a tick")
        return None
    _LAST_TICK_IN_PROCESS[profile] = datetime.now()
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
                (REVIEW_CLOCK_EVENT, profile,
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
            # ⚠️ 触发判定 + 会话计数要用的水位线必须是**落库之前**的值：落库之后
            # 距离变成 0（判定会永远命中节流）、窗口变成空（新会话数永远 0）。
            last_review_at = load_last_review_at(profile_id)
            tick_row = record_review_tick(
                profile_id, detail={"interval_hours": interval_hours}
            )

            # ── Step 0: New session detection ─────────
            # 水位线与节流时钟**同源**（`last_review_at` 就是那条持久化复盘时钟）：
            # 旧实现读 cron_run_log.sys-curator —— 旧回路的遗迹，停摆后计数恒为同一个
            # 数 ⇒「无新会话照跑」。口径见 `_count_new_sessions` 的文档。
            new_session_count = _count_new_sessions(
                profile_id, since=last_review_at
            )

            # ── Step 0.5: 触发判据（有新会话 ≥ 阈值 且 距上次复盘 ≥ 一个 interval）
            # 四条按序判定全部走**同一条**路径（含「无新会话」）—— 一个判据一处实现，
            # 日志只有一种形态：`review skipped (<reason>)`。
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
                # 同一 review 执行体内的 team 步骤（独立每日闸门；旁路：失败不影响个人复盘）。
                await _maybe_run_team_review(profile_id)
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
                    # 🔴 会话窗口与触发判据**同一水位线**（落库之前的那一个）：
                    # 复盘器若自己去读时钟，读到的会是本轮刚落的那条 tick ⇒ 窗口
                    # 变成空、报告恒 0 会话。一个事实一个来源，值由调用方传进来。
                    window_since=last_review_at,
                    # 🔴 个人复盘（per-profile）：读/写严格限本 profile；技能评估只看
                    # 本 profile 私有 L3 目录，实例级使用量指标不作个人判断依据。
                    review_scope="personal",
                    profile_skills_dir=skills_dir,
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

            # ── Step 2.5: 业务线归因分析（成长闭环的执行者接线 · 批次 4）────────
            # 「已建好但没通电」的分析器在这里被**周期性**调用：复用本 tick，
            # 不起第二个定时器 / 协程（多一套排班 = 多一套漂移源）。
            # 🔴 判据**与复盘判据分开**：复盘的到点看「新会话数」，分析的到点看
            #    「自上次分析以来的**事件条数**」—— 各数各的事实，合成一个判据会
            #    互相绑架（复盘攒够 3 条会话时业务线语料可能一条都没有）。
            #    ⇒ 不共用 decide_review，判据在 business_line_task 里各有一处。
            # 🔴 旁路：分析整段失败只记日志（可查的 failed 痕由分析侧自己留），
            #    绝不影响复盘主链路（对齐 Step 3.5「结论入收件箱」的既有旁路纪律）。
            # 🔴 门控在函数内部（`analyzer_should_run`：默认只对牧羊人生效）；本执行者
            #    不接这条路径 ⇒ 返回 not-applicable，连语料都不读、不打留痕。
            business_line_run = None
            try:
                from shepherd.gateway.business_line_task import (
                    run_business_line_analysis,
                )

                business_line_run = run_business_line_analysis(profile_id)
            except Exception as exc:
                logger.warning("Business-line analysis step failed: %s", exc)

            # ── Step 2.6: 技能候选沉淀（候选 → 个人 L3 技能 + 版本记录 · L1 / #105）──
            # 消费本 profile 达标的 ``skill_candidates``：生成 ``SKILL.md`` 落**本
            # profile 私有 L3**（与 L0 的 profile 作用域一致），成功后候选置
            # ``promoted`` 并追加版本记录。不做 L2 晋升、不做团队复盘。
            # 旁路纪律（同 Step 2.5）：整段失败只记日志，绝不影响复盘主链路；
            # 失败计数写进报告/trace 供排查。
            promotion_report = None
            promotion_error = ""
            try:
                from shepherd.learning.skill_promoter import SkillPromoter
                from shepherd.paths import get_memory_db_path

                promoter = SkillPromoter(
                    profile_id=profile_id,
                    db_path=get_memory_db_path(),
                    profile_skills_dir=skills_dir,
                )
                promotion_report = await promoter.promote_pending(
                    review_run=(f"review:{tick_row}" if tick_row else ""),
                )
            except Exception as exc:
                promotion_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Skill candidate promotion step failed (review main path unaffected): %s",
                    exc,
                )

            # ── Step 2.7: 证据化学习决策（#134 · M5 · opt-in 旁路）──────────────
            # 证据化决策（提案，不是写入）：读本轮信号 → 落 learning_proposals →
            # Top N 进复盘结论收件箱（kind='suggestion'，≤300 字）。缺省关 ⇒ 一步不跑、
            # 不读额外数据（evidence_run = {"enabled": False}，trace 不加任何键）。
            # 旁路纪律（同 Step 2.5 / 2.6）：整段失败只记日志（evidence_decisions_error
            # 进 trace），绝不影响复盘主链路。
            evidence_run: Optional[dict] = None
            evidence_error = ""
            try:
                from shepherd.learning.evidence_wiring import run_evidence_step
                from shepherd.paths import get_memory_db_path

                evidence_run = run_evidence_step(
                    profile_id,
                    since=last_review_at,
                    memory_db_path=get_memory_db_path(),
                    runtime_db_path=RUNTIME_DB_PATH,
                )
            except Exception as exc:
                evidence_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Evidence decisions step failed (review main path unaffected): %s",
                    exc,
                )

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

            # ── 技能沉淀（候选消费）结果写进报告：只在有实质内容时出现 ──────────
            if promotion_report is not None and promotion_report.has_substantive:
                _pc = promotion_report.counts
                _pnames = promotion_report.generated_names
                _pline = (
                    f"🧠 技能沉淀: 生成 {_pc['generated']} 个"
                    + (f"（{', '.join(_pnames)}）" if _pnames else "")
                    + f", 跳过 {_pc['skipped']} 个, 失败 {_pc['failed']} 个 · "
                    f"Skills promoted: {_pc['generated']} new"
                    + (f" ({', '.join(_pnames)})" if _pnames else "")
                    + f", {_pc['skipped']} skipped, {_pc['failed']} failed"
                )
                insight_parts.append(_pline)
                for _o in promotion_report.failed[:3]:
                    insight_parts.append(f"  ⚠️ {_o.skill_name}: {_o.reason}")
                for _o in promotion_report.skipped[:3]:
                    insight_parts.append(f"  ⏭️ {_o.skill_name}: {_o.reason}")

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
            duplicate_items = 0     # 与既有结论内容相同 ⇒ 本轮**不重复入队**的条数
            if store_insights:
                _conclusions = review_conclusion_items(curator_report)
                # 技能沉淀结论（生成/跳过/失败）也进收件箱 —— 只在有实质内容时。
                _promo_text = promotion_conclusion_text(promotion_report)
                if _promo_text:
                    _conclusions.append({"kind": "suggestion", "text": _promo_text})
                if _conclusions:
                    conclusion_count = len(_conclusions)
                    try:
                        from shepherd.gateway.review_insight_inbox import (
                            deliver,
                            duplicate_count,
                        )

                        # 入队前先按内容指纹比对（与 deliver 同一判据）：去重要留痕，
                        # 否则「这一批为什么没入队」在生产里查不出来。
                        duplicate_items = duplicate_count(profile_id, _conclusions)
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
                        elif duplicate_items:
                            # print 级：本仓网关不调 logging.basicConfig，logger.* 在
                            # 生产（journald）看不见；留痕靠这一行（同 trace_review_outcome）。
                            print(
                                f"🔁 [learning] 复盘结论去重 · duplicate — "
                                f"{duplicate_items}/{len(_conclusions)} 条与既有结论"
                                f"内容相同，不重复入队 profile={profile_id}",
                                flush=True,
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
            # 🔴 业务线分析那一轮的结果**捎带**进这一行（``business_line_*`` 字段）：
            #    分析侧「跳过态」没有自己的行（水位线不前进），它的可查留痕就落在
            #    这里；分析跑过的那一轮另有自己的行（见 gateway/business_line_task.py）。
            bl_extra: dict = (
                business_line_run.to_trace_extra() if business_line_run else {}
            )
            promo_extra: dict = {}
            if promotion_report is not None:
                promo_extra["skill_promotion"] = promotion_report.counts
            if promotion_error:
                promo_extra["skill_promotion_error"] = promotion_error
            ev_extra: dict = {}
            if evidence_run is not None and evidence_run.get("enabled"):
                ev_extra["evidence_decisions"] = {
                    key: evidence_run.get(key)
                    for key in (
                        "signals", "eligible", "observations_new",
                        "proposals_created", "proposals_suppressed",
                        "inbox_items", "rechecks", "expired", "superseded",
                    )
                }
            if evidence_error:
                ev_extra["evidence_decisions_error"] = evidence_error
            if not parts:
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_NO_INSIGHT, row_id=tick_row,
                    new_sessions=new_session_count, insights=0,
                    extra={"interval_hours": interval_hours,
                           "stats": len(stat_parts),
                           "duplicates": duplicate_items,
                           **bl_extra, **promo_extra, **ev_extra},
                )
            elif delivered:
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_INSIGHT, row_id=tick_row,
                    new_sessions=new_session_count,
                    insights=len(insight_parts),
                    conclusions=conclusion_count, queued_id=queued_id,
                    extra={"interval_hours": interval_hours,
                           "stats": len(stat_parts),
                           "duplicates": duplicate_items,
                           **bl_extra, **promo_extra, **ev_extra},
                )
            else:
                trace_review_outcome(
                    profile_id, outcome=OUTCOME_NOT_DELIVERED, row_id=tick_row,
                    reason=send_error or "(未知)",
                    new_sessions=new_session_count,
                    insights=len(insight_parts),
                    conclusions=conclusion_count, queued_id=queued_id,
                    extra={"interval_hours": interval_hours,
                           "stats": len(stat_parts),
                           "duplicates": duplicate_items,
                           **bl_extra, **promo_extra, **ev_extra},
                )

            # 同一 review 执行体内的 team 步骤（personal 之后执行；独立每日闸门；
            # 旁路纪律：整段失败只记录，绝不影响个人复盘主链路）。
            await _maybe_run_team_review(profile_id)

        except asyncio.CancelledError:
            logger.info("Learning loop cancelled")
            break
        except Exception as exc:
            logger.error("Learning loop error: %s", exc)
            # Wait a bit before retrying on unexpected errors
            await asyncio.sleep(60)


# ═══════════════════════════════════════════════════════════════
# review scope（同一执行体 · personal / team）· Review scope dispatch
# ═══════════════════════════════════════════════════════════════


def review_scopes_for(profile_id: str) -> list[str]:
    """本 profile 本轮 review 作用域 · Review scopes for this profile.

    缺省 ``["personal"]``（既有 personal-only 路径逐字不变）；只有显式配置的
    controller profile 且 ``deployment.learning_review.team.enabled`` 为真时
    才追加 ``"team"``。配置读不到 ⇒ 只跑 personal（fail closed）。
    """
    try:
        from shepherd.learning.team_review import available_review_scopes

        return available_review_scopes(profile_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("review scopes: fallback to personal only: %s", exc)
        return ["personal"]


async def _maybe_run_team_review(profile_id: str) -> Optional[dict]:
    """同执行体内的 team 步骤（旁路）：非 controller / 关闭 / 同日已跑 ⇒ 不动作."""
    if "team" not in review_scopes_for(profile_id):
        return None
    try:
        from shepherd.learning.team_review import run_team_review

        outcome = await run_team_review(profile_id)
        if outcome.get("status") == "ok":
            print(
                f"📋 [team-review] 团队复盘完成 · scope=team profile={profile_id} "
                f"substantive={outcome.get('substantive')} "
                f"delivered={outcome.get('delivered')} "
                f"findings={outcome.get('findings_summary')}",
                flush=True,
            )
        return outcome
    except Exception as exc:  # noqa: BLE001 — team 步骤独立失败不影响个人复盘
        logger.warning("Team review step failed (personal review unaffected): %s", exc)
        return None


async def run_review_scope(
    scope: str,
    profile_id: str,
    *,
    now: Optional[datetime] = None,
) -> dict:
    """统一 review scope 入口（同一执行体）.

    - ``scope=personal`` ⇒ 个人复盘由既有 tick 主链路承担（本入口不另造第二条
      路径，返回 ``status=personal-path`` 说明交由既有循环）；
    - ``scope=team`` ⇒ 团队复盘（仅 controller / 按天 / 只读团队共享资产）。
    """
    from shepherd.learning.team_review import normalize_review_scope, run_team_review

    normalized = normalize_review_scope(scope)
    if normalized == "personal":
        return {
            "scope": "personal",
            "status": "personal-path",
            "ran": False,
            "reason": "personal review runs via the existing review tick (unchanged)",
        }
    return await run_team_review(profile_id, now=now)


# ── 会话计数口径 · Session counting rule ────────────────────────────────
# 「新会话」= 自**上次复盘以来**（水位线见 :func:`review_watermark_at`）新开的
# **根会话**。两条排除项（口径写进 docs/design/learning-loop.md 6.1）：
#   ① ``parent_session_id IS NULL`` —— 只数根会话：派生 / 续写会话是已有素材的
#      分支，不是新素材；
#   ② ``id NOT LIKE 'body:%'`` —— 执行体（刻印者 / 复盘者）自己的会话标识前缀
#      （``process/execution_body.py::session_id_for``）。不排掉就会**自证循环**：
#      复盘造会话 ⇒ 下一轮把自己算成新素材、越跑越勤。
# 老库可能还没有血缘分栏（migrations/016 之前）⇒ 按该库实际有的列取舍，
# **不炸、不编数**（见 :func:`session_count_clause`）。
SESSION_WINDOW_EXCLUDES: tuple[str, ...] = (
    "parent_session_id IS NULL",
    "(root_session_id IS NULL OR root_session_id = id)",
    "id NOT LIKE 'body:%'",
)

#: 排除项依赖的列（缺哪一列就跳过哪一条）
_SESSION_EXCLUDE_COLUMNS: dict[str, tuple[str, ...]] = {
    "parent_session_id IS NULL": ("parent_session_id",),
    "(root_session_id IS NULL OR root_session_id = id)": ("root_session_id",),
    "id NOT LIKE 'body:%'": (),
}


def session_count_clause(conn: sqlite3.Connection) -> str:
    """把计数口径编译成 SQL 片段 · Compile the counting rule for this DB.

    只保留该库**真有的列**支持的排除项：老 runtime.db（migrations/016 之前）
    没有 ``root_session_id`` / ``parent_session_id`` ⇒ 少一条排除也不报错，
    仍然排除执行体会话。复盘器（``learning_task`` 的会话窗口）与本函数同源，
    两个「新会话数」不会各说各话。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    return " AND ".join(
        clause
        for clause, needed in _SESSION_EXCLUDE_COLUMNS.items()
        if all(col in cols for col in needed)
    )


def _count_new_sessions(
    profile_id: str = "",
    *,
    since: Optional[datetime] = None,
    db_path: str = "",
) -> int:
    """Count **root** sessions created since the persisted review watermark.

    🔴 水位线 = :func:`review_watermark_at`（与节流时钟同源）。旧实现读
    ``cron_run_log`` 里 ``sys-curator`` 的最后一次成功 —— 那是**旧 cron 回路的
    遗迹**，旧回路停摆后水位线冻死 ⇒ 计数恒为同一个数（实测生产：恒 9），
    于是「无新会话照跑」：判定 ① 永远通过，只剩 6h 节流生效。

    计数口径见 :data:`SESSION_WINDOW_EXCLUDES`（只数根会话、排除执行体会话）——
    否则复盘自己造出来的会话会把下一轮的计数撑大（自证循环）。

    ``since=None``（首次运行 / 没有任何历史水位线）⇒ **静默返回 0**：
    宁可这一轮不跑，也不用「最近 6 小时」这种**滑动窗口** —— 滑动窗口每轮都会
    看见同一批会话 ⇒ 立刻复活同一个 bug。

    Returns:
        Number of new sessions (0 means no new sessions to review).
    """
    if since is None and profile_id:
        since = review_watermark_at(profile_id, db_path=db_path)

    profile = (profile_id or "").strip()
    if not profile:
        logger.warning(
            "_count_new_sessions: empty profile_id — refusing to count instance-wide"
        )
        return 0

    if since is None:
        logger.info(
            "_count_new_sessions: no review watermark yet — no new sessions "
            "(首次运行宁可静默，不用滑动窗口)"
        )
        return 0

    path = os.path.expanduser(db_path) if db_path else RUNTIME_DB_PATH
    if not os.path.isfile(path):
        logger.debug("runtime.db not found, assuming no new sessions")
        return 0

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        clause = session_count_clause(conn)
        # 只数**本 profile** 的会话（issue #89：无 profile 谓词 = 把别人的会话
        # 算进自己的复盘）。缺失归属（profile_id 为 NULL/空串）的旧会话不命中。
        sql = (
            "SELECT COUNT(*) as cnt FROM sessions "
            "WHERE created_at > ? AND profile_id = ?"
        )
        if clause:
            sql += " AND " + clause
        row = conn.execute(
            sql, (since.strftime("%Y-%m-%d %H:%M:%S"), profile)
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


def promotion_conclusion_text(report) -> str:
    """技能沉淀盘点 → 一句结论（报告与收件箱共用 · 无实质内容 ⇒ 空串）.

    只在**本轮确有生成 / 跳过 / 失败**时返回非空文本 —— 避免每轮定时噪音。
    """
    if report is None or not getattr(report, "has_substantive", False):
        return ""
    counts = getattr(report, "counts", {}) or {}
    parts = [
        (
            f"技能沉淀: 生成 {int(counts.get('generated', 0))} 个, "
            f"跳过 {int(counts.get('skipped', 0))} 个, "
            f"失败 {int(counts.get('failed', 0))} 个"
        )
    ]
    names = list(getattr(report, "generated_names", []) or [])
    if names:
        parts.append("已生成: " + ", ".join(names))
    skipped = list(getattr(report, "skipped", []) or [])
    if skipped:
        parts.append(
            "跳过: " + ", ".join(f"{o.skill_name}({o.reason})" for o in skipped[:3])
        )
    failed = list(getattr(report, "failed", []) or [])
    if failed:
        parts.append(
            "失败: " + ", ".join(f"{o.skill_name}({o.reason})" for o in failed[:3])
        )
    return " · ".join(parts)[:300]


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
