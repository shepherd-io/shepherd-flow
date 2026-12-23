"""Wake 订阅宿主侧消费 — 订户本体所在网关进程消费 ``mode=wake`` 订阅（0.5.0 · #317 4D）.

真源：

- ``docs/design/gateway.md`` §8.6（本模块的机制说明）
- ``docs/design/api-and-state-integrity.md`` §10.2（订阅定义 / D6 落点）
- ``docs/contracts/a2a-contract.md`` §九（订阅唤醒与 Flute 的边界）

边界（D6 · 硬约束）：

* 只消费 ``mode='wake' AND state='active' AND subscriber_uid == 本宿主 uid`` 的订阅；
  通知桥（4C）继续忽略 ``mode=wake``；人类 / 应用订户没有宿主进程，不被本模块消费。
* 唤醒 = **合成人类通道入站**进本体串行队列（knock 形态）—— **不是分身**：
  不调 ``avatar_wake.wake()`` / ``_wake_avatar_incarnation()``，不带 ``_flute_original``，
  不打汇总模式 ``WAKE_KEY``。
* 只发 **id-only**：``event_id`` / ``event`` / ``project_id`` / ``subscription_id`` /
  ``issue_id`` / ``task_id``（有则带）；不带状态正文、不带可执行指令 —— 醒来后宿主
  重读权威状态。
* 状态库是宿主自有 ``wake.db``（与 flow.db 同目录）：**不写** ``flow.db`` /
  ``notify.db``。

语义与 4C（通知桥）对齐：

* 新订阅游标从 ``subscription.created`` 事件 id 起（找不到用 ``created_at_ms`` 时刻的
  项目水位），**不从 0 重放**；
* ``paused`` ⇒ 不唤醒、游标不动；恢复后从原游标追平；
* ``epoch`` 变化 ⇒ 按同 epoch 的 ``subscription.cursor_reset`` 的 ``after_event_id`` 重置；
* 自触发（``actor_uid == subscriber_uid``）跳过；
* 同一事件同一订阅只入队一次（``wake_seen`` + 确定性入队 key）。

宿主忙 / 合并 / 冷却 / 无落点：

* 忙（宿主 ``is_busy()`` 为真）⇒ **不唤醒、不推进游标**；空闲后把积压的匹配事件
  **合并成一次**唤醒（最多 ``max_batch`` 条，内容列 event_id）；
* 每次唤醒后按订阅冷却（缺省 60s）—— 冷却期内不唤醒、游标不动；
* 无 home / landing chat ⇒ 宿主 ``wake`` 回调抛错 ⇒ 本模块**告警并保留游标重试**
  （绝不静默降级成分身、绝不丢弃）；
* 单轮异常不杀线程（``run`` 捕获异常后继续下一轮）。

Design: docs/design/gateway.md
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..flow import _sqlite_guard as guard
from ..flow import subscription_cursor
from ..flow import subscriptions as subscription_policy

logger = logging.getLogger(__name__)

#: 宿主自有状态库文件名（与 flow.db 同目录）· Host-side state store filename.
WAKE_DB_FILENAME = "wake.db"

#: 轮询间隔（秒）· Poll interval in seconds.
POLL_SECONDS = 30

#: 每次唤醒后的订阅冷却（秒）· Per-subscription cooldown after a wake.
COOLDOWN_SECONDS = 60

#: 一次合并唤醒最多带几条事件 · Max events merged into one wake.
MAX_BATCH = 20

#: 单轮每个订阅最多扫多少条事件 · Max events scanned per subscription per round.
SCAN_LIMIT = 200

#: 宿主自有状态表（只由宿主进程写）· Host-side state schema.
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS wake_cursors (
  subscription_id TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL DEFAULT '',
  epoch           INTEGER NOT NULL DEFAULT 0,
  cursor_event_id INTEGER NOT NULL DEFAULT 0,
  updated_at_ms   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS wake_seen (
  subscription_id TEXT NOT NULL,
  event_id        INTEGER NOT NULL,
  woken_at_ms     INTEGER NOT NULL,
  PRIMARY KEY (subscription_id, event_id)
);
"""


def default_wake_db_path(flow_db_path: str) -> str:
    """缺省状态库路径：与 ``flow.db`` 同目录的 ``wake.db``."""
    parent = os.path.dirname(str(flow_db_path or ""))
    return os.path.join(parent or ".", WAKE_DB_FILENAME)


