"""统一 knock 存储 · Knock signal store (single consumable place) — #243.

knock 的语义是「**留个话，再敲一下门**」:

  ① 话 —— 留在共享层（本模块负责的那一行 ``shared_memories``）；
  ② 门 —— 目标智能体**空闲**时被唤醒（消费者见 ``gateway/knock_poller.py``）。

**为什么统一到一个 store**
--------------------------
此前工具发的 knock（``tools/write_signal.py`` · ``signal_type='knock'``）落
``memories(layer='shared')``，而框架发的 knock（``issue_flow._send_knocks`` /
``phase_approval._emit_knock`` / ``avatar_queue._emit_knock``）落
``shared_memories(predicate='knock')`` ⇒ **两个表、同一个 predicate、任何消费者都只看
到一半**。现在所有 knock 都落 ``shared_memories``:

* ``scope = 'agent:<target>'`` —— 定向（只给目标智能体，可唤醒）
* ``scope = 'team'`` —— 广播（``target_agent`` 为空；**只投递，不唤醒**）
* ``predicate = 'knock'`` —— 唯一类型标记

**信封（payload）形状 · Canonical envelope**
--------------------------------------------
``object`` 列放**纯 JSON**（不再有 ``"<summary> | <json>"`` 这种两段式）。必填五键:

   * ``type``          —— 恒 ``"knock"``
   * ``event``         —— 事件类型（``phase_ready`` / ``approval_decided`` /
                          ``avatar_promoted`` / ``knock``）
   * ``summary``       —— 一行内容（人类/模型可读）
   * ``target_agent``  —— 目标（``""`` = 广播）
   * ``from_agent``    —— 来源

producer 专有字段（``story_id`` / ``phase_id`` / ``approval_id`` / ``queue_id`` …）
**原样平铺在信封顶层**——「不丢数据」：消费者拿到的信封就是这一条信号的全部事实。

**兼容旧行**
------------
读侧 :func:`normalize_envelope` 容忍三种历史形态:

  1. 新信封（带 ``event``/``summary``）；
  2. 框架旧载荷（纯 JSON，无 ``summary``，只有 ``reason``）—— ``summary`` 回落 ``reason``；
  3. ``avatar_queue`` 旧写法 ``"<summary> | <json>"`` —— 拆两段。

**不迁移旧库**：``memories`` 里既有的 ``signal_type='knock'`` 旧行不搬（不新增
迁移/表/列）。它们照旧走旧游标注入（下一轮可见、**不唤醒**——它们本来也不会唤醒）。
新写入一律走本模块 ⇒ 新信号的语义由本模块定义。

**租约（claim lease）**
-----------------------
不许「先读后删」（两个进程会各唤醒一次），也不许「删了再唤醒」（崩溃即丢信号）。
认领 = 一次 **CAS**（``UPDATE … SET predicate='knock_claimed' WHERE id=? AND
predicate='knock'``，只有赢家 ``rowcount == 1``）。认领态的行:

* **不进共享记忆注入**（``SharedMemoryManager.get_unread`` 过滤 ``knock_claimed``）——
  它由唤醒路径交付，再当共享记忆行投一次 = 重复消费；
* 唤醒**失败** ⇒ :func:`release_knock` 放回 ``knock``（下轮重试）；
* 唤醒**成功** ⇒ :func:`consume_knock` 删除（一次性）；
* 进程崩溃 ⇒ 认领行留在库里，租约过期（``_claimed_at`` 起算，默认 300s）后由
  :func:`reclaim_stale_claims` 放回 ``knock`` 重新投递（**不丢**）。

Design: docs/contracts/a2a-contract.md §九
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing
from typing import Any

#: shared_memories.predicate —— 未消费的 knock
KNOCK_PREDICATE = "knock"
#: shared_memories.predicate —— 已被消费者认领（wake 进行中，带租约）
KNOCK_PREDICATE_CLAIMED = "knock_claimed"

#: 信封 type 恒值
KNOCK_TYPE = "knock"

#: 事件类型 · Events（producer 填，消费者按 event 渲染）
KNOCK_EVENT_DEFAULT = "knock"
EVENT_PHASE_READY = "phase_ready"            # issue_flow._send_knocks
EVENT_APPROVAL_DECIDED = "approval_decided"  # phase_approval._emit_knock
EVENT_AVATAR_PROMOTED = "avatar_promoted"    # avatar_queue._emit_knock

#: 旧 ``avatar_queue`` 写法里的分隔符（``"<summary> | <json>"``）
_LEGACY_SUMMARY_SEP = " | "

#: 信封顶层的**权威键**：producer 的 extra 不得覆盖它们
_CANONICAL_KEYS = ("type", "event", "summary", "target_agent", "from_agent")


# ── scope / envelope ────────────────────────────────────────────────


def scope_for(target_agent: str) -> str:
    """目标 → scope。空目标 = 广播（``team``）。"""
    target = (target_agent or "").strip()
    return f"agent:{target}" if target else "team"


def target_from_scope(scope: str) -> str:
    """scope → 目标（``team`` ⇒ ``""`` = 广播）。"""
    text = str(scope or "")
    return text[len("agent:"):] if text.startswith("agent:") else ""


def build_envelope(
    *,
    event: str = "",
    summary: str = "",
    target_agent: str = "",
    from_agent: str = "",
    reason: str = "",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造**规范信封**（写侧唯一入口）· Build the canonical knock envelope.

    ``extra`` 的字段原样保留（producer 专有字段不丢），但**不能覆盖**五个权威键。
    """
    envelope: dict[str, Any] = dict(extra or {})
    envelope.update({
        "type": KNOCK_TYPE,
        "event": str(event or "").strip() or KNOCK_EVENT_DEFAULT,
        "summary": str(summary or ""),
        "target_agent": str(target_agent or ""),
        "from_agent": str(from_agent or ""),
    })
    if reason:
        envelope["reason"] = str(reason)
    elif "reason" not in envelope:
        envelope["reason"] = envelope["summary"]
    return envelope


