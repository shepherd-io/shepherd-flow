"""复盘结论收件箱 · Review-insight inbox (复盘产物 ⇒ 智能体上下文).

背景 · Why
----------
「学习复盘」(``gateway/learning_task.py``) 每 6 小时产出一份报告，此前它**只发一条
飞书消息给人看** —— 智能体自己拿不到任何一条结论，于是「复盘修好了也不会变聪明」。
本模块是那批结论的**中转信箱**：

  写方 = 复盘后台线程（同进程，``learning_task``）
  读方 = 入站消息处理（``run_feishu._process_message``）—— 取走 **Top N** 条
         结论性条目（矛盾 / 过时 / 建议），经由**既有注入通道**回注进模型上下文
         （``_build_injected_block`` ⇒ ``_prepend_user_message``）。

🔴 本模块**不是**第二套注入机制 —— 它只是「结论」的落点与消费记录，与
``gateway/system_message_log.py``（出站消息登记表）同款：建表自愈、有界
（TTL + 容量）、失败静默。注入通道仍然只有一条（见 run_feishu 的注入通道规约）。

留痕 · Traceability（注入什么 / 多少条 / 来源必须可查）
-----------------------------------------------------
每一批复盘结论一行，四个字段回答四个问题：

  ``items_json``   复盘产出了什么（全量条目，有界）
  ``shown_count``  实际回注了几条 —— **超出 Top N 的部分不进上下文**
  ``source``       来源（复盘周期 + 生成时刻）
  ``consumed_at``  何时被回注（取即消费 ⇒ 一批结论只回注一次，不重复打扰）

🔁 **入队前按内容指纹去重** · Deduplicate before queueing（:func:`item_fingerprint`
= profile + kind + 正文）：已存在同一结论（含已消费行）⇒ **不重复入队**，日志记
``duplicate``。同一句建议每 6h 入队一次 = 每 6h 把同一条结论塞回上下文（实测
收件箱里 5 行内容完全相同）；内容变了 ⇒ 指纹变了 ⇒ 照常入队。

失败静默 · Fail-silent
----------------------
读写失败绝不影响复盘与消息处理主链路（两侧都是旁路）。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: 数据库路径覆盖（测试隔离用；缺省 = 运行时库，见 :func:`_db_path`）
ENV_DB_PATH = "SHEPHERD_REVIEW_INSIGHT_DB_PATH"

#: 待回注有效期（秒）· 过期即不再回注（陈年结论回注进上下文只会误导）
TTL_SECONDS = 7 * 24 * 3600

#: 行数上限 · 超出淘汰最旧（配合 TTL，保证表有界）
MAX_ROWS = 500

#: 单批条目上限 · 一批结论不该无限长（超出丢弃，不入库）
MAX_ITEMS = 20

#: 单条文本上限（建议类条目）· 收件箱是「结论」不是原文转录
FIELD_LIMIT = 300

#: 清理节流（秒）· 同进程内最多这么频繁地做一次 TTL/容量清理
PRUNE_INTERVAL_SECONDS = 3600

#: 允许回注的条目类别 —— 只**结论**，不含指标（会话数 / 平均轮次是数字，不是结论）
VALID_KINDS = ("contradiction", "stale", "suggestion")

_last_prune: float = 0.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_insight_inbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id  TEXT    NOT NULL,
    source      TEXT    NOT NULL DEFAULT '',
    items_json  TEXT    NOT NULL DEFAULT '[]',
    item_count  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL    NOT NULL,
    consumed_at REAL,
    shown_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_review_insight_inbox_pending
    ON review_insight_inbox(profile_id, consumed_at, created_at);
"""


