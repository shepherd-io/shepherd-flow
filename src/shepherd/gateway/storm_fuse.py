"""跨会话风暴熔断 · Cross-conversation storm fuse（P0 · 设计 §L2.5 兜底）。

为什么需要它（这是**兜底**，不是主防线）· Why this exists::

    主防线 = ① 只有本体能创建新 Story/新会话（``flow/story_owner`` 的创建权闸）
              ② 收到的消息是否属于「我正在办的那条任务」
    兜底   = ③ 万一前两条被绕过/不适用，风暴本身要被**看见并掐断**。

🔴 判据**不按**「单会话回合数」（用户实测判定，设计 §L3 关键修正）::

    每轮**都开新 conv** ⇒ 每轮的分身都是新的
    ⇒ 「同一会话来回 N 次」这个计数器**每轮被重置** ⇒ 永远达不到上限
    ⇒ 那条防线在拦一个**根本不会累积的量**（拦不住是结构性的，不是阈值没调好）。

改按 **「同一对智能体在时间窗内的新会话总数」** —— 这个量会累积::

    窗内新会话数 > 阈值（默认 10 分钟 > 5 个）⇒ **熔断 + 告警**
    熔断后 ⇒ **停止处理这一对的消息**，直到**人工解除**（不自动过期）

── 三个设计决定 · Three decisions ──────────────────────────────────

1. **计数单位是「会话」，不是「消息」**。同一个 conv 里来回多少次都只算 **1**
   （幂等去重键 = ``(pair_key, conv_id)``）。回声链的特征恰恰是**新 conv 源源不断**，
   而正常的长对话只会有 1 个 conv ⇒ 对正常协作**零误伤**。

2. **对称**：``pair_key`` = 两个 agent id **排序后**拼接 ⇒ ``A→B`` 与 ``B→A``
   是**同一对**。风暴是「这一对在互相刷」，单向计数会被两边各绕一半。

3. **熔断不自动过期**，解除是**人工动作**（``release``）。自动过期 = 风暴在
   冷却期后自己复活（「停一会儿接着刷」正是这类循环的典型形态）。
   裁定的原文就是「直到人工解除」。

── 告警不是一个 print · Alerting ───────────────────────────────────

「熔断」与「告警」是两件事，各自独立可见:

  - **熔断**是**持久事实** —— ``conv_storm_fuse`` 一行（含触发计数 / 窗口 / 阈值 /
    时间）⇒ **可查、可审计、重启不丢**，不依赖任何日志配置（本仓网关从不调
    ``basicConfig``，只靠 logger 的告警在现网**看不见**，见验收纪律 §3m⑦）。
  - **告警**是**推送动作** —— 经 :func:`set_alert_sink` 注入的出口交给投递层
    （网关侧接线 ⇒ 人类真的收到一条消息）。未接线 ⇒ 只记日志（**可发现的缺失**，
    不静默造一个假成功）。

Design: 设计文档「本体唤醒的意义 & Story 派发权」§L2.5 / §L3（P0 卡兜底项）
Design: 设计文档「功能开关规范」（开关 + 阈值单一点位）
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..flow import db as _db

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
# 配置 · Config（默认值**只**写在 config_loader.DEFAULT_CONFIG）
# ══════════════════════════════════════════════════════════════════════

CONFIG_ENABLED = "gateway.storm_fuse.enabled"
CONFIG_WINDOW = "gateway.storm_fuse.window_seconds"
CONFIG_MAX = "gateway.storm_fuse.max_new_conversations"

#: 回落到内置默认 —— **必须与 DEFAULT_CONFIG 一致**（单一真源在那边；
#: 这里的字面量只在「配置读取整个坏掉」时兜底，不是第二条真源）。
_FALLBACK_WINDOW_SECONDS = 600
_FALLBACK_MAX_NEW_CONVERSATIONS = 5

#: ``pair_key`` 的分隔符（两个 agent id 排序后拼接）
PAIR_SEP = "|"

#: 未知对方的占位（同一进程 / 无发送者）—— 单侧入站也要能计数
PAIR_UNKNOWN = "?"

#: 熔断原因文案
REASON_STORM = (
    "跨会话风暴 · conversation storm: 同一对智能体在时间窗内的**新会话总数**超过阈值"
    "（每轮都开新 conv ⇒ 「单会话回合数」拦不住，见设计 §L3 关键修正）"
)


# ══════════════════════════════════════════════════════════════════════
# 配对 · Pairing（对称）
# ══════════════════════════════════════════════════════════════════════

def pair_of(a: str, b: str) -> tuple[str, str]:
    """规范化配对（排序）· Canonical pair — sorted, so A↔B == B↔A."""
    left = (a or "").strip() or PAIR_UNKNOWN
    right = (b or "").strip() or PAIR_UNKNOWN
    return (left, right) if left <= right else (right, left)


def pair_key(a: str, b: str) -> str:
    """配对键（对称、可作主键）· Symmetric pair key."""
    left, right = pair_of(a, b)
    return f"{left}{PAIR_SEP}{right}"


def split_pair_key(key: str) -> tuple[str, str]:
    """``pair_key`` → ``(a, b)``（解析不出来 ⇒ 原样放两侧）."""
    left, sep, right = (key or "").partition(PAIR_SEP)
    if not sep:
        return (key or "", "")
    return (left, right)


# ══════════════════════════════════════════════════════════════════════
# 开关与阈值 · Toggle + thresholds（现读，不缓存）
# ══════════════════════════════════════════════════════════════════════

def enabled(agent: str = "") -> bool:
    """熔断层是否启用 · Is the storm guard enabled?（关闭 = 回到接线前）

    读取失败 ⇒ ``True``（默认开；「开关自己坏掉」不该静默关掉防线）。
    """
    try:
        from ..config_loader import load_feature_flag

        return bool(load_feature_flag(CONFIG_ENABLED, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮入站
        logger.warning(
            "风暴熔断开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            CONFIG_ENABLED, agent or "-", exc,
        )
        return True


def _number(path: str, fallback: int, *, agent: str = "") -> int:
    """读一个数值配置项（非法值 ⇒ **报错**，不静默换数）。

    「静默换数」= 用户写了个错值却毫无察觉，实际生效的是**另一个数** ——
    正是本设计要消灭的那类静默失败（与 ``avatar._limits_from_config`` 同款）。
    """
    try:
        from ..config_loader import load_config_value

        raw = load_config_value(path, agent=agent or "")
    except Exception as exc:  # noqa: BLE001 - 配置整个不可用 ⇒ 内置兜底 + 告警
        logger.warning(
            "风暴熔断配置读取失败（%s）⇒ 用内置兜底 %s: %s", path, fallback, exc,
        )
        return fallback
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"config {path} must be an int, got {raw!r}")
    if raw <= 0:
        raise ValueError(f"config {path} must be > 0, got {raw!r}")
    return raw


def window_seconds(agent: str = "") -> int:
    """时间窗（秒）· Sliding window size."""
    return _number(CONFIG_WINDOW, _FALLBACK_WINDOW_SECONDS, agent=agent)


def max_new_conversations(agent: str = "") -> int:
    """窗内新会话数上限（**超过**才熔断）· Threshold on new conversations."""
    return _number(CONFIG_MAX, _FALLBACK_MAX_NEW_CONVERSATIONS, agent=agent)


# ══════════════════════════════════════════════════════════════════════
# 判定结果 · Decision
# ══════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class StormDecision:
    """一次「记一次新会话」的结果 · Outcome of noting one conversation.

    ``allowed`` 是唯一判据：**False ⇒ 这一对已熔断，这条入站不得处理**。
    """

    allowed: bool
    fused: bool = False
    pair_key: str = ""
    pair_a: str = ""
    pair_b: str = ""
    count: int = 0
    window_seconds: int = 0
    threshold: int = 0
    reason: str = ""
    newly_fused: bool = False
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "fused": self.fused,
            "pair_key": self.pair_key,
            "pair": [self.pair_a, self.pair_b],
            "count": self.count,
            "window_seconds": self.window_seconds,
            "threshold": self.threshold,
            "reason": self.reason,
            "newly_fused": self.newly_fused,
            **({"extra": self.extra} if self.extra else {}),
        }


# ══════════════════════════════════════════════════════════════════════
# 连接 · Connection（与 flow 其它模块同款：读写都走 flow.db）
# ══════════════════════════════════════════════════════════════════════

def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_schema() -> None:
    """确保表存在（熔断可能在**读**路径被调用 —— 表必须随读随建）。"""
    try:
        _db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - 建表失败 ⇒ 由调用方按「不可判」处理
        logger.warning("storm_fuse: ensure_schema failed: %s", exc)


# ══════════════════════════════════════════════════════════════════════
# 告警出口 · Alert sink（网关注入；未注入 ⇒ 只记日志）
# ══════════════════════════════════════════════════════════════════════

_alert_sink: Optional[Callable[[dict], Any]] = None
_alert_lock = threading.Lock()


def set_alert_sink(sink: Optional[Callable[[dict], Any]]) -> None:
    """接线 / 摘除告警出口 · Wire (or unwire) the alert sink.

    Args:
        sink: 可调用 ``sink(payload: dict) -> Any``；payload 含
            ``pair_key / pair_a / pair_b / count / window_seconds / threshold /
            reason / text``（``text`` = 给人类看的一句话）。
            ``None`` ⇒ 摘除（回落：只记日志）。
    """
    global _alert_sink
    with _alert_lock:
        _alert_sink = sink


def alert_sink() -> Optional[Callable[[dict], Any]]:
    """当前告警出口（未接线 ⇒ ``None``）· Current alert sink, if wired."""
    with _alert_lock:
        return _alert_sink


def build_alert_text(decision: StormDecision) -> str:
    """告警正文（人类可读，含**四要素**）· Human-readable alert text."""
    a, b = decision.pair_a or "-", decision.pair_b or "-"
    return (
        "⛔ 会话风暴熔断 · conversation storm fused\n"
        f"- 这一对：`{a}` ↔ `{b}`\n"
        f"- 时间窗内新会话：{decision.count} 个（阈值 {decision.threshold} / "
        f"{decision.window_seconds} 秒）\n"
        f"- 处置：**已停止处理这一对的消息**，需**人工解除**"
        f"（`storm_fuse.release`）恢复\n"
        f"- 缘由：{decision.reason}"
    )


def _emit_alert(decision: StormDecision) -> None:
    """发一次告警（**出口失败绝不改变熔断结果**）· Fire the alert, best-effort.

    熔断是**持久事实**（``conv_storm_fuse`` 行已落库）；告警只是推送 ——
    推送失败不能让「已经熔断了」这件事变成「没熔断」。
    """
    payload = decision.to_dict()
    payload["text"] = build_alert_text(decision)
    logger.error(
        "storm_fuse: ⛔ 熔断 · pair=%s count=%s threshold=%s window=%ss",
        decision.pair_key, decision.count, decision.threshold, decision.window_seconds,
    )
    sink = alert_sink()
    if sink is None:
        logger.warning(
            "storm_fuse: 告警出口未接线（只记日志）—— 人类不会收到推送 · "
            "no alert sink wired",
        )
        return
    try:
        sink(payload)
    except Exception as exc:  # noqa: BLE001 - 告警失败不改变熔断
        logger.error("storm_fuse: 告警出口调用失败（熔断仍然成立）: %s", exc)


# ══════════════════════════════════════════════════════════════════════
# 计数 / 熔断 / 解除 · Count → fuse → release
# ══════════════════════════════════════════════════════════════════════

def count_in_window(pair_key_value: str, window: int) -> int:
    """窗内**去重后**的新会话数 · Distinct new conversations inside the window."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM conv_storm_events "
            "WHERE pair_key = ? AND created_at >= "
            "datetime('now', 'localtime', ?)",
            (pair_key_value, f"-{int(window)} seconds"),
        ).fetchone()
        return int(row["n"] if row is not None else 0)
    finally:
        conn.close()