def normalize_envelope(
    object_text: Any, *, scope: str = "", source_agent: str = ""
) -> dict[str, Any]:
    """旧/新形态 → 规范信封（**读侧兼容**，不丢字段）· Normalize any shape.

    容忍：新信封 JSON / 框架旧纯 JSON（无 ``summary``）/ ``"<summary> | <json>"``
    / 纯文本。缺失的权威键按 ``scope`` / ``source_agent`` 补齐（定向行从 scope 反推
    ``target_agent``——框架旧载荷里本来就没这个字段）。
    """
    text = "" if object_text is None else str(object_text)
    summary = ""
    decoded: Any = None
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError):
        decoded = None

    if isinstance(decoded, dict):
        data: dict[str, Any] = dict(decoded)
    elif _LEGACY_SUMMARY_SEP in text:
        head, _, tail = text.partition(_LEGACY_SUMMARY_SEP)
        try:
            parsed = json.loads(tail)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            data = dict(parsed)
            summary = head.strip()
        else:
            data = {"summary": text}
    elif isinstance(decoded, list):
        data = {"summary": text}
    else:
        data = {"summary": text}

    envelope = dict(data)
    envelope["type"] = str(envelope.get("type") or KNOCK_TYPE)
    envelope["event"] = str(envelope.get("event") or KNOCK_EVENT_DEFAULT)
    envelope["summary"] = str(
        envelope.get("summary") or summary or envelope.get("reason") or ""
    )
    envelope["from_agent"] = str(envelope.get("from_agent") or source_agent or "")
    envelope["target_agent"] = str(
        envelope.get("target_agent") or target_from_scope(scope) or ""
    )
    if "reason" not in envelope:
        envelope["reason"] = envelope["summary"]
    return envelope


# ── write ───────────────────────────────────────────────────────────


def _default_db_path() -> str:
    from ..paths import get_memory_db_path

    return get_memory_db_path()


def write_knock(
    *,
    target: str = "",
    event: str = "",
    summary: str = "",
    source_agent: str = "",
    reason: str = "",
    extra: Mapping[str, Any] | None = None,
    db_path: str | None = None,
) -> str:
    """写一条 knock 到**统一 store**（``shared_memories``）· Write a knock.

    Returns:
        ``shared_memories.id``（12 位 hex）。

    Raises:
        ``DuplicateError`` —— 同一 ``(scope, predicate, object, source_agent)`` 已存在
        （幂等由调用方决定怎么回报：工具回 ``✅``、框架生产者吞掉）。
        其余异常照常抛（生产者自带 ``fail-open``：knock 只是**加速**，不是通路）。
    """
    from .shared import SharedMemoryManager

    envelope = build_envelope(
        event=event,
        summary=summary,
        target_agent=target,
        from_agent=source_agent,
        reason=reason,
        extra=extra,
    )
    mgr = SharedMemoryManager(db_path or _default_db_path())
    return mgr.write(
        scope=scope_for(target),
        predicate=KNOCK_PREDICATE,
        object=json.dumps(envelope, ensure_ascii=False),
        source_agent=source_agent,
    )