def _db_path(db_path: Optional[str] = None) -> str:
    """解析收件箱库路径 · Resolve the inbox DB path (argument > env > runtime DB)."""
    if db_path:
        return os.path.expanduser(db_path)
    override = os.environ.get(ENV_DB_PATH)
    if override:
        return os.path.expanduser(override)
    try:
        from shepherd.paths import get_runtime_db_path

        return get_runtime_db_path()
    except Exception:
        return os.path.expanduser("~/.shepherd/data/runtime.db")


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    """建连（自动建目录 + WAL）· Short-lived connection, WAL, auto-created dir."""
    path = _db_path(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except Exception:
        pass
    return conn


def ensure_schema(db_path: Optional[str] = None) -> None:
    """建表（幂等）· Create the inbox table if missing."""
    conn = _connect(db_path)
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _clip(text: Any, limit: int = FIELD_LIMIT) -> str:
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


#: 指纹字段分隔符 · Fingerprint field separator（只在指纹内部用，不落库）
_FP_SEP = "\x1f"


def item_fingerprint(profile_id: str, item: dict) -> str:
    """一条结论的**内容指纹** · Content fingerprint = profile + kind + 正文.

    正文取「这条结论讲了什么」的那一栏：建议类 = ``text``，计数类
    （矛盾 / 过时）= ``count``。同一指纹 ⇒ 同一条结论。

    ⚠️ 指纹用**规范化后**的条目（:func:`normalize_items` 已去空白 / 截断），
    于是「多说一个空格」不会被当成新结论。
    """
    kind = str(item.get("kind") or "")
    if kind == "suggestion":
        payload = str(item.get("text") or "")
    else:
        payload = str(item.get("count") or 0)
    return _FP_SEP.join((str(profile_id or ""), kind, payload))


def _known_fingerprints(conn: sqlite3.Connection, profile_id: str) -> set[str]:
    """该 profile 已入队的结论指纹（**含已消费行**）。

    含已消费行是刻意的：一批结论回注过一次之后再原样入队，等于把同一句话
    反复塞回上下文 —— 那正是「同一结论每 6h 重复入队」的形态。内容变了 ⇒
    指纹变了 ⇒ 照常入队（「变了就重新入队」的语义保留）。
    """
    known: set[str] = set()
    rows = conn.execute(
        "SELECT items_json FROM review_insight_inbox WHERE profile_id = ?",
        (profile_id,),
    ).fetchall()
    for row in rows:
        for item in _parse_items(row["items_json"]):
            known.add(item_fingerprint(profile_id, item))
    return known


def duplicate_count(
    profile_id: str, items: Any, *, db_path: Optional[str] = None
) -> int:
    """这批结论里有几条**已在收件箱**（入队时会被去重）· Duplicates in a batch.

    与 :func:`deliver` 同一判据（同源：:func:`item_fingerprint`），供调用方留痕
    「这一批为什么没入队」——「去重」不该是静默的。
    """
    normalized = normalize_items(items)
    if not normalized:
        return 0
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            known = _known_fingerprints(conn, profile_id)
        finally:
            conn.close()
    except Exception:
        return 0
    return sum(
        1 for item in normalized if item_fingerprint(profile_id, item) in known
    )


def normalize_items(items: Any, *, limit: int = MAX_ITEMS) -> list[dict]:
    """规范化条目（只留合法类别、有界）· Filter + bound the item list.

    只接受 :data:`VALID_KINDS` 里的类别：指标类（会话数 / 平均轮次）不是结论，
    回注进上下文只会稀释注意力（卡片约束：不得把整份报告塞进上下文）。
    """
    out: list[dict] = []
    for raw in list(items or []):
        if len(out) >= max(0, int(limit)):
            break
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "").strip()
        if kind not in VALID_KINDS:
            continue
        if kind == "suggestion":
            text = _clip(raw.get("text"))
            if not text:
                continue
            out.append({"kind": kind, "text": text})
            continue
        try:
            count = int(raw.get("count") or 0)
        except Exception:
            count = 0
        if count <= 0:
            continue
        out.append({"kind": kind, "count": count})
    return out


def deliver(
    profile_id: str,
    items: Any,
    *,
    source: str = "",
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> int:
    """写入一批复盘结论（供后续回注）· Queue a batch of review conclusions.

    Args:
        profile_id: 结论归属的 Agent（一个进程只消费自己那份）。
        items: 结论条目（:func:`normalize_items` 会过滤 + 截断）。
        source: 来源标注（复盘周期 + 生成时刻），入库备查。
        db_path: 覆盖库路径（测试用）。
        now: 覆盖时间戳（测试用）。

    Returns:
        写入的行 id；空条目 / 任何异常都返回 ``0``（旁路，绝不影响复盘主链路）。
    """
    if not profile_id:
        return 0
    normalized = normalize_items(items)
    if not normalized:
        return 0
    stamp = time.time() if now is None else float(now)
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            # ── 入队前按**内容指纹**去重（profile + kind + 正文）──────────────
            # 已存在同一结论 ⇒ 不重复入队：同一句话每 6h 入一次，等于每 6h 把
            # 同一条结论塞回模型上下文（实测 `review_insight_inbox` 里 5 行内容
            # 完全相同的建议）。含**已消费行**一起比 —— 回注过一次的结论再入队
            # 就是重复打扰；内容变化 ⇒ 指纹变化 ⇒ 照常入队。
            known = _known_fingerprints(conn, profile_id)
            fresh = [
                item for item in normalized
                if item_fingerprint(profile_id, item) not in known
            ]
            if not fresh:
                logger.info(
                    "Review insight inbox: duplicate — %d item(s) already queued"
                    " (profile=%s) · 同一结论不重复入队",
                    len(normalized), profile_id,
                )
                return 0
            cursor = conn.execute(
                "INSERT INTO review_insight_inbox"
                " (profile_id, source, items_json, item_count, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    profile_id,
                    _clip(source, 200),
                    json.dumps(fresh, ensure_ascii=False),
                    len(fresh),
                    stamp,
                ),
            )
            row_id = int(cursor.lastrowid or 0)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return 0
    try:
        prune(db_path=db_path, now=stamp)
    except Exception:
        pass
    return row_id


