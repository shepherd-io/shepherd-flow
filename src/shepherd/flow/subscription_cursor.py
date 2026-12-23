"""4C（通知桥）/ 4D（wake 宿主消费）共用的订阅游标语义（只读 ``flow.db``）。

两处消费者 —— ``shepherd.notify.bridge`` 与 ``shepherd.gateway.wake_subscription_poller``
—— 对 ``event_subscriptions`` 的游标口径必须逐条一致，各复制一份就会变成两个漂移源
（CI 有 jscpd 新克隆门禁）。这里只放**游标规则**，不碰状态库、不做任何写入：

* 新订阅首次看到：游标初始化到 ``subscription.created`` 的 id，**绝不从 0 重放**；
  找不到创建事件（老数据 / 手工插的行）⇒ 退到 ``created_at_ms`` 时刻的项目水位；
* ``epoch`` 变化：按同 epoch 的 ``subscription.cursor_reset`` 的 ``after_event_id`` 重置。

三条纪律（与 :mod:`._sqlite_guard` 同口径）：

1. **只读** —— 不建表、不写 ``flow.db``；
2. **表/列缺失 ⇒ 降级** —— 返回 ``0`` / ``None``，而不是 ``sqlite3.OperationalError``；
3. **事务边界归调用方** —— 自己开的连接自己 commit。

Design: docs/design/api-and-state-integrity.md
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from . import _sqlite_guard as guard
from . import subscriptions as subscription_policy


def project_head_at(flow: sqlite3.Connection, project_id: str, at_ms: int) -> int:
    """``created_at_ms`` 时刻该项目的最大事件 id（找不到 created 事件时的兜底水位）."""
    cols = guard.table_columns(flow, "domain_events")
    if not project_id or "project_id" not in cols or "occurred_at_ms" not in cols:
        return 0
    try:
        row = flow.execute(
            "SELECT COALESCE(MAX(id), 0) FROM domain_events"
            " WHERE project_id=? AND COALESCE(occurred_at_ms, 0) <= ?",
            (project_id, int(at_ms or 0)),
        ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0) if row is not None else 0


def init_cursor(flow: sqlite3.Connection, sub: Mapping[str, Any]) -> tuple[int, int]:
    """新订阅首次看到：游标初始化到 ``subscription.created`` 的 id，绝不从 0 重放.

    找不到创建事件（老数据 / 手工插的行）⇒ 退到 ``created_at_ms`` 时刻的项目水位。
    """
    created_id: int | None = None
    if guard.has_table(flow, "domain_events"):
        try:
            row = flow.execute(
                "SELECT id FROM domain_events WHERE action=? AND resource_id=?"
                " ORDER BY id DESC LIMIT 1",
                (subscription_policy.ACTION_CREATED, str(sub["id"])),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            created_id = int(row[0])
    if created_id is None:
        created_id = project_head_at(
            flow, str(sub.get("project_id") or ""), int(sub.get("created_at_ms") or 0)
        )
    return int(sub.get("epoch") or 0), int(created_id)


def reset_cursor_from_reset_event(flow: sqlite3.Connection, sub: Mapping[str, Any]) -> int | None:
    """epoch 变化：取最新一条同 epoch 的 ``subscription.cursor_reset`` 的 ``after_event_id``."""
    if not guard.has_table(flow, "domain_events"):
        return None
    try:
        rows = flow.execute(
            "SELECT id, payload_json FROM domain_events WHERE action=? AND resource_id=?"
            " ORDER BY id DESC",
            (subscription_policy.ACTION_CURSOR_RESET, str(sub["id"])),
        ).fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if int(payload.get("epoch") or 0) != int(sub.get("epoch") or 0):
            continue
        if payload.get("after_event_id") is None:
            return None
        try:
            return int(payload["after_event_id"])
        except (TypeError, ValueError):
            return None
    return None