# ── read ────────────────────────────────────────────────────────────


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(os.path.expanduser(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_envelope(row: sqlite3.Row) -> dict[str, Any]:
    envelope = normalize_envelope(
        row["object"], scope=row["scope"], source_agent=row["source_agent"]
    )
    # 运行时元信息（下划线前缀）—— 与旧 ``_has_knocks`` 的 ``_memory_id`` 同口径
    data = dict(row)
    envelope.update({
        "_memory_id": data["id"],
        "_created_at": data["created_at"],
        "_seq": data.get("seq", 0),
        "_scope": data["scope"],
        "_predicate": data["predicate"],
        "_source_agent": data["source_agent"],
    })
    return envelope


def list_knocks(
    db_path: str,
    agent_profile: str,
    *,
    limit: int = 10,
    include_claimed: bool = False,
) -> list[dict[str, Any]]:
    """当前智能体**定向**的 knock 行（按时间正序）· Targeted knock rows for an agent.

    只读 ``scope='agent:<profile>'`` —— 广播（``scope='team'``）**不在**唤醒面内
    （case C：广播靠共享记忆游标投递，不唤醒）。
    """
    predicates = (
        (KNOCK_PREDICATE, KNOCK_PREDICATE_CLAIMED)
        if include_claimed
        else (KNOCK_PREDICATE,)
    )
    placeholders = ",".join("?" for _ in predicates)
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"""SELECT rowid AS seq, id, scope, predicate, object,
                       source_agent, created_at
                  FROM shared_memories
                 WHERE scope = ? AND predicate IN ({placeholders})
                 ORDER BY created_at ASC, rowid ASC
                 LIMIT ?""",
            (f"agent:{agent_profile}", *predicates, int(limit)),
        ).fetchall()
    return [_row_to_envelope(row) for row in rows]


def already_delivered(knock: Mapping[str, Any], cursor: tuple[str, str]) -> bool:
    """该 knock 是否已被**下一轮共享记忆注入**消费 · Already injected via cursor?

    判据 = 共享记忆游标（``UnreadCursor.get_state(profile)``）是否已越过本行。
    越过 ⇒ 它已经以「📨 共享记忆」行的形式交付过（case A：目标当时在跑，不唤醒）
    ⇒ 消费者只做收尾清理，**不得**再唤醒一次。
    """
    cursor_ts, cursor_id = cursor or ("", "")
    row_ts = str(knock.get("_created_at") or "")
    if not row_ts:
        return False
    if row_ts > cursor_ts:
        return False
    if row_ts < cursor_ts:
        return True
    row_seq = _as_int(knock.get("_seq"))
    return row_seq <= _as_int(cursor_id)


def _as_int(value: Any) -> int:
    try:
        return int(str(value or "0").strip() or 0)
    except (TypeError, ValueError):
        return 0


# ── claim / release / consume（租约）────────────────────────────────


def claim_knock(
    db_path: str, memory_id: str, *, claimer: str = "", now: float | None = None
) -> dict[str, Any] | None:
    """**原子认领**一条 knock（唯一赢家）· Claim a knock (CAS, single winner).

    CAS 判据 = ``UPDATE … WHERE id=? AND predicate='knock'`` 的 ``rowcount``。
    认领态 = ``predicate='knock_claimed'`` + 信封里写 ``_claimed_by`` / ``_claimed_at``
    （租约起点；不新增列 ⇒ 元信息只能住在 object 这个 JSON 里）。

    Returns:
        认领成功 ⇒ 认领后的信封；被别人拿走 / 不存在 ⇒ ``None``。
    """
    stamp = time.time() if now is None else float(now)
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            """SELECT rowid AS seq, id, scope, predicate, object,
                      source_agent, created_at
                 FROM shared_memories
                WHERE id = ? AND predicate = ?""",
            (memory_id, KNOCK_PREDICATE),
        ).fetchone()
        if row is None:
            return None
        envelope = _row_to_envelope(row)
        envelope["_claimed_by"] = str(claimer or "")
        envelope["_claimed_at"] = stamp
        envelope["_predicate"] = KNOCK_PREDICATE_CLAIMED
        cur = conn.execute(
            "UPDATE shared_memories SET predicate = ?, object = ? "
            "WHERE id = ? AND predicate = ?",
            (
                KNOCK_PREDICATE_CLAIMED,
                json.dumps(envelope, ensure_ascii=False),
                memory_id,
                KNOCK_PREDICATE,
            ),
        )
        conn.commit()
        if cur.rowcount != 1:
            return None
        return envelope