def _parse_items(payload: Any) -> list[dict]:
    try:
        data = json.loads(payload or "[]")
    except Exception:
        return []
    return normalize_items(data)


def take_pending(
    profile_id: str,
    *,
    limit: int = MAX_ITEMS,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """取走待回注的结论（**取即消费**）· Take (and consume) pending conclusions.

    「取即消费」的含义：一批结论**只回注一次** —— 否则每来一条消息都重复塞同一批
    结论，立刻退化成噪声。多批堆积（两次复盘之间没人说话）时**只回注最近一批**：
    更早的批次一并标记消费（``shown_count=0``，留痕可查）—— 逐批回注等于把报告
    摊开塞进上下文，与卡片约束相反。

    Args:
        profile_id: 取谁的结论。
        limit: Top N —— **超出部分不进上下文**（会记在 ``shown_count`` 里）。
        db_path / now: 测试覆盖。

    Returns:
        ``{"items": [...], "shown": n, "total": m, "source": s, "id": i}``；
        没有待回注结论 ⇒ ``items`` 为空、``total`` 为 0。
    """
    empty = {"items": [], "shown": 0, "total": 0, "source": "", "id": 0}
    if not profile_id:
        return empty
    stamp = time.time() if now is None else float(now)
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            rows = conn.execute(
                "SELECT id, source, items_json, item_count FROM review_insight_inbox"
                " WHERE profile_id = ? AND consumed_at IS NULL"
                " ORDER BY created_at DESC, id DESC",
                (profile_id,),
            ).fetchall()
            if not rows:
                return empty
            newest = rows[0]
            items = _parse_items(newest["items_json"])
            top_n = len(items) if not limit or int(limit) <= 0 else int(limit)
            shown = items[:top_n]
            conn.execute(
                "UPDATE review_insight_inbox SET consumed_at = ?, shown_count = ?"
                " WHERE id = ?",
                (stamp, len(shown), newest["id"]),
            )
            stale_ids = [int(r["id"]) for r in rows[1:]]
            if stale_ids:
                marks = ",".join("?" for _ in stale_ids)
                conn.execute(
                    f"UPDATE review_insight_inbox SET consumed_at = ?, shown_count = 0"
                    f" WHERE id IN ({marks})",
                    [stamp, *stale_ids],
                )
            conn.commit()
            total = int(newest["item_count"] or len(items))
        finally:
            conn.close()
    except Exception:
        return empty
    return {
        "items": shown,
        "shown": len(shown),
        "total": max(total, len(items)),
        "source": str(newest["source"] or ""),
        "id": int(newest["id"]),
    }


def pending_count(profile_id: str = "", *, db_path: Optional[str] = None) -> int:
    """待回注批次数（运维 / 测试用）· Number of pending batches."""
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            if profile_id:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM review_insight_inbox"
                    " WHERE profile_id = ? AND consumed_at IS NULL",
                    (profile_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM review_insight_inbox"
                    " WHERE consumed_at IS NULL"
                ).fetchone()
            return int(row["n"] if row else 0)
        finally:
            conn.close()
    except Exception:
        return 0


def lookup(row_id: int, *, db_path: Optional[str] = None) -> Optional[dict]:
    """按行 id 查一条留痕（审计用）· Read one inbox row verbatim."""
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            row = conn.execute(
                "SELECT id, profile_id, source, items_json, item_count,"
                " created_at, consumed_at, shown_count"
                " FROM review_insight_inbox WHERE id = ?",
                (int(row_id),),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "profile_id": row["profile_id"] or "",
        "source": row["source"] or "",
        "items": _parse_items(row["items_json"]),
        "item_count": int(row["item_count"] or 0),
        "created_at": float(row["created_at"] or 0.0),
        "consumed_at": (
            float(row["consumed_at"]) if row["consumed_at"] is not None else None
        ),
        "shown_count": int(row["shown_count"] or 0),
    }


def prune(
    *,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
    force: bool = False,
) -> int:
    """清理过期行 + 容量淘汰（节流）· TTL + capacity pruning.

    Returns:
        删除的行数；异常返回 0。
    """
    global _last_prune
    stamp = time.time() if now is None else float(now)
    if not force and (stamp - _last_prune) < PRUNE_INTERVAL_SECONDS:
        return 0
    _last_prune = stamp
    cutoff = stamp - TTL_SECONDS
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            deleted = conn.execute(
                "DELETE FROM review_insight_inbox WHERE created_at < ?", (cutoff,)
            ).rowcount or 0
            deleted += conn.execute(
                "DELETE FROM review_insight_inbox WHERE id IN ("
                "  SELECT id FROM review_insight_inbox"
                "  ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
                (MAX_ROWS,),
            ).rowcount or 0
            conn.commit()
        finally:
            conn.close()
        return deleted
    except Exception:
        return 0