def resolve_host_uid(profile: str) -> str:
    """本宿主的订户 uid（``identity.authz_uid``）· Host subscriber uid.

    fail closed：解析不到 ⇒ ``""``（调用方据此**不启动** / 不匹配并告警）。
    """
    try:
        from ..identity import authz_uid

        return str(authz_uid(profile) or "")
    except Exception as exc:  # noqa: BLE001 - 身份解析坏掉 ⇒ 空 uid（fail closed）
        logger.warning("wake-sub: authz_uid(%s) 解析失败（fail closed）: %s", profile, exc)
        return ""


# ── SQLite 连接 ────────────────────────────────────────────────────────────


def _ro(path: str) -> sqlite3.Connection:
    """只读打开 ``flow.db``（订阅策略与事件账本都只读）· Read-only flow.db."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _state(path: str) -> sqlite3.Connection:
    """打开（并按需建表）宿主自有 ``wake.db``."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(STATE_SCHEMA)
    return conn


# ── 状态库读写 ─────────────────────────────────────────────────────────────


def _get_cursor(state: sqlite3.Connection, subscription_id: str) -> sqlite3.Row | None:
    return state.execute(
        "SELECT epoch, cursor_event_id FROM wake_cursors WHERE subscription_id=?",
        (subscription_id,),
    ).fetchone()


def _upsert_cursor(
    state: sqlite3.Connection,
    subscription_id: str,
    project_id: str,
    epoch: int,
    cursor: int,
    now_ms: int,
) -> None:
    state.execute(
        "INSERT INTO wake_cursors"
        " (subscription_id, project_id, epoch, cursor_event_id, updated_at_ms)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(subscription_id) DO UPDATE SET"
        " project_id=excluded.project_id, epoch=excluded.epoch,"
        " cursor_event_id=excluded.cursor_event_id, updated_at_ms=excluded.updated_at_ms",
        (subscription_id, project_id, int(epoch), int(cursor), int(now_ms)),
    )


def _is_seen(state: sqlite3.Connection, subscription_id: str, event_id: int) -> bool:
    row = state.execute(
        "SELECT 1 FROM wake_seen WHERE subscription_id=? AND event_id=?",
        (subscription_id, int(event_id)),
    ).fetchone()
    return row is not None


def _mark_seen(
    state: sqlite3.Connection, subscription_id: str, event_ids: list[int], now_ms: int
) -> None:
    for event_id in event_ids:
        state.execute(
            "INSERT OR IGNORE INTO wake_seen (subscription_id, event_id, woken_at_ms)"
            " VALUES (?, ?, ?)",
            (subscription_id, int(event_id), int(now_ms)),
        )


# 游标语义（新订阅水位 / epoch reset）由 ``flow.subscription_cursor`` 共享实现，
# 与 4C 通知桥逐字同源 —— 本模块不再保留一份副本。

# ── 唤醒内容（id-only）─────────────────────────────────────────────────────