def release_knock(db_path: str, memory_id: str) -> bool:
    """把认领行放回 ``knock``（唤醒失败 / 租约过期）· Release a claim back to pending."""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT object FROM shared_memories WHERE id = ? AND predicate = ?",
            (memory_id, KNOCK_PREDICATE_CLAIMED),
        ).fetchone()
        if row is None:
            return False
        envelope = _claimed_metadata_stripped(row["object"])
        cur = conn.execute(
            "UPDATE shared_memories SET predicate = ?, object = ? "
            "WHERE id = ? AND predicate = ?",
            (
                KNOCK_PREDICATE,
                envelope,
                memory_id,
                KNOCK_PREDICATE_CLAIMED,
            ),
        )
        conn.commit()
        return cur.rowcount == 1


def consume_knock(db_path: str, memory_id: str) -> bool:
    """消费一条 knock（删行）· Consume (delete) a knock once it has been delivered."""
    with closing(_connect(db_path)) as conn:
        cur = conn.execute(
            "DELETE FROM shared_memories WHERE id = ? AND predicate IN (?, ?)",
            (memory_id, KNOCK_PREDICATE, KNOCK_PREDICATE_CLAIMED),
        )
        conn.commit()
        return cur.rowcount > 0


def reclaim_stale_claims(
    db_path: str, agent_profile: str, *, ttl_seconds: float, now: float | None = None
) -> int:
    """租约过期的认领行放回 ``knock``（崩溃恢复，**不丢**）· Reclaim stale claims.

    Returns:
        放回 pending 的行数。
    """
    stamp = time.time() if now is None else float(now)
    ttl = max(0.0, float(ttl_seconds))
    reclaimed = 0
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, object FROM shared_memories WHERE scope = ? AND predicate = ?",
            (f"agent:{agent_profile}", KNOCK_PREDICATE_CLAIMED),
        ).fetchall()
        for row in rows:
            claimed_at = _claimed_at_of(row["object"])
            if claimed_at is None or (stamp - claimed_at) < ttl:
                continue
            cur = conn.execute(
                "UPDATE shared_memories SET predicate = ?, object = ? "
                "WHERE id = ? AND predicate = ?",
                (
                    KNOCK_PREDICATE,
                    _claimed_metadata_stripped(row["object"]),
                    row["id"],
                    KNOCK_PREDICATE_CLAIMED,
                ),
            )
            if cur.rowcount == 1:
                reclaimed += 1
        conn.commit()
    return reclaimed


def _claimed_at_of(object_text: Any) -> float | None:
    try:
        data = json.loads(object_text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("_claimed_at")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _claimed_metadata_stripped(object_text: Any) -> str:
    """去掉租约元信息、原样保留其余字段（认领/放回不丢 producer 数据）."""
    try:
        data = json.loads(object_text)
    except (TypeError, ValueError):
        return str(object_text)
    if isinstance(data, dict):
        data.pop("_claimed_at", None)
        data.pop("_claimed_by", None)
        return json.dumps(data, ensure_ascii=False)
    return str(object_text)


# ── 唤醒文本 ─────────────────────────────────────────────────────────


def render_knock_message(knock: Mapping[str, Any]) -> str:
    """把一条 knock 信封渲染成**唤醒文本**（双语）· Wake text for a knock.

    这张文本就是唤醒轮里模型看到的那条「用户消息」——被唤醒的那一方只看它也能知道
    谁敲的门、为了什么、要接的是哪件事。
    """
    event = str(knock.get("event") or KNOCK_EVENT_DEFAULT)
    from_agent = str(knock.get("from_agent") or "framework")
    summary = str(knock.get("summary") or knock.get("reason") or "").strip()
    reason = str(knock.get("reason") or "").strip()

    lines = [
        "🔔 敲门信号 · Knock signal",
        "",
        f"- 事件 · event: `{event}`",
        f"- 来自 · from: `{from_agent}`",
    ]
    if summary:
        lines.append(f"- 摘要 · summary: {summary}")
    if reason and reason != summary:
        lines.append(f"- 说明 · reason: {reason}")

    details = {
        key: value
        for key, value in knock.items()
        if not key.startswith("_") and key not in _CANONICAL_KEYS and key != "reason"
    }
    if details:
        lines += [
            "",
            "```json",
            json.dumps(details, ensure_ascii=False, indent=2),
            "```",
        ]

    lines += [
        "",
        "请读取共享记忆并接手这一件事（本条是唤醒通知，无需回执）。",
        "Pick this up — read shared memory and continue (no ack needed).",
    ]
    return "\n".join(lines)
