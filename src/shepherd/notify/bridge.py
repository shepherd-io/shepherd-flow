"""内核 → 牧笛 的事件通知桥。

- **独立可选**：不装牧笛就没有这个进程，内核行为完全不变。
- **只读内核**：只读 ``flow.db`` 的 ``domain_events``（append-only）与任务/故事表，
  唯一的写入是自己的状态库 ``notify.db``（游标 + 已发事件）。
- **以应用身份发言**：发送方是「内核通知」（``kind=app`` 的内置应用），不是某个人、
  也不是某个业务智能体。消息只带 id 与事件类型，正文永远回内核取。

跑法::

    python -m shepherd.notify once --dry-run
    python -m shepherd.notify run
    python -m shepherd.notify status
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Iterable

from shepherd.flow import subscriptions as subscription_policy

#: 默认推送的事件（白名单；可用配置覆盖）
DEFAULT_EVENTS = (
    "task.dispatched",
    "task.reassigned",
    "delivery.submitted",
    "acceptance.decided",
    "claim.expired",
)

_EVENT_TEXT = {
    "task.dispatched": "任务已指派给你",
    "task.reassigned": "任务已改派给你",
    "delivery.submitted": "任务已提交交付，待验收",
    "acceptance.decided": "验收结论已出",
    "claim.expired": "你的租约已过期，任务已回到待领",
}


@dataclass
class BridgeConfig:
    flow_db: str
    identity_db: str
    flute_url: str
    flute_token: str
    sender_label: str = "内核通知"
    state_db: str = ""
    events: tuple[str, ...] = DEFAULT_EVENTS
    interval: float = 5.0
    dry_run: bool = False
    timeout: float = 10.0

    def __post_init__(self) -> None:
        if not self.state_db:
            self.state_db = os.path.join(os.path.dirname(self.flow_db), "notify.db")


@dataclass
class BridgeReport:
    scanned: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    permanent: int = 0
    details: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"scanned": self.scanned, "sent": self.sent, "skipped": self.skipped,
                "failed": self.failed, "permanent": self.permanent,
                "details": self.details}


def _ro(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _state(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bridge_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sent_events (
            event_id   INTEGER PRIMARY KEY,
            sent_at_ms INTEGER NOT NULL,
            recipient  TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS failed_events (
            event_id   INTEGER PRIMARY KEY,
            attempts   INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            last_at_ms INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS skipped_permanent (
            event_id   INTEGER PRIMARY KEY,
            reason     TEXT NOT NULL DEFAULT '',
            at_ms      INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS subscription_cursors (
            subscription_id TEXT PRIMARY KEY,
            project_id      TEXT NOT NULL,
            epoch           INTEGER NOT NULL DEFAULT 0,
            cursor_event_id INTEGER NOT NULL DEFAULT 0,
            updated_at_ms   INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subscription_sent (
            subscription_id TEXT NOT NULL,
            event_id        INTEGER NOT NULL,
            msg_id          TEXT NOT NULL,
            sent_at_ms      INTEGER NOT NULL,
            PRIMARY KEY (subscription_id, event_id)
        );
        CREATE TABLE IF NOT EXISTS subscription_skipped (
            subscription_id TEXT NOT NULL,
            event_id        INTEGER NOT NULL,
            reason          TEXT NOT NULL DEFAULT '',
            at_ms           INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (subscription_id, event_id)
        );
        """
    )
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _cursor(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM bridge_state WHERE key='last_rowid'").fetchone()
    return int(row[0]) if row else 0


def _set_cursor(conn: sqlite3.Connection, value: int) -> None:
    conn.execute(
        "INSERT INTO bridge_state(key,value) VALUES('last_rowid',?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(value),),
    )


def _flute_uid_for(identity_db: str, kernel_uid: str) -> str:
    if not kernel_uid:
        return ""
    conn = _ro(identity_db)
    try:
        row = conn.execute(
            "SELECT external_id FROM account_bindings WHERE channel='flute' AND uid=?"
            " AND (revoked_at IS NULL OR revoked_at='') ORDER BY created_at DESC LIMIT 1",
            (kernel_uid,),
        ).fetchone()
    finally:
        conn.close()
    return str(row["external_id"]) if row else ""


def _task_row(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT t.id, t.assignee, t.issue_id, s.owner AS story_owner FROM flow_tasks t"
        " LEFT JOIN issues s ON s.id = t.issue_id WHERE t.id=?",
        (task_id,),
    ).fetchone()


def _task_id_for(event: sqlite3.Row, payload: dict) -> str:
    """事件指向的任务 id。

    ``task.*`` 事件的 ``resource_id`` 就是任务 id；交付 / 验收事件
    （``resource_type=delivery``）的 ``resource_id`` 是交付单号，任务 id 只在
    ``payload["task_id"]`` 里 —— 拿交付单号去查 ``flow_tasks`` 永远是空。
    """
    if str(event["resource_type"] or "") == "task":
        return str(event["resource_id"] or "")
    return str(payload.get("task_id") or "")


def _recipient(event: sqlite3.Row, payload: dict, conn: sqlite3.Connection) -> str:
    """谁该收到这条通知（内核 uid）。返回空串表示不推。"""
    action = str(event["action"])
    task_id = _task_id_for(event, payload)
    task = _task_row(conn, task_id) if task_id else None

    if action == "claim.expired":
        # 内核真实 payload 键是 ``expired_uid``；``holder_uid`` 保留为旧形态兼容。
        return str(payload.get("expired_uid") or payload.get("holder_uid") or "")
    if action in ("task.dispatched", "task.reassigned"):
        # 内核真实 payload 键是 ``to_uid``；``assignee_uid`` 保留兼容，任务行兜底。
        return str(payload.get("to_uid") or payload.get("assignee_uid")
                   or (task["assignee"] if task else "") or "")
    if action == "acceptance.decided":
        return str((task["assignee"] if task else "") or "")
    if action == "delivery.submitted":
        return str((task["story_owner"] if task else "") or "")
    return ""


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _crockford(value: int, width: int) -> str:
    """把整数按 Crockford Base32 编成定宽字符串（低位在右）。"""
    out = []
    for _ in range(width):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def _ulid(ms: int, event_id: int, entropy: int = 0) -> str:
    """按事件生成**确定性** ULID：同一条事件重试得到同一个 msg_id（幂等）。"""
    return _crockford(ms & ((1 << 48) - 1), 10) + _crockford(
        (event_id << 20) | (entropy & 0xFFFFF), 16
    )


def subscription_msg_id(subscription_id: str, event_id: int, occurred_at_ms: int) -> str:
    """显式订阅的确定性 ``msg_id``（26 字符 ULID 形态）。

    时间位取事件 ``occurred_at_ms``；后 80 位 = ``sha256(f"{subscription_id}:{event_id}")``
    的前 10 字节。同一事件同一订阅重试必得同一个 id（牧笛按它去重）。
    """
    digest = hashlib.sha256(f"{subscription_id}:{event_id}".encode()).digest()[:10]
    return _crockford(int(occurred_at_ms or 0) & ((1 << 48) - 1), 10) + _crockford(
        int.from_bytes(digest, "big"), 16
    )


def _content(event: sqlite3.Row, label: str = "内核通知") -> str:
    action = str(event["action"])
    text = _EVENT_TEXT.get(action, action)
    task_id = str(event["resource_id"] or "")
    return json.dumps(
        {
            "title": label,
            "text": text,
            "event": action,
            "event_id": int(event["id"]),
            "task_id": task_id,
            "story_id": str(payload_story(event)),
            "hint": "调 get_task_context 查看权威内容",
        },
        ensure_ascii=False,
    )


def payload_story(event: sqlite3.Row) -> str:
    try:
        return str(json.loads(event["payload_json"] or "{}").get("story_id", ""))
    except ValueError:
        return ""


def _send(cfg: BridgeConfig, to_uid: str, content: str, *, msg_id: str,
          story_id: str = "") -> dict:
    """统一发送口：`chat` 是绕行类型（不建立会话状态），适合系统通知。

    `msg_id` 由事件确定 ⇒ 重试幂等（牧笛按它去重）。
    """
    body = {"msg_id": msg_id, "to": to_uid, "content": content, "type": "chat"}
    if story_id:
        body["story_id"] = story_id
    from shepherd import identity as _kernel_identity

    req = urllib.request.Request(
        f"{_kernel_identity.api_base(cfg.flute_url)}/messages",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.flute_token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
        raw = resp.read().decode() or "{}"
    return json.loads(raw)


def _is_permanent(exc: BaseException) -> bool:
    """永久性失败：重试一百次也不会好，跳过并留痕；否则保序重试。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code not in (408, 425, 429) and exc.code < 500
    if isinstance(exc, ValueError):  # 报文本身不合法
        return True
    return False  # 网络 / 超时 / 5xx：等下一轮


def _advance(state: sqlite3.Connection, event_id: int, *, dry_run: bool) -> None:
    """推进游标；dry-run 时一行都不写（预演不消耗 backlog）。"""
    if not dry_run:
        _set_cursor(state, event_id)


def _state_for(cfg: BridgeConfig) -> sqlite3.Connection:
    """dry-run 且还没有状态库时不落盘（用内存库读游标；不替用户建 notify.db）。"""
    if cfg.dry_run and not os.path.isfile(cfg.state_db):
        return _state(":memory:")
    return _state(cfg.state_db)


# ── 显式订阅（D7：有订阅行的项目进入显式订阅模式，不再跑内置 5 条规则）───────


def _explicit_subscriptions(flow: sqlite3.Connection) -> list[dict]:
    """读 ``flow.db`` 的 ``event_subscriptions``（只读）；无表 / 旧库 ⇒ 空列表。

    旧库与测试库可能没有这张表 —— 那等同于「没有任何显式订阅」，走内置模式。
    """
    if not _has_table(flow, "event_subscriptions"):
        return []
    try:
        rows = flow.execute("SELECT * FROM event_subscriptions").fetchall()
    except sqlite3.Error:
        return []
    out: list[dict] = []
    for row in rows:
        try:
            sub = subscription_policy.row_to_subscription(row)
        except Exception:  # noqa: BLE001 - 单条坏行不拖垮整轮
            sub = None
        if sub is not None:
            out.append(sub)
    return out


def _sub_cursor_upsert(
    state: sqlite3.Connection,
    subscription_id: str,
    project_id: str,
    epoch: int,
    cursor: int,
    *,
    dry_run: bool,
) -> None:
    """落盘某个订阅的游标；dry-run 时不写。"""
    if dry_run:
        return
    state.execute(
        "INSERT INTO subscription_cursors"
        " (subscription_id, project_id, epoch, cursor_event_id, updated_at_ms)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(subscription_id) DO UPDATE SET"
        " project_id=excluded.project_id, epoch=excluded.epoch,"
        " cursor_event_id=excluded.cursor_event_id, updated_at_ms=excluded.updated_at_ms",
        (subscription_id, project_id, int(epoch), int(cursor), int(time.time() * 1000)),
    )


def _project_head_at(flow: sqlite3.Connection, project_id: str, at_ms: int) -> int:
    """``created_at_ms`` 时刻该项目的 max event id（找不到 created 事件时的兜底水位）。"""
    cols = _columns(flow, "domain_events")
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


def _init_subscription_cursor(flow: sqlite3.Connection, sub: dict) -> tuple[int, int]:
    """新订阅首次看到：游标初始化到 ``subscription.created`` 的 id，绝不从 0 重放。

    找不到创建事件（老数据 / 手工插的行）⇒ 退到 ``created_at_ms`` 时刻的项目水位。
    """
    created_id: int | None = None
    if _has_table(flow, "domain_events"):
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
        created_id = _project_head_at(flow, str(sub["project_id"]), int(sub["created_at_ms"]))
    return int(sub["epoch"] or 0), created_id


def _reset_cursor_from_reset_event(flow: sqlite3.Connection, sub: dict) -> int | None:
    """epoch 变化：取最新一条同 epoch 的 ``subscription.cursor_reset`` 的 ``after_event_id``。"""
    if not _has_table(flow, "domain_events"):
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
        if int(payload.get("epoch") or 0) != int(sub["epoch"] or 0):
            continue
        if payload.get("after_event_id") is None:
            return None
        try:
            return int(payload["after_event_id"])
        except (TypeError, ValueError):
            return None
    return None


def _run_subscription(
    cfg: BridgeConfig,
    flow: sqlite3.Connection,
    state: sqlite3.Connection,
    report: BridgeReport,
    sub: dict,
) -> None:
    """处理一个显式订阅：独立游标、独立失败重试（不阻塞其他订阅）。"""
    sid = str(sub["id"])
    project_id = str(sub["project_id"])
    row = state.execute(
        "SELECT epoch, cursor_event_id FROM subscription_cursors WHERE subscription_id=?", (sid,)
    ).fetchone()
    if row is None:
        epoch, cursor = _init_subscription_cursor(flow, sub)
        _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
    else:
        epoch, cursor = int(row[0]), int(row[1])
    target_epoch = int(sub["epoch"] or 0)
    if epoch != target_epoch:
        reset_cursor = _reset_cursor_from_reset_event(flow, sub)
        epoch = target_epoch
        if reset_cursor is not None:
            cursor = reset_cursor
        _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
    if str(sub["state"]) != subscription_policy.STATE_ACTIVE:
        return  # paused：不投递、游标不动；恢复后从原游标追平

    if "project_id" not in _columns(flow, "domain_events"):
        return
    rows = flow.execute(
        "SELECT * FROM domain_events WHERE project_id=? AND id > ? ORDER BY id ASC LIMIT 200",
        (project_id, cursor),
    ).fetchall()
    patterns = [str(p) for p in (sub["event_types"] or [])]
    filters = dict(sub["filters"] or {})
    for event in rows:
        eid = int(event["id"])
        action = str(event["action"])
        report.scanned += 1
        if not any(subscription_policy.pattern_matches(p, action) for p in patterns):
            cursor = eid
            _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
            report.skipped += 1
            continue
        try:
            payload = json.loads(event["payload_json"] or "{}")
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if not subscription_policy.matches_filters(
            resource_type=str(event["resource_type"] or ""),
            payload=payload,
            filters=filters,
        ):
            cursor = eid
            _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
            report.skipped += 1
            continue
        if state.execute(
            "SELECT 1 FROM subscription_sent WHERE subscription_id=? AND event_id=?", (sid, eid)
        ).fetchone():
            cursor = eid
            _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
            report.skipped += 1
            continue
        flute_uid = _flute_uid_for(cfg.identity_db, str(sub["subscriber_uid"] or ""))
        if not flute_uid:
            # 订户没有牧笛绑定：永久跳过并推进游标，不能堵住后续事件
            report.permanent += 1
            report.details.append({"subscription_id": sid, "event_id": eid, "action": action,
                                   "permanent": True, "reason": "no_flute_binding"})
            if not cfg.dry_run:
                state.execute(
                    "INSERT OR REPLACE INTO subscription_skipped"
                    " (subscription_id, event_id, reason, at_ms) VALUES (?,?,?,?)",
                    (sid, eid, "no_flute_binding", int(time.time() * 1000)),
                )
            cursor = eid
            _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
            continue

        content = _content(event, cfg.sender_label)
        story_id = payload_story(event)
        msg_id = subscription_msg_id(sid, eid, int(event["occurred_at_ms"] or 0))
        if cfg.dry_run:
            report.details.append({"subscription_id": sid, "event_id": eid, "action": action,
                                   "to": flute_uid, "content": content, "msg_id": msg_id,
                                   "dry_run": True})
            continue
        try:
            _send(cfg, flute_uid, content, msg_id=msg_id, story_id=story_id)
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError) as exc:
            stamp = int(time.time() * 1000)
            if _is_permanent(exc):
                report.permanent += 1
                report.details.append({"subscription_id": sid, "event_id": eid,
                                       "error": str(exc), "permanent": True})
                state.execute(
                    "INSERT OR REPLACE INTO subscription_skipped"
                    " (subscription_id, event_id, reason, at_ms) VALUES (?,?,?,?)",
                    (sid, eid, str(exc)[:500], stamp),
                )
                cursor = eid
                _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
                state.commit()
                continue
            report.failed += 1
            report.details.append({"subscription_id": sid, "event_id": eid,
                                   "error": str(exc)})
            state.commit()
            return  # 瞬时失败：只停这个订阅，其他订阅照常
        state.execute(
            "INSERT OR REPLACE INTO subscription_sent"
            " (subscription_id, event_id, msg_id, sent_at_ms) VALUES (?,?,?,?)",
            (sid, eid, msg_id, int(time.time() * 1000)),
        )
        cursor = eid
        _sub_cursor_upsert(state, sid, project_id, epoch, cursor, dry_run=cfg.dry_run)
        report.sent += 1
        report.details.append({"subscription_id": sid, "event_id": eid, "action": action,
                               "to": flute_uid, "msg_id": msg_id})


def _run_builtin(
    cfg: BridgeConfig,
    flow: sqlite3.Connection,
    state: sqlite3.Connection,
    report: BridgeReport,
    explicit_projects: set[str],
) -> None:
    """内置 5 条规则（默认模式）：全局 ``last_rowid`` 游标，失败即停保序。

    属于「显式订阅模式」的项目事件直接跳过（由各自的订阅游标处理）。
    """
    has_project = "project_id" in _columns(flow, "domain_events")
    last = _cursor(state)
    rows = flow.execute(
        "SELECT * FROM domain_events WHERE id > ? ORDER BY id ASC LIMIT 200", (last,)
    ).fetchall()
    for event in rows:
        report.scanned += 1
        eid = int(event["id"])
        if has_project:
            project_id = str(event["project_id"] or "")
            if project_id and project_id in explicit_projects:
                _advance(state, eid, dry_run=cfg.dry_run)
                report.skipped += 1
                continue
        if state.execute("SELECT 1 FROM sent_events WHERE event_id=?", (eid,)).fetchone():
            _advance(state, eid, dry_run=cfg.dry_run)
            report.skipped += 1
            continue
        if str(event["action"]) not in cfg.events:
            _advance(state, eid, dry_run=cfg.dry_run)
            report.skipped += 1
            continue
        try:
            payload = json.loads(event["payload_json"] or "{}")
        except ValueError:
            payload = {}
        recipient = _recipient(event, payload, flow)
        if not recipient or recipient == str(event["actor_uid"] or ""):
            _advance(state, eid, dry_run=cfg.dry_run)
            report.skipped += 1
            continue
        flute_uid = _flute_uid_for(cfg.identity_db, recipient)
        if not flute_uid:
            # 没接牧笛的智能体：不推（推了也没人收）
            _advance(state, eid, dry_run=cfg.dry_run)
            report.skipped += 1
            continue

        content = _content(event, cfg.sender_label)
        story_id = payload_story(event)
        if cfg.dry_run:
            report.details.append({"event_id": eid, "action": str(event["action"]),
                                   "to": flute_uid, "content": content, "dry_run": True})
            continue
        msg_id = _ulid(int(event["occurred_at_ms"] or 0) or int(time.time() * 1000), eid)
        try:
            _send(cfg, flute_uid, content, msg_id=msg_id, story_id=story_id)
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError) as exc:
            stamp = int(time.time() * 1000)
            if _is_permanent(exc):
                report.permanent += 1
                report.details.append({"event_id": eid, "error": str(exc),
                                       "permanent": True})
                state.execute(
                    "INSERT OR REPLACE INTO skipped_permanent(event_id, reason, at_ms)"
                    " VALUES(?,?,?)",
                    (eid, str(exc)[:500], stamp),
                )
                _advance(state, eid, dry_run=cfg.dry_run)
                state.commit()
                continue  # 永久性错误不堵后面的通知
            report.failed += 1
            report.details.append({"event_id": eid, "error": str(exc)})
            state.execute(
                "INSERT INTO failed_events(event_id, attempts, last_error, last_at_ms)"
                " VALUES(?,1,?,?) ON CONFLICT(event_id) DO UPDATE SET"
                " attempts=attempts+1, last_error=excluded.last_error,"
                " last_at_ms=excluded.last_at_ms",
                (eid, str(exc), stamp),
            )
            state.commit()
            break  # 瞬时失败：保序，下一轮重试
        state.execute(
            "INSERT OR REPLACE INTO sent_events(event_id, sent_at_ms, recipient)"
            " VALUES(?,?,?)",
            (eid, int(time.time() * 1000), flute_uid),
        )
        _advance(state, eid, dry_run=cfg.dry_run)
        report.sent += 1
        report.details.append({"event_id": eid, "action": str(event["action"]),
                               "to": flute_uid})


def run_once(cfg: BridgeConfig) -> BridgeReport:
    """推一批（游标之后的所有未处理事件）。失败即停，保证顺序与「不漏不重」。

    两套并行的消费方式（D7 项目级模式）：

    - **显式订阅模式**：项目在 ``event_subscriptions`` 有任意行（含 paused / wake）⇒
      只为该项目的 ``mode=notify`` 订阅投递，不再跑内置 5 条规则；
    - **内置默认模式**：没有显式订阅行的项目沿用 5 条规则与全局 ``last_rowid``。

    ``mode=wake`` 一律忽略（留给 4D），不建游标不推进。

    ``dry_run`` 只预演：不推进游标、不记已发、不计 ``sent`` ——
    预演不消耗 backlog，随后的真实运行还能原样送达。
    """
    report = BridgeReport()
    state = _state_for(cfg)
    flow = _ro(cfg.flow_db)
    try:
        subs = _explicit_subscriptions(flow)
        explicit_projects = {str(s["project_id"]) for s in subs if s.get("project_id")}
        _run_builtin(cfg, flow, state, report, explicit_projects)
        for sub in subs:
            if str(sub.get("mode") or "") != subscription_policy.MODE_NOTIFY:
                continue  # wake 订阅不进入通知桥
            _run_subscription(cfg, flow, state, report, sub)
        state.commit()
    finally:
        flow.close()
        state.close()
    return report


def run_forever(cfg: BridgeConfig, *, max_loops: int | None = None) -> None:
    loops = 0
    while max_loops is None or loops < max_loops:
        loops += 1
        try:
            report = run_once(cfg)
        except Exception as exc:  # noqa: BLE001 - 常驻进程不能因一次异常退出
            print(f"[shepherd-notify] 本轮失败：{exc}", file=sys.stderr)
        else:
            if report.sent or report.failed or report.permanent:
                print(f"[shepherd-notify] sent={report.sent} skipped={report.skipped}"
                      f" failed={report.failed} permanent={report.permanent}",
                      file=sys.stderr)
        if max_loops is not None and loops >= max_loops:
            return
        time.sleep(cfg.interval)