def _note_event(pair_key_value: str, a: str, b: str, conv_id: str) -> None:
    """记一次「新会话」（幂等：同 ``(pair, conv)`` 只算一次）· Record one event.

    ``conv_id`` 为空 ⇒ **按「一次新的」计**（每次调用一行）：
    网关会话本身就是「一个对话」，拿不到 conv id 时它仍是**新开的一轮**；
    不计数 = 恰好放过最该抓的那类（无 conv id 的裸循环）。
    """
    conn = _connect()
    try:
        if conv_id:
            conn.execute(
                "INSERT OR IGNORE INTO conv_storm_events "
                "(pair_key, pair_a, pair_b, conv_id) VALUES (?, ?, ?, ?)",
                (pair_key_value, a, b, conv_id),
            )
        else:
            conn.execute(
                "INSERT INTO conv_storm_events (pair_key, pair_a, pair_b, conv_id) "
                "VALUES (?, ?, ?, '')",
                (pair_key_value, a, b),
            )
        conn.commit()
    finally:
        conn.close()


def is_fused(pair_a: str, pair_b: str = "") -> bool:
    """这一对是否**处于熔断**（未解除）· Is this pair currently fused?

    ``pair_b`` 省略时把 ``pair_a`` 当 ``pair_key`` 直接查（调用方可能只有键）。
    """
    key = pair_key(pair_a, pair_b) if pair_b else (pair_a or "")
    if not key:
        return False
    _ensure_schema()
    try:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM conv_storm_fuse "
                "WHERE pair_key = ? AND released_at IS NULL",
                (key,),
            ).fetchone()
            return bool(row and int(row["n"]) > 0)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 查不到 ⇒ 不拦（不因库问题冻死会话）
        logger.warning("storm_fuse: is_fused 查询失败 pair=%s: %s", key, exc)
        return False