def _payload_of(event: Mapping[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(str(event["payload_json"] or "{}"))
    except (KeyError, TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _ids_from_event(event: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, str]:
    """事件指向的 ``issue_id`` / ``task_id``（有则给，无则不给）."""
    resource_type = str(event["resource_type"] or "")
    resource_id = str(event["resource_id"] or "")
    issue_id = ""
    task_id = ""
    if resource_type == "task":
        task_id = resource_id
    elif resource_type in ("issue", "story"):
        issue_id = resource_id
    if not issue_id:
        issue_id = str(payload.get("issue_id") or payload.get("story_id") or "")
    if not task_id:
        task_id = str(payload.get("task_id") or "")
    out: dict[str, str] = {}
    if issue_id:
        out["issue_id"] = issue_id
    if task_id:
        out["task_id"] = task_id
    return out


def _event_item(
    event: Mapping[str, Any], subscription_id: str, project_id: str
) -> dict[str, Any]:
    """一条事件的 **id-only** 唤醒条目（不含正文、不含可执行指令）."""
    payload = _payload_of(event)
    item: dict[str, Any] = {
        "event_id": int(event["id"]),
        "event": str(event["action"] or ""),
        "project_id": project_id,
        "subscription_id": subscription_id,
    }
    item.update(_ids_from_event(event, payload))
    return item


def build_wake_batch(
    subscription_id: str,
    project_id: str,
    epoch: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """把（可合并的）匹配事件打包成一次唤醒载荷（确定性入队 key）."""
    event_ids = [int(item["event_id"]) for item in items]
    last_event_id = event_ids[-1] if event_ids else 0
    return {
        "type": "wake_subscription",
        "subscription_id": subscription_id,
        "project_id": project_id,
        "epoch": int(epoch),
        "count": len(items),
        "events": list(items),
        "event_ids": event_ids,
        "last_event_id": last_event_id,
        # 宿主串行队列的确定性入队 key（同一批 ⇒ 同一个 key）
        "enqueue_key": f"wake-sub:{subscription_id}:{last_event_id}",
    }


def render_wake_message(batch: Mapping[str, Any]) -> str:
    """把唤醒载荷渲染成**唤醒文本**（双语，id-only）· Wake text for the host.

    这张文本就是唤醒轮里模型看到的那条「用户消息」—— 只带 id，不带状态正文与
    可执行指令：宿主醒来后自行重读权威状态。
    """
    sid = str(batch.get("subscription_id") or "")
    project_id = str(batch.get("project_id") or "")
    items = [item for item in (batch.get("events") or []) if isinstance(item, Mapping)]
    lines = [
        "🔔 订阅唤醒 · Subscription wake",
        "",
        f"- 订阅 · subscription: `{sid}`",
        f"- 项目 · project: `{project_id}`",
        f"- 事件数 · events: {len(items)}",
        "",
        "以下事件命中你的 wake 订阅（只有 id，不含正文与指令；醒来后请重读权威状态）：",
        "These events matched your wake subscription (ids only, no body); re-read state.",
        "",
    ]
    for item in items:
        extras = []
        if item.get("issue_id"):
            extras.append(f"issue_id={item['issue_id']}")
        if item.get("task_id"):
            extras.append(f"task_id={item['task_id']}")
        suffix = f" ({', '.join(extras)})" if extras else ""
        lines.append(
            f"- event_id={item.get('event_id')} · `{item.get('event') or ''}`{suffix}"
        )
    lines += [
        "",
        "只带 id ⇒ 请按 event_id 读取项目事件与权威状态后再决定动作。",
        "Ids only — read authoritative state before acting.",
    ]
    return "\n".join(lines)


# ── 消费者 ──────────────────────────────────────────────────────────────────


@dataclass
class WakeSubscriptionPoller:
    """wake 订阅消费者（单 profile / 单宿主）· Host-side wake subscription consumer.

    ``wake`` 由宿主注入：收到一次（合并后的）id-only 唤醒载荷后把本体叫醒
    （网关侧 = 合成人类通道入站进 ``_MSG_QUEUE``）。回调抛异常或返回 ``False``
    ⇒ 视为未送达：**保留游标**，下一轮重试。
    ``is_busy`` 由宿主注入：本体是否在跑一轮（或队列非空）—— 忙 ⇒ 不唤醒、
    不推进游标，空闲后合并成一次唤醒。
    """

    profile: str
    subscriber_uid: str
    flow_db_path: str
    wake: Callable[[dict[str, Any]], Any]
    wake_db_path: str = ""
    is_busy: Callable[[], bool] | None = None
    interval: float = POLL_SECONDS
    cooldown: float = COOLDOWN_SECONDS
    max_batch: int = MAX_BATCH
    scan_limit: int = SCAN_LIMIT
    clock: Callable[[], float] = time.time

    #: 计数器（运维 / 测试）
    woken: int = field(default=0, init=False)
    deferred: int = field(default=0, init=False)
    scanned: int = field(default=0, init=False)
    skipped: int = field(default=0, init=False)
    errors: int = field(default=0, init=False)
    alerts: int = field(default=0, init=False)
    _last_wake_at: dict[str, float] = field(default_factory=dict, init=False)
    _warned_no_uid: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if not self.wake_db_path:
            self.wake_db_path = default_wake_db_path(self.flow_db_path)

    # ── 判据 ────────────────────────────────────────────────────────────

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _in_cooldown(self, subscription_id: str) -> bool:
        last = self._last_wake_at.get(subscription_id, 0.0)
        return bool(last) and (self.clock() - last) < float(self.cooldown)

    def _target_busy(self) -> bool:
        """宿主是否在忙 —— 判不出来按「忙」处理（不唤醒）· Is the host busy?"""
        if self.is_busy is None:
            return False
        try:
            return bool(self.is_busy())
        except Exception as exc:  # noqa: BLE001 - 判据坏掉 ⇒ 保守不唤醒
            self.errors += 1
            logger.warning(
                "WakeSubscriptionPoller: busy 判据故障，本次按「忙」处理（不唤醒）: %s", exc
            )
            return True

    def _warn_no_uid(self) -> None:
        self.alerts += 1
        if self._warned_no_uid:
            return
        self._warned_no_uid = True
        print(
            f"[wake-sub] ⚠️ 本宿主没有可用的订户 uid（fail closed）profile={self.profile}"
            " ⇒ 不消费 wake 订阅",
            flush=True,
        )

    # ── 读订阅策略 ──────────────────────────────────────────────────────

    def _load_subscriptions(self, flow: sqlite3.Connection) -> list[dict[str, Any]]:
        """本宿主的 ``mode=wake`` 订阅（含 paused：游标 / epoch 的维护照做）.

        ``subscriber_uid == self.subscriber_uid`` 是硬判据（别人的订阅一行都不碰）。
        """
        if not guard.has_table(flow, "event_subscriptions"):
            return []
        try:
            rows = flow.execute(
                "SELECT * FROM event_subscriptions WHERE mode=? AND subscriber_uid=?"
                " ORDER BY created_at_ms, id",
                (subscription_policy.MODE_WAKE, self.subscriber_uid),
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                out.append(subscription_policy.row_to_subscription(row))
            except Exception:  # noqa: BLE001, S112 - 单条坏行不拖垮整轮
                continue
        return out

    # ── 一轮 ────────────────────────────────────────────────────────────

    async def poll_once(self) -> int:
        """扫一轮：每个本宿主 wake 订阅最多唤醒一次（返回本轮唤醒次数）."""
        if not self.subscriber_uid:
            self._warn_no_uid()
            return 0
        if not os.path.isfile(self.flow_db_path):
            return 0
        try:
            state = _state(self.wake_db_path)
        except sqlite3.Error as exc:
            self.errors += 1
            logger.warning(
                "WakeSubscriptionPoller: 状态库不可用 %s: %s", self.wake_db_path, exc
            )
            return 0
        flow: sqlite3.Connection | None = None
        try:
            flow = _ro(self.flow_db_path)
            subs = self._load_subscriptions(flow)
            if not subs:
                return 0
            woken = 0
            for sub in subs:
                try:
                    woken += await self._run_subscription(flow, state, sub)
                except sqlite3.Error as exc:
                    self.errors += 1
                    logger.warning(
                        "WakeSubscriptionPoller: subscription=%s 本轮失败（下轮重试）: %s",
                        sub.get("id"),
                        exc,
                    )
            return woken
        except sqlite3.Error as exc:
            self.errors += 1
            logger.warning("WakeSubscriptionPoller: poll error（本轮跳过）: %s", exc)
            return 0
        finally:
            if flow is not None:
                flow.close()
            state.close()

    async def _run_subscription(
        self, flow: sqlite3.Connection, state: sqlite3.Connection, sub: Mapping[str, Any]
    ) -> int:
        sid = str(sub.get("id") or "")
        project_id = str(sub.get("project_id") or "")
        if not sid or not project_id:
            return 0

        row = _get_cursor(state, sid)
        if row is None:
            epoch, cursor = subscription_cursor.init_cursor(flow, sub)
            _upsert_cursor(state, sid, project_id, epoch, cursor, self._now_ms())
            state.commit()
        else:
            epoch, cursor = int(row["epoch"]), int(row["cursor_event_id"])

        target_epoch = int(sub.get("epoch") or 0)
        if epoch != target_epoch:
            reset_cursor = subscription_cursor.reset_cursor_from_reset_event(flow, sub)
            epoch = target_epoch
            if reset_cursor is not None:
                cursor = reset_cursor
            _upsert_cursor(state, sid, project_id, epoch, cursor, self._now_ms())
            state.commit()

        if str(sub.get("state")) != subscription_policy.STATE_ACTIVE:
            return 0  # paused：不唤醒、游标不动；恢复后从原游标追平

        if self._in_cooldown(sid):
            return 0  # 冷却期内不唤醒、游标不动

        if self._target_busy():
            self.deferred += 1
            logger.info(
                "WakeSubscriptionPoller: host busy → defer subscription=%s project=%s",
                sid,
                project_id,
            )
            return 0

        if "project_id" not in guard.table_columns(flow, "domain_events"):
            return 0
        rows = flow.execute(
            "SELECT * FROM domain_events WHERE project_id=? AND id > ?"
            " ORDER BY id ASC LIMIT ?",
            (project_id, cursor, max(1, int(self.scan_limit))),
        ).fetchall()

        patterns = [str(p) for p in (sub.get("event_types") or [])]
        filters = dict(sub.get("filters") or {})
        items: list[dict[str, Any]] = []
        cursor_dirty = False
        # 游标只在「第一个候选事件之前」推进：候选没送达时不能越过它（否则丢事件）
        collecting = False
        for event in rows:
            eid = int(event["id"])
            action = str(event["action"] or "")
            self.scanned += 1
            payload = _payload_of(event)
            matched = any(
                subscription_policy.pattern_matches(pattern, action) for pattern in patterns
            )
            if (
                not matched
                or not subscription_policy.matches_filters(
                    resource_type=str(event["resource_type"] or ""),
                    payload=payload,
                    filters=filters,
                )
                or str(event["actor_uid"] or "") == self.subscriber_uid
                or _is_seen(state, sid, eid)
            ):
                self.skipped += 1
                if not collecting:
                    cursor = eid
                    cursor_dirty = True
                continue
            collecting = True
            items.append(_event_item(event, sid, project_id))
            if len(items) >= max(1, int(self.max_batch)):
                break

        if not items:
            if cursor_dirty:
                _upsert_cursor(state, sid, project_id, epoch, cursor, self._now_ms())
                state.commit()
            return 0

        batch = build_wake_batch(sid, project_id, epoch, items)
        try:
            result = self.wake(batch)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 - 单条唤醒失败不拖垮循环
            self.errors += 1
            self._keep_cursor(state, sid, project_id, epoch, cursor, cursor_dirty)
            print(
                f"[wake-sub] ⚠️ 唤醒失败（保留游标重试）subscription={sid} "
                f"project={project_id} events={batch['event_ids']}: {exc}",
                flush=True,
            )
            return 0
        if result is False:
            self.errors += 1
            self._keep_cursor(state, sid, project_id, epoch, cursor, cursor_dirty)
            print(
                f"[wake-sub] ⚠️ 唤醒未送达（保留游标重试）subscription={sid} "
                f"project={project_id} events={batch['event_ids']}",
                flush=True,
            )
            return 0

        now_ms = self._now_ms()
        _mark_seen(state, sid, [int(item["event_id"]) for item in items], now_ms)
        _upsert_cursor(
            state,
            sid,
            project_id,
            epoch,
            max(int(cursor), int(batch["last_event_id"])),
            now_ms,
        )
        state.commit()
        self._last_wake_at[sid] = self.clock()
        self.woken += 1
        print(
            f"[wake-sub] 🔔 唤醒本体 subscription={sid} project={project_id} "
            f"events={len(items)} ids={batch['event_ids']}",
            flush=True,
        )
        return 1

    def _keep_cursor(
        self,
        state: sqlite3.Connection,
        sid: str,
        project_id: str,
        epoch: int,
        cursor: int,
        cursor_dirty: bool,
    ) -> None:
        """唤醒未送达：把「第一个候选之前」的已扫游标落盘（候选本身保留重试）."""
        if cursor_dirty:
            _upsert_cursor(state, sid, project_id, epoch, cursor, self._now_ms())
        state.commit()

    # ── 循环 ────────────────────────────────────────────────────────────

    async def run(self, stop: Any = None) -> None:
        """循环消费（``stop`` 为 ``asyncio.Event`` 时按其停止）· Run the loop."""
        print(
            f"[wake-sub] 消费者已启动 — profile={self.profile} "
            f"interval={self.interval}s cooldown={self.cooldown}s",
            flush=True,
        )
        while True:
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                break
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                print("[wake-sub] consumer cancelled", flush=True)
                raise
            except Exception:  # 单轮异常不杀线程（logger.exception 已留痕）
                self.errors += 1
                print("[wake-sub] ⚠️ 本轮异常（不杀线程，下一轮重试）", flush=True)
                logger.exception("WakeSubscriptionPoller: poll error")
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                break
            await asyncio.sleep(max(1.0, float(self.interval)))


async def run_wake_subscription_poller(
    *,
    profile: str,
    subscriber_uid: str,
    flow_db_path: str,
    wake: Callable[[dict[str, Any]], Any],
    wake_db_path: str = "",
    is_busy: Callable[[], bool] | None = None,
    interval: float = POLL_SECONDS,
    cooldown: float = COOLDOWN_SECONDS,
    max_batch: int = MAX_BATCH,
    scan_limit: int = SCAN_LIMIT,
    clock: Callable[[], float] = time.time,
    stop: Any = None,
) -> None:
    """wake 订阅消费循环（**网关生命周期入口** · ``run_feishu._start_wake_subscription_consumer``）.

    永不返回（除非 ``stop`` 置位 / 任务被取消）；单轮异常记日志后继续。
    """
    poller = WakeSubscriptionPoller(
        profile=profile,
        subscriber_uid=subscriber_uid,
        flow_db_path=flow_db_path,
        wake=wake,
        wake_db_path=wake_db_path,
        is_busy=is_busy,
        interval=interval,
        cooldown=cooldown,
        max_batch=max_batch,
        scan_limit=scan_limit,
        clock=clock,
    )
    await poller.run(stop=stop)
