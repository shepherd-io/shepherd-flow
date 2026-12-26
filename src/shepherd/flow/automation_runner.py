"""0.7.0 · #432 M2 · 事件自动化 Runner（游标 / 单活租约 / 条件求值 / 动作执行 / run log）。

真源：``docs/design/event-automation.md`` §3（运行模型）/ §9（run log）/ §10（失败处理与防护）。

执行骨架（一个 tick 做什么）
---------------------------

1. 取游标（``automation_runner_state.last_event_id``）；**首次**启动时把游标设成当前
   ``max(domain_events.id)`` —— 不重放安装 / 建规则前的历史事件。
2. 按 ``id`` 升序读 ``domain_events``（batch 默认 100）。对每个事件：
   - 空项目事件 / 未登记事件 / ``actor_uid`` 以 ``automation:`` 开头的事件 ⇒ 跳过；
   - 按 ``created_at_ms, id`` 升序读该项目的启用规则；规则 ``start_after_event_id`` 边界
     之前的事件跳过；trigger 不命中跳过；
   - 已有 ``(rule_id, event_id)`` 终态 run ⇒ 跳过（**幂等闸门**，失败也占位、v1 不重试）；
   - 限流（单规则 60/min、项目 300/min）命中 ⇒ 写一条 ``failed`` run
     （``error_code=automation_rate_limited``），不执行动作；
   - 条件求值：``false`` ⇒ 不写 run（避免事件风暴）；求值异常 ⇒ 视同 ``false``；
   - 条件为真 ⇒ **一个 ``BEGIN IMMEDIATE`` 事务**内：顺序执行动作（每个动作走命令层）
     + 写一条 ``succeeded`` run。任一动作失败 ⇒ 整笔回滚，另写一条 ``failed`` run，
     规则 ``consecutive_failures += 1``（到 5 次自动停用并写配置事件）。
3. 一个事件的全部规则跑完 ⇒ 独立事务把游标推到该事件 id。中途崩溃 ⇒ 重启会重新看到
   该事件，但已成功的 ``(rule_id, event_id)`` 有 run 不会重复执行。

异常隔离（§10）
---------------

单条规则的任何 ``Exception``（不只 ``sqlite3.Error``）只记进 ``stats["errors"]``，同事件
其他规则照跑、游标照常前进；``run_forever`` 单轮异常只记日志并继续下一轮（``KeyboardInterrupt``
仍退出）。run_id 由调用方生成并贯穿到底：``automation_runs.id`` = 返回 ``run_id`` =
动作幂等键前缀 ``automation:<run_id>:<index>``（成功 / 失败 run 同一个口径）。

单活租约（§3.4）
---------------

``automation_runner_lease``（``lease_name='automation'``）—— ``embedded``（gateway 进程内
线程）与 ``standalone``（``shepherd automation run``）**共用同一租约名**，靠 ``BEGIN IMMEDIATE``
写锁串行化；租约过期可被接管。``run-once`` 同样先拿租约再处理（拿不到 ⇒ 直接返回「别人在跑」）。
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import automation_condition as condition_model
from shepherd.flow import automation_context as context_model
from shepherd.flow import automation_errors as auto_errors
from shepherd.flow import automation_events as event_model
from shepherd.flow import automation_exec as exec_model
from shepherd.flow import automation_rules as rule_model
from shepherd.flow import events as flow_events
from shepherd.flow import subscriptions as subscription_policy

logger = logging.getLogger(__name__)

TABLE_EVENTS = "domain_events"

#: 默认批大小 / 轮询间隔（秒）/ 租约时长（毫秒）。
DEFAULT_BATCH_SIZE = 100
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_LEASE_TTL_MS = 30_000
#: 限流窗口与阈值（§10：单规则 60/min、项目 300/min）。
RATE_WINDOW_MS = 60_000
RATE_LIMIT_PER_RULE = 60
RATE_LIMIT_PER_PROJECT = 300
#: 连续失败自动停用阈值（§10；与 ``automation_rules.DEFAULT_CONSECUTIVE_FAILURE_LIMIT`` 同源）。
FAILURE_LIMIT = rule_model.DEFAULT_CONSECUTIVE_FAILURE_LIMIT
#: run log 的 ``error_message`` 长度上限（§9.1）。
ERROR_MESSAGE_MAX_LEN = 1000
#: dry-run 的 ``limit`` 边界（§11.1：默认 20，最大 100）。
DRY_RUN_DEFAULT_LIMIT = 20
DRY_RUN_MAX_LIMIT = 100
#: 限流占位 run 的 ``error_code``（不计入下一轮的限流计数，否则会自我锁死）。
CODE_RATE_LIMITED = auto_errors.CODE_AUTOMATION_RATE_LIMITED


@dataclass(frozen=True)
class RunnerSettings:
    """runner 的可调参数（测试可注入；生产由配置 / CLI 默认值决定）。"""

    batch_size: int = DEFAULT_BATCH_SIZE
    poll_interval: float = DEFAULT_POLL_INTERVAL
    lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS
    rate_limit_per_rule: int = RATE_LIMIT_PER_RULE
    rate_limit_per_project: int = RATE_LIMIT_PER_PROJECT
    rate_window_ms: int = RATE_WINDOW_MS
    failure_limit: int = FAILURE_LIMIT


def default_owner() -> str:
    """租约持有者标识：主机名 + pid + 随机后缀（同机多进程也唯一）。"""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _iso(now_ms: int) -> str:
    """毫秒时间戳 ⇒ ISO 文本（与 ``guard.now_ms`` 同一时区口径；可观测用）。"""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


# ══════════════════════════════════════════════════════════════════════════
# 单活租约（automation_runner_lease）
# ══════════════════════════════════════════════════════════════════════════


def acquire_lease(
    conn: sqlite3.Connection, owner: str, *, now_ms: int, ttl_ms: int = DEFAULT_LEASE_TTL_MS
) -> bool:
    """尝试获取 / 续约自动化租约；返回是否持有（已过期 ⇒ 可接管）。"""
    expires = int(now_ms) + int(ttl_ms)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            f"SELECT owner, expires_at_ms FROM {rule_model.TABLE_RUNNER_LEASE}"
            " WHERE lease_name = ?",
            (rule_model.RUNNER_LEASE_NAME,),
        ).fetchone()
        if row is None:
            conn.execute(
                f"INSERT INTO {rule_model.TABLE_RUNNER_LEASE}"
                " (lease_name, owner, expires_at_ms, acquired_at_ms, renewed_at_ms)"
                " VALUES (?, ?, ?, ?, ?)",
                (rule_model.RUNNER_LEASE_NAME, owner, expires, int(now_ms), int(now_ms)),
            )
            held = True
        elif str(row["owner"] or "") == owner or int(row["expires_at_ms"] or 0) <= int(now_ms):
            conn.execute(
                f"UPDATE {rule_model.TABLE_RUNNER_LEASE}"
                " SET owner = ?, expires_at_ms = ?, renewed_at_ms = ?"
                " WHERE lease_name = ?",
                (owner, expires, int(now_ms), rule_model.RUNNER_LEASE_NAME),
            )
            held = True
        else:
            held = False
        conn.execute("COMMIT")
        return held
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def release_lease(conn: sqlite3.Connection, owner: str) -> None:
    """主动释放租约（仅当自己是持有者）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"DELETE FROM {rule_model.TABLE_RUNNER_LEASE}"
            " WHERE lease_name = ? AND owner = ?",
            (rule_model.RUNNER_LEASE_NAME, owner),
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def lease_holder(conn: sqlite3.Connection, *, now_ms: int) -> str:
    """当前租约持有者（未持有 / 已过期 ⇒ 空串）。"""
    try:
        row = conn.execute(
            f"SELECT owner, expires_at_ms FROM {rule_model.TABLE_RUNNER_LEASE}"
            " WHERE lease_name = ?",
            (rule_model.RUNNER_LEASE_NAME,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    if row is None:
        return ""
    if int(row["expires_at_ms"] or 0) <= int(now_ms):
        return ""
    return str(row["owner"] or "")


# ══════════════════════════════════════════════════════════════════════════
# 游标（automation_runner_state）
# ══════════════════════════════════════════════════════════════════════════


def _max_event_id(conn: sqlite3.Connection) -> int:
    if not guard.has_table(conn, TABLE_EVENTS):
        return 0
    row = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {TABLE_EVENTS}").fetchone()
    return int(row[0] or 0) if row is not None else 0


def read_cursor(conn: sqlite3.Connection) -> int | None:
    """读游标；没有行（从未启动）⇒ ``None``。"""
    try:
        row = conn.execute(
            f"SELECT last_event_id FROM {rule_model.TABLE_RUNNER_STATE}"
            " WHERE runner_name = ?",
            (rule_model.RUNNER_NAME,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return int(row["last_event_id"] or 0)


def ensure_cursor(conn: sqlite3.Connection, *, now_ms: int) -> int:
    """取游标；**首次**启动（没有行）⇒ 以当前 ``max(domain_events.id)`` 落一行并返回。

    为什么这样初始化（§3.4）：首次启动不应把安装 / 建规则前的全部历史事件重放一遍。
    """
    current = read_cursor(conn)
    if current is not None:
        return current
    baseline = _max_event_id(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            f"SELECT last_event_id FROM {rule_model.TABLE_RUNNER_STATE}"
            " WHERE runner_name = ?",
            (rule_model.RUNNER_NAME,),
        ).fetchone()
        if row is None:
            conn.execute(
                f"INSERT INTO {rule_model.TABLE_RUNNER_STATE}"
                " (runner_name, last_event_id, last_tick_at_ms, last_error, updated_at_ms)"
                " VALUES (?, ?, ?, '', ?)",
                (rule_model.RUNNER_NAME, baseline, int(now_ms), int(now_ms)),
            )
            conn.execute("COMMIT")
            return baseline
        conn.execute("COMMIT")
        return int(row["last_event_id"] or 0)
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _advance_cursor(conn: sqlite3.Connection, event_id: int, *, now_ms: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"UPDATE {rule_model.TABLE_RUNNER_STATE}"
            " SET last_event_id = ?, last_tick_at_ms = ?, updated_at_ms = ?"
            " WHERE runner_name = ? AND last_event_id < ?",
            (int(event_id), int(now_ms), int(now_ms), rule_model.RUNNER_NAME, int(event_id)),
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _record_tick(conn: sqlite3.Connection, *, now_ms: int, error: str = "") -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"UPDATE {rule_model.TABLE_RUNNER_STATE}"
            " SET last_tick_at_ms = ?, last_error = ?, updated_at_ms = ?"
            " WHERE runner_name = ?",
            (int(now_ms), str(error or "")[:500], int(now_ms), rule_model.RUNNER_NAME),
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def runner_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """可观测投影（``shepherd automation status`` / dry-run 诊断用）。"""
    row = None
    try:
        row = conn.execute(
            f"SELECT * FROM {rule_model.TABLE_RUNNER_STATE} WHERE runner_name = ?",
            (rule_model.RUNNER_NAME,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    state = {
        "runner_name": rule_model.RUNNER_NAME,
        "last_event_id": 0,
        "last_tick_at_ms": 0,
        "last_error": "",
        "updated_at_ms": 0,
        "initialized": row is not None,
    }
    if row is not None:
        state.update(
            {
                "last_event_id": int(row["last_event_id"] or 0),
                "last_tick_at_ms": int(row["last_tick_at_ms"] or 0),
                "last_error": str(row["last_error"] or ""),
                "updated_at_ms": int(row["updated_at_ms"] or 0),
            }
        )
    return state


# ══════════════════════════════════════════════════════════════════════════
# 事件读取与规则匹配
# ══════════════════════════════════════════════════════════════════════════


def _event_columns(conn: sqlite3.Connection) -> set[str]:
    try:
        return set(guard.table_columns(conn, TABLE_EVENTS))
    except sqlite3.Error:
        return set()


def fetch_events_after(
    conn: sqlite3.Connection, after_id: int, *, limit: int
) -> list[dict[str, Any]]:
    """读 ``id > after_id`` 的领域事件（按 id 升序，最多 ``limit`` 条）→ 规范化信封。"""
    if not guard.has_table(conn, TABLE_EVENTS):
        return []
    columns = _event_columns(conn)
    select = (
        "id, occurred_at_ms, actor_uid, actor_agent, on_behalf, action, resource_type,"
        " resource_id, project_id, before_rev, after_rev, payload_json"
    )
    if not columns:  # 极简测试库：只 SELECT 存在的列
        select = "id, occurred_at_ms, actor_uid, action, resource_type, resource_id, payload_json"
    rows = conn.execute(
        f"SELECT {select} FROM {TABLE_EVENTS} WHERE id > ? ORDER BY id ASC LIMIT ?",
        (int(after_id), int(limit)),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        data = {
            "id": int(row["id"]),
            "occurred_at_ms": int(row["occurred_at_ms"] or 0),
            "actor_uid": str(row["actor_uid"] or ""),
            "action": str(row["action"] or ""),
            "resource_type": str(row["resource_type"] or ""),
            "resource_id": str(row["resource_id"] or ""),
            "payload": auto_errors.loads_json(row["payload_json"], {}) or {},
        }
        for key in ("actor_agent", "on_behalf", "project_id"):
            if key in row.keys():
                data[key] = str(row[key] or "")
        for key in ("before_rev", "after_rev"):
            if key in row.keys():
                value = row[key]
                data[key] = int(value) if value is not None else None
        out.append(event_model.normalize_event(data))
    return out


def fetch_event_by_id(conn: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    """按 id 取单条事件（dry-run ``event_id`` 用；读不到 ⇒ ``None``）。"""
    if not guard.has_table(conn, TABLE_EVENTS):
        return None
    rows = fetch_events_after(conn, int(event_id) - 1, limit=1)
    if not rows or int(rows[0]["event_id"]) != int(event_id):
        return None
    return rows[0]


def _load_rules(conn: sqlite3.Connection, project_id: str) -> list[Any]:
    """该项目的启用规则（按 ``created_at_ms, id`` 升序；已软删 / 未启用不返回）。"""
    try:
        return conn.execute(
            f"SELECT * FROM {rule_model.TABLE_RULES}"
            " WHERE project_id = ? AND deleted_at_ms IS NULL AND enabled = 1"
            " ORDER BY created_at_ms ASC, id ASC",
            (str(project_id or ""),),
        ).fetchall()
    except sqlite3.Error:
        return []


def trigger_matches(rule: Mapping[str, Any], action: str) -> bool:
    """事件的 ``action`` 是否命中规则的 ``trigger.events``（glob 语义与订阅同源）。"""
    trigger = rule.get("trigger") if isinstance(rule.get("trigger"), Mapping) else {}
    events = trigger.get("events") if isinstance(trigger, Mapping) else None
    if not isinstance(events, (list, tuple)):
        return False
    return any(
        subscription_policy.pattern_matches(str(pattern), action) for pattern in events
    )


def _has_run(conn: sqlite3.Connection, rule_id: str, event_id: int) -> bool:
    try:
        row = conn.execute(
            f"SELECT 1 FROM {rule_model.TABLE_RUNS} WHERE rule_id = ? AND event_id = ?",
            (str(rule_id), int(event_id)),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _recent_run_count(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    window_ms: int,
    rule_id: str = "",
    project_id: str = "",
) -> int:
    """窗口内的 run 数（**不计**限流占位 run —— 否则一次限流会把自己永久锁死）。"""
    where = "started_at_ms > ? AND error_code != ?"
    params: list[Any] = [int(now_ms) - int(window_ms), CODE_RATE_LIMITED]
    if rule_id:
        where += " AND rule_id = ?"
        params.append(str(rule_id))
    if project_id:
        where += " AND project_id = ?"
        params.append(str(project_id))
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM {rule_model.TABLE_RUNS} WHERE {where}", tuple(params)
        ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0) if row is not None else 0


# ══════════════════════════════════════════════════════════════════════════
# run log 写入（append-only：只 INSERT）
# ══════════════════════════════════════════════════════════════════════════


def _truncate(text: Any, limit: int = ERROR_MESSAGE_MAX_LEN) -> str:
    value = str(text or "")
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _insert_run(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    project_id: str,
    rule_id: str,
    rule_revision: int,
    rule_name: str,
    event: Mapping[str, Any],
    issue_id: str,
    status: str,
    actions: list[dict[str, Any]],
    error_code: str,
    error_message: str,
    started_at_ms: int,
    finished_at_ms: int,
) -> str:
    """写一条终态 run（**写入调用方生成 / 已在用的 ``run_id``**，不自己再造一个）。

    ``run_id`` 必须与动作幂等键前缀 ``automation:<run_id>:<index>`` 同一个值 —— 否则
    run log 的 ``id`` 与命令层幂等记录里的 run_id 对不上（audit / idempotency 断裂）。
    """
    run_id = str(run_id or "").strip()
    if not run_id:
        raise ValueError("_insert_run requires a caller-supplied run_id")
    conn.execute(
        f"INSERT INTO {rule_model.TABLE_RUNS}"
        " (id, project_id, rule_id, rule_revision, rule_name, event_id, event_action,"
        "  trigger_actor_uid, resource_type, resource_id, issue_id, status, actions_json,"
        "  error_code, error_message, started_at_ms, finished_at_ms, duration_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            str(project_id or ""),
            str(rule_id or ""),
            int(rule_revision or 0),
            str(rule_name or ""),
            int(event.get("event_id") or 0),
            str(event.get("event_type") or ""),
            str(event.get("actor_uid") or ""),
            str(event.get("resource_type") or ""),
            str(event.get("resource_id") or ""),
            str(issue_id or ""),
            str(status),
            auto_errors.dumps_canonical(list(actions)),
            str(error_code or ""),
            _truncate(error_message),
            int(started_at_ms),
            int(finished_at_ms),
            max(0, int(finished_at_ms) - int(started_at_ms)),
        ),
    )
    return run_id


def _action_plan(action: Mapping[str, Any], index: int) -> dict[str, Any]:
    return {
        "index": int(index),
        "type": str(action.get("type") or ""),
        "params": {key: value for key, value in action.items() if key != "type"},
    }


class AutomationRunner:
    """事件自动化 runner（同一进程可建多个实例；单活由 DB 租约保证）。"""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        owner: str | None = None,
        settings: RunnerSettings | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self.db_path = db_path
        self.owner = owner or default_owner()
        self.settings = settings or RunnerSettings()
        self._now_ms = now_ms or guard.now_ms

    # ── 连接（独立连接，isolation_level=None 以手写 BEGIN IMMEDIATE）──

    def connect(self, path: str | None = None) -> sqlite3.Connection:
        resolved = path or self.db_path or guard.flow_db_path()
        if not resolved or not os.path.exists(resolved):
            raise FileNotFoundError(f"flow.db 不存在或不可用：{resolved or '-'}")
        conn = sqlite3.connect(
            f"file:{resolved}?mode=rw", uri=True, timeout=15.0, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── 一次 tick ────────────────────────────────────────────────────────

    def run_once(
        self,
        *,
        max_events: int | None = None,
        path: str | None = None,
        acquire: bool = True,
    ) -> dict[str, Any]:
        """跑一轮（最多 ``batch_size`` 个事件）；返回统计。不长期持有租约。"""
        conn = self.connect(path)
        try:
            return self._run_once_on(conn, max_events=max_events, acquire=acquire)
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _run_once_on(
        self, conn: sqlite3.Connection, *, max_events: int | None, acquire: bool = True
    ) -> dict[str, Any]:
        now = int(self._now_ms())
        if acquire:
            if not acquire_lease(
                conn, self.owner, now_ms=now, ttl_ms=self.settings.lease_ttl_ms
            ):
                return {
                    "acquired": False,
                    "holder": lease_holder(conn, now_ms=now),
                    "processed_events": 0,
                    "runs_succeeded": 0,
                    "runs_failed": 0,
                }
        try:
            cursor = ensure_cursor(conn, now_ms=now)
            limit = int(max_events or self.settings.batch_size)
            events = fetch_events_after(conn, cursor, limit=limit)
            stats: dict[str, Any] = {
                "acquired": True,
                "cursor_before": cursor,
                "cursor_after": cursor,
                "processed_events": 0,
                "skipped_events": 0,
                "runs_succeeded": 0,
                "runs_failed": 0,
                "runs": [],
                "errors": [],
            }
            for event in events:
                try:
                    outcome = self.process_event(conn, event)
                except Exception as exc:  # noqa: BLE001 - 单事件异常隔离：游标继续前进
                    self._rollback_quietly(conn)
                    logger.warning(
                        "automation runner event #%s failed: %s", event.get("event_id"), exc
                    )
                    stats["errors"].append(f"event#{event.get('event_id')}: {exc}")
                    outcome = {
                        "skipped": True,
                        "succeeded": 0,
                        "failed": 0,
                        "runs": [],
                        "errors": [],
                    }
                stats["processed_events"] += 1
                if outcome["skipped"]:
                    stats["skipped_events"] += 1
                else:
                    stats["runs_succeeded"] += outcome["succeeded"]
                    stats["runs_failed"] += outcome["failed"]
                    stats["runs"].extend(outcome["runs"])
                if outcome.get("errors"):
                    stats["errors"].extend(outcome["errors"])
                _advance_cursor(conn, int(event["event_id"]), now_ms=int(self._now_ms()))
                stats["cursor_after"] = int(event["event_id"])
            _record_tick(
                conn,
                now_ms=int(self._now_ms()),
                error="; ".join(stats["errors"])[:400],
            )
            return stats
        finally:
            if acquire:
                try:
                    release_lease(conn, self.owner)
                except sqlite3.Error:
                    pass

    @staticmethod
    def _rollback_quietly(conn: sqlite3.Connection) -> None:
        """兜底回滚：异常逃出单规则 / 单事件边界时，别把半个事务留在连接上。"""
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    # ── 单个事件 ─────────────────────────────────────────────────────────

    def process_event(
        self, conn: sqlite3.Connection, event: Mapping[str, Any]
    ) -> dict[str, Any]:
        """处理一个规范化事件：返回 ``{"skipped", "succeeded", "failed", "runs", "errors"}``。"""
        outcome: dict[str, Any] = {
            "skipped": True,
            "succeeded": 0,
            "failed": 0,
            "runs": [],
            "errors": [],
        }
        project_id = str(event.get("project_id") or "").strip()
        if not project_id:
            return outcome
        # 防级联（§10）：v1 不处理自动化主体产生的事件。
        if event_model.is_automation_actor(event.get("actor_uid")):
            return outcome
        action = str(event.get("event_type") or "").strip()
        if not event_model.is_registered(action):
            return outcome
        rules = _load_rules(conn, project_id)
        if not rules:
            return outcome
        outcome["skipped"] = False
        for row in rules:
            rule_id = ""
            try:
                rule_id = str(row["id"] or "")
                rule = rule_model.rule_from_row(row)
                result = self._process_rule(conn, rule, event)
            except Exception as exc:  # noqa: BLE001 - 单规则异常隔离（不拖垮其他规则 / 事件）
                # 一条坏规则（非 sqlite3.Error 的任意异常，例如未预期 RuntimeError）只
                # 记进 stats["errors"]，同事件的其他规则照跑、游标照常前进 —— 决不能让
                # 它中断整个 run_once / 让全局游标卡在这里阻塞后续所有事件。
                self._rollback_quietly(conn)
                label = rule_id or "-"
                logger.warning("automation rule %s raised during event #%s: %s", label,
                               event.get("event_id"), exc)
                outcome["errors"].append(f"{label}: {exc}")
                continue
            if result is None:
                continue
            outcome["runs"].append(result)
            if result["status"] == rule_model.RUN_STATUS_SUCCEEDED:
                outcome["succeeded"] += 1
            else:
                outcome["failed"] += 1
        return outcome

    # ── 单条规则对单个事件 ────────────────────────────────────────────────

    def _process_rule(
        self, conn: sqlite3.Connection, rule: Mapping[str, Any], event: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        rule_id = str(rule.get("id") or "")
        event_id = int(event.get("event_id") or 0)
        if event_id <= int(rule.get("start_after_event_id") or 0):
            return None
        if not trigger_matches(rule, str(event.get("event_type") or "")):
            return None
        if _has_run(conn, rule_id, event_id):
            return None
        project_id = str(rule.get("project_id") or "")
        now = int(self._now_ms())
        context = context_model.build_event_context(conn, event)

        # 限流（§10）：命中 ⇒ 写 failed run（不执行动作）。
        limited = self._rate_limited(
            conn, rule_id=rule_id, project_id=project_id, now_ms=now
        )
        if limited:
            return self._record_failed_run(
                conn,
                rule=rule,
                event=event,
                context=context,
                actions=[],
                error_code=CODE_RATE_LIMITED,
                error_message=(
                    "rate limited: "
                    f"rule={self.settings.rate_limit_per_rule}/min "
                    f"project={self.settings.rate_limit_per_project}/min"
                ),
                now_ms=now,
                count_failure=False,
            )

        condition = rule.get("condition")
        try:
            matched = condition_model.evaluate(condition if condition else {}, context.condition_context)
        except Exception as exc:  # noqa: BLE001 - 求值异常按 false（fail closed）
            logger.warning("automation rule %s condition evaluation failed: %s", rule_id, exc)
            return None
        if not matched:
            return None

        actions = list(rule.get("actions") or [])
        if not actions:
            logger.warning("automation rule %s has no actions (fail closed)", rule_id)
            return None
        return self._execute_run(
            conn, rule=rule, event=event, context=context, actions=actions, now_ms=now
        )

    def _rate_limited(
        self, conn: sqlite3.Connection, *, rule_id: str, project_id: str, now_ms: int
    ) -> bool:
        window = int(self.settings.rate_window_ms)
        if (
            _recent_run_count(conn, now_ms=now_ms, window_ms=window, rule_id=rule_id)
            >= int(self.settings.rate_limit_per_rule)
        ):
            return True
        return (
            _recent_run_count(conn, now_ms=now_ms, window_ms=window, project_id=project_id)
            >= int(self.settings.rate_limit_per_project)
        )

    def _execute_run(
        self,
        conn: sqlite3.Connection,
        *,
        rule: Mapping[str, Any],
        event: Mapping[str, Any],
        context: context_model.EventContext,
        actions: list[dict[str, Any]],
        now_ms: int,
    ) -> dict[str, Any] | None:
        """单规则单事务：动作执行 + succeeded run 同事务提交；失败回滚后写 failed run。"""
        rule_id = str(rule.get("id") or "")
        rule_revision = int(rule.get("revision") or 0)
        rule_name = str(rule.get("name") or "")
        event_id = int(event.get("event_id") or 0)
        project_id = str(rule.get("project_id") or "")
        run_id = rule_model.new_run_id()
        started = now_ms
        executed: list[dict[str, Any]] = []
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 事务内再查一次（写锁下）：并发 runner 不可能同时进到这里
            if _has_run(conn, rule_id, event_id):
                conn.execute("ROLLBACK")
                return None
            for index, action in enumerate(actions):
                entry = _action_plan(action, index)
                ctx = exec_model.ActionContext(
                    conn=conn,
                    project_id=project_id,
                    rule_id=rule_id,
                    rule_revision=rule_revision,
                    run_id=run_id,
                    event=event,
                    issue_id=context.issue_id,
                    task_id=context.task_id,
                    now_ms=int(self._now_ms()),
                    action_index=index,
                )
                try:
                    result = exec_model.execute_action(ctx, action)
                except exec_model.ActionError as exc:
                    entry["status"] = "failed"
                    entry["error"] = exc.to_dict()
                    executed.append(entry)
                    raise
                entry["status"] = "succeeded"
                entry["result"] = result
                executed.append(entry)
            finished = int(self._now_ms())
            _insert_run(
                conn,
                run_id=run_id,
                project_id=project_id,
                rule_id=rule_id,
                rule_revision=rule_revision,
                rule_name=rule_name,
                event=event,
                issue_id=context.issue_id,
                status=rule_model.RUN_STATUS_SUCCEEDED,
                actions=executed,
                error_code="",
                error_message="",
                started_at_ms=started,
                finished_at_ms=finished,
            )
            self._reset_failures(conn, rule_id=rule_id, now_ms=finished)
            conn.execute("COMMIT")
            return {
                "run_id": run_id,
                "rule_id": rule_id,
                "event_id": event_id,
                "status": rule_model.RUN_STATUS_SUCCEEDED,
                "actions": len(executed),
            }
        except exec_model.ActionError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return self._record_failed_run(
                conn,
                rule=rule,
                event=event,
                context=context,
                actions=executed,
                error_code=exc.code,
                error_message=exc.message,
                now_ms=int(self._now_ms()),
                count_failure=True,
                # 复用本次尝试的 run_id：动作幂等键前缀 = failed run 的 id（attempted run 可核对）
                run_id=run_id,
            )
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    # ── 失败 run / 计数 / 自动停用 ──────────────────────────────────────────

    def _record_failed_run(
        self,
        conn: sqlite3.Connection,
        *,
        rule: Mapping[str, Any],
        event: Mapping[str, Any],
        context: context_model.EventContext,
        actions: list[dict[str, Any]],
        error_code: str,
        error_message: str,
        now_ms: int,
        count_failure: bool,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        rule_id = str(rule.get("id") or "")
        rule_revision = int(rule.get("revision") or 0)
        project_id = str(rule.get("project_id") or "")
        event_id = int(event.get("event_id") or 0)
        # 调用方（``_execute_run`` 的动作失败分支）传入它已用于动作幂等键的 run_id；
        # 没有执行过动作的失败（限流占位等）才自己新生成一个。
        run_id = str(run_id or "").strip() or rule_model.new_run_id()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _has_run(conn, rule_id, event_id):
                conn.execute("ROLLBACK")
                return None
            _insert_run(
                conn,
                run_id=run_id,
                project_id=project_id,
                rule_id=rule_id,
                rule_revision=rule_revision,
                rule_name=str(rule.get("name") or ""),
                event=event,
                issue_id=context.issue_id,
                status=rule_model.RUN_STATUS_FAILED,
                actions=actions,
                error_code=error_code,
                error_message=error_message,
                started_at_ms=now_ms,
                finished_at_ms=now_ms,
            )
            auto_disabled = False
            if count_failure:
                auto_disabled = self._bump_failures(
                    conn, rule=rule, now_ms=now_ms, error_code=error_code
                )
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return {
            "run_id": run_id,
            "rule_id": rule_id,
            "event_id": event_id,
            "status": rule_model.RUN_STATUS_FAILED,
            "error_code": error_code,
            "auto_disabled": auto_disabled,
        }

    def _reset_failures(self, conn: sqlite3.Connection, *, rule_id: str, now_ms: int) -> None:
        conn.execute(
            f"UPDATE {rule_model.TABLE_RULES}"
            " SET consecutive_failures = 0, updated_at_ms = ?"
            " WHERE id = ? AND consecutive_failures > 0",
            (int(now_ms), str(rule_id)),
        )

    def _bump_failures(
        self,
        conn: sqlite3.Connection,
        *,
        rule: Mapping[str, Any],
        now_ms: int,
        error_code: str,
    ) -> bool:
        """连续失败 +1；达到阈值 ⇒ 自动停用 + 写配置事件。返回是否刚被停用。"""
        rule_id = str(rule.get("id") or "")
        row = conn.execute(
            f"SELECT consecutive_failures, rule_revision FROM {rule_model.TABLE_RULES}"
            " WHERE id = ?",
            (rule_id,),
        ).fetchone()
        if row is None:
            return False
        failures = int(row["consecutive_failures"] or 0) + 1
        if failures < int(self.settings.failure_limit):
            conn.execute(
                f"UPDATE {rule_model.TABLE_RULES}"
                " SET consecutive_failures = ?, updated_at_ms = ? WHERE id = ?",
                (failures, int(now_ms), rule_id),
            )
            return False
        revision = int(row["rule_revision"] or 0) + 1
        conn.execute(
            f"UPDATE {rule_model.TABLE_RULES}"
            " SET enabled = 0, consecutive_failures = ?, disabled_reason = ?,"
            " rule_revision = ?, updated_by = ?, updated_at_ms = ?"
            " WHERE id = ?",
            (
                failures,
                rule_model.DISABLED_REASON_TOO_MANY_FAILURES,
                revision,
                rule_model.RUNNER_NAME,
                int(now_ms),
                rule_id,
            ),
        )
        after = _rule_snapshot(conn, rule_id)
        flow_events.append(
            flow_events.DomainEvent(
                action=rule_model.ACTION_RULE_DISABLED,
                resource_type=rule_model.RESOURCE_TYPE_AUTOMATION_RULE,
                resource_id=rule_id,
                actor_uid=rule_model.RUNNER_NAME,
                actor_agent="automation",
                project_id=str(rule.get("project_id") or ""),
                before_rev=revision - 1 if revision > 0 else None,
                after_rev=revision,
                payload={
                    "operation": "disable",
                    "reason": rule_model.DISABLED_REASON_TOO_MANY_FAILURES,
                    "consecutive_failures": failures,
                    "last_error_code": str(error_code or ""),
                    "revision": revision,
                    "actor": rule_model.RUNNER_NAME,
                    "before": None,
                    "after": after,
                },
                occurred_at_ms=int(now_ms),
            ),
            conn=conn,
        )
        return True

    # ── 长期运行（embedded 线程 / standalone CLI）──────────────────────────

    def run_forever(self, stop_event: Any = None, *, path: str | None = None) -> None:
        """长期循环：每轮 renew 租约一次；失去租约就静默等待（别的实例在跑）。"""
        conn = self.connect(path)
        try:
            while stop_event is None or not stop_event.is_set():
                now = int(self._now_ms())
                held = acquire_lease(
                    conn, self.owner, now_ms=now, ttl_ms=self.settings.lease_ttl_ms
                )
                if held:
                    try:
                        self._run_once_on(conn, max_events=self.settings.batch_size, acquire=False)
                    except Exception as exc:  # noqa: BLE001 - 单轮异常不退出线程：继续下一轮
                        logger.warning("automation runner tick failed: %s", exc)
                        try:
                            _record_tick(conn, now_ms=int(self._now_ms()), error=str(exc))
                        except Exception:  # noqa: BLE001 - 记录错误本身失败也不能停掉循环
                            pass
                if stop_event is not None:
                    stop_event.wait(self.settings.poll_interval)
                else:
                    time.sleep(self.settings.poll_interval)
        finally:
            try:
                release_lease(conn, self.owner)
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _rule_snapshot(conn: sqlite3.Connection, rule_id: str) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            f"SELECT * FROM {rule_model.TABLE_RULES} WHERE id = ?", (str(rule_id),)
        ).fetchone()
    except sqlite3.Error:
        return None
    return rule_model.rule_from_row(row) if row is not None else None


# ══════════════════════════════════════════════════════════════════════════
# embedded 入口（随网关启动的后台线程；与 standalone 共用同一核心与同一租约）
# ══════════════════════════════════════════════════════════════════════════


def runner_settings_from_config(config: Mapping[str, Any] | None) -> RunnerSettings | None:
    """从 ``deployment.automation`` 解析 runner 参数；**未启用** ⇒ ``None``。

    口径与 ``cron/scheduler.start_cron_scheduler`` 同款保守：缺配置（``config`` 为
    None / 空）⇒ 不启用 —— 网关路径始终传 ``config_loader`` 合并后的配置。

    ``deployment.automation.mode``：``embedded``（网关内嵌线程）或 ``standalone``
    （由 ``shepherd automation run`` 常驻进程消费）。两个入口共用同一核心与同一
    租约名，因此**两种模式同时跑也只会有一个在动**；``mode`` 只决定「网关是否
    起内嵌线程」，standalone 模式下令网关不启动（避免重复劳动）。
    """
    deployment = (config or {}).get("deployment", {}) or {}
    block = deployment.get("automation", {}) or {}
    if not isinstance(block, Mapping):
        return None
    if not block.get("enabled", False):
        return None
    if str(block.get("mode") or "embedded") == "standalone":
        return None
    poll = block.get("poll_interval", DEFAULT_POLL_INTERVAL)
    batch = block.get("batch_size", DEFAULT_BATCH_SIZE)
    try:
        poll_f = float(poll)
        batch_i = int(batch)
    except (TypeError, ValueError):
        return None
    if poll_f <= 0 or batch_i < 1:
        return None
    return RunnerSettings(poll_interval=poll_f, batch_size=batch_i)


def start_automation_runner(
    profile: str | None = None,
    config: Mapping[str, Any] | None = None,
    *,
    db_path: str | None = None,
    stop_event: Any = None,
):
    """随网关启动拉起自动化 runner 的后台守护线程；未启用 ⇒ 返回 None。

    开关：``deployment.automation.enabled``（默认 true，来自 ``config_loader`` 内置
    默认）＋ ``mode`` 不是 ``standalone``。线程随网关进程生灭，不产生孤儿进程；单活
    由 flow.db 的 ``automation_runner_lease`` 保证（网关重启后旧租约过期即被接管）。
    """
    import threading

    settings = runner_settings_from_config(config)
    if settings is None:
        logger.info("automation runner not started (deployment.automation disabled or standalone)")
        return None
    runner = AutomationRunner(
        db_path=db_path or guard.flow_db_path(), settings=settings
    )

    def _loop() -> None:
        try:
            runner.run_forever(stop_event)
        except Exception:  # noqa: BLE001 - 线程体不得静默死掉
            logger.exception("automation runner thread exited unexpectedly")

    thread = threading.Thread(target=_loop, daemon=True, name="automation-runner")
    thread.start()
    logger.info(
        "automation runner started — profile=%s owner=%s interval=%ss batch=%s",
        profile or "-",
        runner.owner,
        settings.poll_interval,
        settings.batch_size,
    )
    return thread


# ══════════════════════════════════════════════════════════════════════════
# dry-run（只读：不写 run、不动游标、不执行动作）
# ══════════════════════════════════════════════════════════════════════════


def dry_run_rule(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    rule_id: str,
    event_id: int | None = None,
    limit: int = DRY_RUN_DEFAULT_LIMIT,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """只读预览一条规则对（最近 N / 指定）事件的匹配与动作计划（§11.1）。

    **不写库、不动游标、不执行动作** —— 调用方给一个只读连接即可。
    """
    now = int(now_ms if now_ms is not None else guard.now_ms())
    rule_row = conn.execute(
        f"SELECT * FROM {rule_model.TABLE_RULES} WHERE id = ? AND project_id = ?",
        (str(rule_id), str(project_id)),
    ).fetchone()
    if rule_row is None:
        raise LookupError("automation_rule_not_found")
    rule = rule_model.rule_from_row(rule_row)
    if rule.get("deleted_at_ms") is not None:
        raise LookupError("automation_rule_not_found")

    events: list[dict[str, Any]] = []
    if event_id is not None:
        single = fetch_event_by_id(conn, int(event_id))
        if single is not None and str(single.get("project_id") or "") == str(project_id):
            events = [single]
    else:
        bounded = max(1, min(int(limit), DRY_RUN_MAX_LIMIT))
        rows = conn.execute(
            f"SELECT id FROM {TABLE_EVENTS} WHERE project_id = ? ORDER BY id DESC LIMIT ?",
            (str(project_id), bounded),
        ).fetchall()
        for row in reversed(rows):
            single = fetch_event_by_id(conn, int(row["id"]))
            if single is not None:
                events.append(single)

    matches: list[dict[str, Any]] = []
    for event in events:
        event_type = str(event.get("event_type") or "")
        entry: dict[str, Any] = {
            "event_id": int(event.get("event_id") or 0),
            "event_action": event_type,
            "occurred_at_ms": int(event.get("occurred_at_ms") or 0),
            "trigger_matched": False,
            "condition_result": False,
            "would_run": False,
            "skip_reason": "",
            "actions": [],
        }
        if event_model.is_automation_actor(event.get("actor_uid")):
            entry["skip_reason"] = "automation_actor_event"
            matches.append(entry)
            continue
        if not event_model.is_registered(event_type):
            entry["skip_reason"] = "event_not_registered"
            matches.append(entry)
            continue
        if not trigger_matches(rule, event_type):
            entry["skip_reason"] = "trigger_not_matched"
            matches.append(entry)
            continue
        entry["trigger_matched"] = True
        if int(event.get("event_id") or 0) <= int(rule.get("start_after_event_id") or 0):
            entry["skip_reason"] = "before_start_after_event_id"
            matches.append(entry)
            continue
        if _has_run(conn, str(rule_id), int(event.get("event_id") or 0)):
            entry["skip_reason"] = "already_processed"
            matches.append(entry)
            continue
        context = context_model.build_event_context(conn, event)
        condition = rule.get("condition")
        try:
            matched = condition_model.evaluate(
                condition if condition else {}, context.condition_context
            )
        except Exception:  # noqa: BLE001 - 求值异常 ⇒ false（fail closed）
            matched = False
        entry["condition_result"] = bool(matched)
        if not matched:
            entry["skip_reason"] = "condition_false"
            matches.append(entry)
            continue
        if _recent_run_count(
            conn,
            now_ms=now,
            window_ms=RATE_WINDOW_MS,
            rule_id=str(rule_id),
        ) >= RATE_LIMIT_PER_RULE or _recent_run_count(
            conn, now_ms=now, window_ms=RATE_WINDOW_MS, project_id=str(project_id)
        ) >= RATE_LIMIT_PER_PROJECT:
            entry["skip_reason"] = CODE_RATE_LIMITED
            matches.append(entry)
            continue
        plans: list[dict[str, Any]] = []
        executable = True
        for index, action in enumerate(rule.get("actions") or []):
            plan = exec_model.plan_action(
                conn,
                project_id=str(project_id),
                action=action,
                issue_id=context.issue_id,
                event=event,
            )
            plan["index"] = index
            plans.append(plan)
            if not plan.get("executable"):
                executable = False
        entry["actions"] = plans
        entry["would_run"] = executable
        if not executable:
            entry["skip_reason"] = "action_not_executable"
        matches.append(entry)

    return {
        "project_id": str(project_id),
        "rule_id": str(rule_id),
        "rule_name": str(rule.get("name") or ""),
        "rule_revision": int(rule.get("revision") or 0),
        "rule_enabled": bool(rule.get("enabled")),
        "dry_run": True,
        "evaluated_events": len(events),
        "matched": matches,
    }


__all__ = [
    "AutomationRunner",
    "CODE_RATE_LIMITED",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_LEASE_TTL_MS",
    "DEFAULT_POLL_INTERVAL",
    "DRY_RUN_DEFAULT_LIMIT",
    "DRY_RUN_MAX_LIMIT",
    "RATE_LIMIT_PER_PROJECT",
    "RATE_LIMIT_PER_RULE",
    "RunnerSettings",
    "acquire_lease",
    "default_owner",
    "dry_run_rule",
    "ensure_cursor",
    "fetch_event_by_id",
    "fetch_events_after",
    "lease_holder",
    "read_cursor",
    "release_lease",
    "runner_settings_from_config",
    "runner_state",
    "start_automation_runner",
    "trigger_matches",
]