def open_fuses() -> list[dict]:
    """当前处于熔断的配对清单 · Currently-open fuses (newest first)."""
    _ensure_schema()
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM conv_storm_fuse WHERE released_at IS NULL "
                "ORDER BY id DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("storm_fuse: open_fuses 查询失败: %s", exc)
        return []


def note_new_conversation(
    pair_a: str,
    pair_b: str,
    conv_id: str = "",
    *,
    agent: str = "",
) -> StormDecision:
    """记一次新会话并判定是否熔断 · Note a new conversation, maybe fuse.

    调用点 = **入站**（网关拿到一条系统调度消息时）。语义:

      1. 已熔断 ⇒ 直接返回 ``allowed=False``（**不再计数**，也不再重复告警）
      2. 否则记一次（按 ``(pair, conv)`` 去重），窗口内重新计数
      3. 计数 **>** 阈值 ⇒ 熔断（写 ``conv_storm_fuse``）＋ 告警
      4. 否则放行

    开关关闭 ⇒ 一律 ``allowed=True``、不计数、不熔断（回到接线前）。

    Returns:
        :class:`StormDecision`；``allowed=False`` ⇒ 调用方**必须停止处理**这条入站。
    """
    left, right = pair_of(pair_a, pair_b)
    key = f"{left}{PAIR_SEP}{right}"
    window = window_seconds(agent)
    threshold = max_new_conversations(agent)

    if not enabled(agent):
        return StormDecision(
            allowed=True, fused=False, pair_key=key, pair_a=left, pair_b=right,
            count=0, window_seconds=window, threshold=threshold,
            reason="storm_fuse 关闭 · toggle off（回到接线前）",
            extra={"toggle": "off"},
        )

    _ensure_schema()

    # ① 已熔断 ⇒ 停处理（不计数、不重复告警 —— 否则熔断期间日志会被刷爆）
    if is_fused(key):
        return StormDecision(
            allowed=False, fused=True, pair_key=key, pair_a=left, pair_b=right,
            count=count_in_window(key, window), window_seconds=window,
            threshold=threshold, reason=REASON_STORM,
            extra={"duplicate": True},
        )

    # ② 记一次（幂等）
    try:
        _note_event(key, left, right, (conv_id or "").strip())
    except Exception as exc:  # noqa: BLE001 - 记不上 ⇒ 不熔断（保守：不误伤）
        logger.warning("storm_fuse: 会话计数写入失败 pair=%s: %s", key, exc)
        return StormDecision(
            allowed=True, fused=False, pair_key=key, pair_a=left, pair_b=right,
            count=0, window_seconds=window, threshold=threshold,
            reason=f"计数失败（不熔断）· count failed: {exc}",
        )

    # ③ 窗口内计数 → 判熔断
    count = count_in_window(key, window)
    if count <= threshold:
        return StormDecision(
            allowed=True, fused=False, pair_key=key, pair_a=left, pair_b=right,
            count=count, window_seconds=window, threshold=threshold,
        )

    decision = _fuse(key, left, right, count=count, window=window, threshold=threshold)
    return decision


def _fuse(
    key: str, a: str, b: str, *, count: int, window: int, threshold: int,
) -> StormDecision:
    """落一条熔断记录并告警（幂等：同一对只有一个「未解除」的闸）."""
    newly = False
    try:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO conv_storm_fuse "
                "(pair_key, pair_a, pair_b, reason, trigger_count, "
                " window_seconds, threshold) "
                "SELECT ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS ("
                "  SELECT 1 FROM conv_storm_fuse "
                "  WHERE pair_key = ? AND released_at IS NULL)",
                (key, a, b, REASON_STORM, int(count), int(window), int(threshold), key),
            )
            newly = bool(cur.rowcount)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 落库失败 ⇒ 仍要拦（本次会话必须停）
        logger.error("storm_fuse: 熔断落库失败 pair=%s: %s（本次仍按熔断处理）", key, exc)

    decision = StormDecision(
        allowed=False, fused=True, pair_key=key, pair_a=a, pair_b=b,
        count=count, window_seconds=window, threshold=threshold,
        reason=REASON_STORM, newly_fused=newly,
    )
    if newly:
        _emit_alert(decision)
    return decision


def release(pair_a: str, pair_b: str = "", *, by: str = "") -> bool:
    """**人工解除**熔断 · Manual release（恢复处理这一对的消息）.

    这是「可恢复」那条验收的落点：解除之后，这一对的消息**恢复正常处理**
    （计数仍留在 ``conv_storm_events`` 里 —— 历史不改写；若解除后风暴继续，
    窗口内计数会**再次**触发熔断，这是刻意的：解除不是「清零」）。

    Returns:
        True = 确有闸被解除；False = 这一对本来就没在熔断（**不静默造记录**）。
    """
    key = pair_key(pair_a, pair_b) if pair_b else (pair_a or "")
    if not key:
        return False
    _ensure_schema()
    try:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE conv_storm_fuse "
                "SET released_at = datetime('now', 'localtime'), released_by = ? "
                "WHERE pair_key = ? AND released_at IS NULL",
                ((by or "").strip(), key),
            )
            changed = cur.rowcount > 0
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("storm_fuse: 解除失败 pair=%s: %s", key, exc)
        return False
    if changed:
        logger.warning(
            "storm_fuse: 人工解除 · released pair=%s by=%s（恢复处理这一对的消息）",
            key, (by or "-"),
        )
    return changed


def reset_pair(pair_a: str, pair_b: str = "") -> int:
    """清空这一对的**计数历史**（诊断 / 测试辅助，**不是**解除）.

    🔴 与 :func:`release` 分工不同：``release`` 恢复**处理**，本函数清**计数**。
    正常运维只需 ``release`` —— 手动清计数会让「同一窗口内再次风暴」判不出来。
    """
    key = pair_key(pair_a, pair_b) if pair_b else (pair_a or "")
    if not key:
        return 0
    _ensure_schema()
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM conv_storm_events WHERE pair_key = ?", (key,))
        deleted = int(cur.rowcount or 0)
        conn.commit()
        return deleted
    finally:
        conn.close()


def status() -> dict[str, Any]:
    """熔断层现状（诊断 / 取证用）· Current state of the storm layer."""
    _ensure_schema()
    out: dict[str, Any] = {
        "enabled": enabled(),
        "window_seconds": window_seconds(),
        "max_new_conversations": max_new_conversations(),
        "sink_wired": alert_sink() is not None,
        "open_fuses": open_fuses(),
    }
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT pair_key, COUNT(*) AS n FROM conv_storm_events "
                "WHERE created_at >= datetime('now', 'localtime', ?) "
                "GROUP BY pair_key",
                (f"-{int(out['window_seconds'])} seconds",),
            ).fetchall()
            out["window_counts"] = {r["pair_key"]: int(r["n"]) for r in rows}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("storm_fuse: status 计数查询失败: %s", exc)
        out["window_counts"] = {}
    return out
