"""在途回合台账 · In-flight turn journal — durable state for a turn that dies mid-flight.

Fixes GitHub #172: before this module, session persistence happened *only* after a
turn returned normally (``GatewayCore._finalize_profile_session``).  A gateway that
received ``SIGTERM`` while the tool loop was running called ``os._exit(0)`` three
seconds later and the whole turn vanished — the inbound user message, the tool
transcript and the partial reply were never written to ``runtime.db``.  After the
restart the session looked as if the turn had never started, while the turn's
external side effects (files, issues, messages, approval cards) were still there.

What this module keeps
---------------------
One row per turn in ``turn_journal`` (runtime.db), written incrementally *while*
the turn runs:

- ``user_content`` / steering text (``steer_text``) — from turn start / injection
- ``tool_trace`` — bounded JSON list of executed tools ``{tool, ok, ms}``
- ``partial_content`` — latest non-empty model output (narration / final draft)
- ``model_turns`` — number of model iterations so far
- ``status`` — ``in_flight`` → ``completed`` | ``interrupted``

Lifecycle (docs/design/message-reliability.md §十三):

1. ``begin_turn`` at turn start (status ``in_flight``).
2. ``note_tool`` / ``note_model_turn`` / ``note_steer`` while the loop runs.
3. Normal end: ``complete_turn`` → ``completed`` + final assistant text.
4. Shutdown: ``flush_interrupted`` synchronously marks every active turn
   ``interrupted`` (reason ``sigterm``) inside the existing 3 s shutdown window.
5. Startup: ``reconcile_interrupted`` marks rows still ``in_flight`` (hard kill /
   crash) as ``interrupted`` (reason ``process_restart``); the next turn in that
   session receives a notice (``format_interrupted_notice``) so the model knows
   work may be half-done and must verify before repeating side effects.
   Reconciliation is **scoped** to the profiles this process is responsible for
   and **age-bounded** (GitHub #301): every gateway + the web runner share one
   ``runtime.db``, so a blind ``WHERE status='in_flight'`` sweep would flip a
   live sibling process's turn (row frozen, ``complete_turn`` matches 0 rows,
   false interruption notice on the next turn).

The journal is **best-effort**: any persistence failure is logged and swallowed so
the message path never breaks because of it.  Existing ``messages`` rows and the
normal turn persistence order are untouched.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable
from typing import Any

logger = logging.getLogger(__name__)

#: 完成行保留时长（天）· Completed journal rows older than this are pruned at startup.
COMPLETED_RETENTION_DAYS = 7

#: 启动对账的陈旧窗口（秒）· Conservative staleness window for startup reconcile.
#: 只有 ``updated_at`` 早于该窗口的 ``in_flight`` 行才会被判为「上一进程遗留」。
#: 取保守下限（10 分钟）：长工具等待（``process`` wait / 长命令子进程）期间
#: 不会刷新 ``updated_at``（只在工具返回或模型轮次时写盘），窗口太短会把仍在
#: 跑的回合误标 interrupted。宁可晚 10 分钟自愈，也不误杀在途回合（GitHub #301）。
RECONCILE_STALE_WINDOW_S = 600

#: 工具轨迹条数上限（防无界增长）· Cap on tool trace entries kept per turn.
MAX_TRACE_ENTRIES = 200

#: 文本字段截断上限 · Bounds for journal text fields (keeps rows small).
_MAX_USER_CHARS = 4000
_MAX_PARTIAL_CHARS = 4000
_MAX_ASSISTANT_CHARS = 8000
_MAX_STEER_CHARS = 2000

#: 进度写盘节流（秒）· Throttle for incremental progress writes.
PROGRESS_WRITE_INTERVAL_S = 0.5

#: SQLite 等待锁上限（毫秒）· Keep well below the 3 s shutdown window.
_BUSY_TIMEOUT_MS = 2000

#: runtime.db 表 DDL · Single source of truth (mirrored by migrations-runtime/034).
TURN_JOURNAL_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS turn_journal (
        turn_id          TEXT PRIMARY KEY,
        session_id       TEXT NOT NULL,
        profile_id       TEXT NOT NULL DEFAULT '',
        status           TEXT NOT NULL DEFAULT 'in_flight',
        interrupt_reason TEXT NOT NULL DEFAULT '',
        user_content     TEXT NOT NULL DEFAULT '',
        steer_text       TEXT NOT NULL DEFAULT '',
        partial_content  TEXT NOT NULL DEFAULT '',
        assistant_content TEXT NOT NULL DEFAULT '',
        tool_trace       TEXT NOT NULL DEFAULT '[]',
        tool_count       INTEGER NOT NULL DEFAULT 0,
        model_turns      INTEGER NOT NULL DEFAULT 0,
        origin           TEXT NOT NULL DEFAULT '',
        sender_id        TEXT NOT NULL DEFAULT '',
        sender_name      TEXT NOT NULL DEFAULT '',
        sender_type      TEXT NOT NULL DEFAULT '',
        sender_uid       TEXT NOT NULL DEFAULT '',
        started_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        ended_at         TEXT,
        surfaced_at      TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_turn_journal_session ON turn_journal(session_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_turn_journal_status ON turn_journal(status)",
)


def _clip(text: Any, limit: int) -> str:
    """Clip *text* to *limit* chars with an explicit omission marker."""
    value = str(text or "")
    if len(value) <= limit:
        return value
    omitted = len(value) - limit
    return f"{value[:limit]}…(+{omitted} chars)"


def _normalize_profiles(profiles: Iterable[str] | str | None) -> frozenset[str]:
    """Normalize a reconcile scope into a frozenset of non-empty profile ids."""
    if profiles is None:
        return frozenset()
    if isinstance(profiles, str):
        profiles = (profiles,)
    return frozenset(
        text for text in (str(p).strip() for p in profiles if p is not None) if text
    )


class TurnJournal:
    """Per-turn journal persisted in ``runtime.db`` (``turn_journal`` table).

    Args:
        db_path: runtime.db path; ``None`` = journaling disabled (no-op).
        reconcile: mark leftover ``in_flight`` rows as ``interrupted`` at
            construction (gateway startup path only).
        reconcile_profiles: profiles this process is responsible for — the
            startup reconcile only ever touches rows whose ``profile_id`` is
            in this set (GitHub #301).  Empty / ``None`` ⇒ reconcile touches
            **no** rows (fail-closed): there is deliberately no "all profiles"
            mode because every gateway and the web runner share one
            ``runtime.db``.
        reconcile_stale_after_s: only rows whose ``updated_at`` is older than
            this window are treated as leftovers; defaults to the conservative
            :data:`RECONCILE_STALE_WINDOW_S`.
    """

    def __init__(
        self,
        db_path: str | None,
        *,
        reconcile: bool = False,
        reconcile_profiles: Iterable[str] | str | None = None,
        reconcile_stale_after_s: float = RECONCILE_STALE_WINDOW_S,
    ):
        self.db_path: str | None = (
            os.path.expanduser(db_path) if db_path else None
        )
        self._lock = threading.Lock()
        #: Active turns (status in_flight) owned by this process.
        self._active: dict[str, dict[str, Any]] = {}
        #: 本进程负责对账的 profile 集合（空集合 = 不对账任何行，fail-closed）。
        self.reconcile_profiles: frozenset[str] = _normalize_profiles(
            reconcile_profiles
        )
        self.reconcile_stale_after_s: float = max(0.0, float(reconcile_stale_after_s))
        if self.db_path:
            self._ensure_schema()
            if reconcile:
                self.reconcile_interrupted()

    # ── DB plumbing ─────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path:
            raise sqlite3.OperationalError("turn_journal: db_path is not configured")
        conn = sqlite3.connect(self.db_path, timeout=_BUSY_TIMEOUT_MS / 1000.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        return conn

    def _ensure_schema(self) -> None:
        if not self.db_path:
            return
        try:
            conn = self._connect()
            try:
                for statement in TURN_JOURNAL_DDL:
                    conn.execute(statement)
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("TurnJournal: schema ensure failed: %s", exc)

    def _execute(self, statements: list[tuple[str, tuple[Any, ...]]]) -> bool:
        if not self.db_path:
            return False
        try:
            conn = self._connect()
            try:
                for sql, params in statements:
                    conn.execute(sql, params)
                conn.commit()
                return True
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("TurnJournal: write failed: %s", exc)
            return False

    # ── turn lifecycle ──────────────────────────

    def begin_turn(
        self,
        *,
        session_id: str,
        profile_id: str = "",
        user_content: str = "",
        origin: str = "",
        sender_id: str = "",
        sender_name: str = "",
        sender_type: str = "",
        sender_uid: str = "",
    ) -> str:
        """Record a turn as ``in_flight``; returns its ``turn_id``."""
        turn_id = uuid.uuid4().hex
        record: dict[str, Any] = {
            "session_id": session_id,
            "user_content": _clip(user_content, _MAX_USER_CHARS),
            "steer": [],
            "partial_content": "",
            "tool_trace": [],
            "tool_count": 0,
            "model_turns": 0,
            "last_progress_write": 0.0,
        }
        with self._lock:
            self._active[turn_id] = record
        self._execute([
            (
                "INSERT INTO turn_journal "
                "(turn_id, session_id, profile_id, status, user_content, origin, "
                " sender_id, sender_name, sender_type, sender_uid) "
                "VALUES (?, ?, ?, 'in_flight', ?, ?, ?, ?, ?, ?)",
                (
                    turn_id,
                    session_id,
                    profile_id,
                    record["user_content"],
                    origin or "",
                    str(sender_id or ""),
                    str(sender_name or ""),
                    str(sender_type or ""),
                    str(sender_uid or ""),
                ),
            )
        ])
        return turn_id

    def note_tool(
        self,
        turn_id: str,
        tool_name: str,
        *,
        ok: bool = True,
        elapsed_ms: float = 0.0,
    ) -> None:
        """Record one executed tool call (bounded trace + persistent progress)."""
        with self._lock:
            record = self._active.get(turn_id)
            if record is None:
                return
            if len(record["tool_trace"]) < MAX_TRACE_ENTRIES:
                record["tool_trace"].append({
                    "tool": str(tool_name),
                    "ok": bool(ok),
                    "ms": int(elapsed_ms or 0),
                })
            record["tool_count"] += 1
            payload = self._progress_payload(record)
        self._persist_progress(turn_id, payload)

    def note_model_turn(
        self,
        turn_id: str,
        *,
        turn: int = 0,
        partial_text: str = "",
    ) -> None:
        """Record model iteration count and latest non-empty output (throttled)."""
        with self._lock:
            record = self._active.get(turn_id)
            if record is None:
                return
            record["model_turns"] = max(record["model_turns"], int(turn or 0))
            if partial_text:
                record["partial_content"] = _clip(partial_text, _MAX_PARTIAL_CHARS)
            now = time.time()
            if now - record["last_progress_write"] < PROGRESS_WRITE_INTERVAL_S:
                return
            record["last_progress_write"] = now
            payload = self._progress_payload(record)
        self._persist_progress(turn_id, payload)

    def note_steer(self, turn_id: str, text: str) -> None:
        """Record a mid-turn user message injected into the loop (steer)."""
        with self._lock:
            record = self._active.get(turn_id)
            if record is None or not str(text or "").strip():
                return
            record["steer"].append(str(text))
            record["steer_text"] = _clip(
                "\n".join(record["steer"]), _MAX_STEER_CHARS
            )
            payload = self._progress_payload(record)
        self._persist_progress(turn_id, payload)

    def recorder(self, turn_id: str) -> "TurnRecorder":
        """Return a bound handle the agent loop can call safely (``ctx`` attr)."""
        return TurnRecorder(self, turn_id)

    def _progress_payload(self, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "partial_content": record.get("partial_content", ""),
            "steer_text": _clip("\n".join(record.get("steer", [])), _MAX_STEER_CHARS),
            "tool_trace": json.dumps(record.get("tool_trace", []), ensure_ascii=False),
            "tool_count": int(record.get("tool_count", 0)),
            "model_turns": int(record.get("model_turns", 0)),
        }

    def _persist_progress(self, turn_id: str, payload: dict[str, Any]) -> None:
        self._execute([
            (
                "UPDATE turn_journal SET partial_content = ?, steer_text = ?, "
                "tool_trace = ?, tool_count = ?, model_turns = ?, "
                "updated_at = datetime('now','localtime') "
                "WHERE turn_id = ? AND status = 'in_flight'",
                (
                    payload["partial_content"],
                    payload["steer_text"],
                    payload["tool_trace"],
                    payload["tool_count"],
                    payload["model_turns"],
                    turn_id,
                ),
            )
        ])

    def complete_turn(self, turn_id: str, *, assistant_content: str = "") -> None:
        """Mark a normally finished turn ``completed`` with its final reply."""
        with self._lock:
            record = self._active.pop(turn_id, None) or {}
            payload = self._progress_payload(record)
        if not self.db_path:
            return
        self._execute([
            (
                "UPDATE turn_journal SET status = 'completed', "
                "interrupt_reason = '', "
                "assistant_content = ?, partial_content = ?, steer_text = ?, "
                "tool_trace = ?, tool_count = ?, model_turns = ?, "
                "updated_at = datetime('now','localtime'), "
                "ended_at = datetime('now','localtime') "
                "WHERE turn_id = ? AND status = 'in_flight'",
                (
                    _clip(assistant_content, _MAX_ASSISTANT_CHARS),
                    payload["partial_content"] or _clip(assistant_content, _MAX_PARTIAL_CHARS),
                    payload["steer_text"],
                    payload["tool_trace"],
                    payload["tool_count"],
                    payload["model_turns"],
                    turn_id,
                ),
            )
        ])

    def interrupt_turn(
        self,
        turn_id: str,
        *,
        reason: str = "context_overflow",
        assistant_content: str = "",
    ) -> bool:
        """Mark one in-flight turn ``interrupted`` with an explicit reason.

        Used when a turn ends **without answering** (e.g. the context-budget gate
        cut the run short, GitHub #333): the row must not read ``completed`` —
        ``interrupt_reason`` carries the cause (``context_overflow``) with no
        schema change.  Idempotent: only a row still ``in_flight`` transitions
        (``WHERE status = 'in_flight'``); repeated calls / unknown ids return
        ``False``.  Keeps the incremental progress (tool trace / partial text)
        and clips the optional delivered text like :meth:`complete_turn` does.
        """
        with self._lock:
            record = self._active.pop(turn_id, None)
        if record is None:
            return False
        payload = self._progress_payload(record)
        return self._execute([
            (
                "UPDATE turn_journal SET status = 'interrupted', "
                "interrupt_reason = ?, assistant_content = ?, partial_content = ?, "
                "steer_text = ?, tool_trace = ?, tool_count = ?, model_turns = ?, "
                "updated_at = datetime('now','localtime'), "
                "ended_at = datetime('now','localtime') "
                "WHERE turn_id = ? AND status = 'in_flight'",
                (
                    str(reason or ""),
                    _clip(assistant_content, _MAX_ASSISTANT_CHARS),
                    payload["partial_content"]
                    or _clip(assistant_content, _MAX_PARTIAL_CHARS),
                    payload["steer_text"],
                    payload["tool_trace"],
                    payload["tool_count"],
                    payload["model_turns"],
                    turn_id,
                ),
            )
        ])

    def _mark_interrupted(
        self, turn_id: str, record: dict[str, Any], reason: str
    ) -> bool:
        payload = self._progress_payload(record)
        return self._execute([
            (
                "UPDATE turn_journal SET status = 'interrupted', "
                "interrupt_reason = ?, partial_content = ?, steer_text = ?, "
                "tool_trace = ?, tool_count = ?, model_turns = ?, "
                "updated_at = datetime('now','localtime'), "
                "ended_at = datetime('now','localtime') "
                "WHERE turn_id = ? AND status = 'in_flight'",
                (
                    reason,
                    payload["partial_content"],
                    payload["steer_text"],
                    payload["tool_trace"],
                    payload["tool_count"],
                    payload["model_turns"],
                    turn_id,
                ),
            )
        ])

    def flush_interrupted(self, reason: str = "sigterm") -> int:
        """Synchronously mark every active turn ``interrupted`` (shutdown path).

        Idempotent (``WHERE status = 'in_flight'``); returns the number of rows
        that transitioned.  Persistence errors are swallowed — exit must proceed.
        """
        with self._lock:
            items = list(self._active.items())
            self._active.clear()
        return sum(
            1 for turn_id, record in items
            if self._mark_interrupted(turn_id, record, reason)
        )

    def interrupt_session(self, session_id: str, reason: str = "error") -> int:
        """Mark active turns of *session_id* interrupted (abnormal pipeline exit)."""
        with self._lock:
            turn_ids = [
                tid for tid, record in self._active.items()
                if record.get("session_id") == session_id
            ]
            popped: list[tuple[str, dict[str, Any]]] = []
            for tid in turn_ids:
                record = self._active.pop(tid, None)
                if record is not None:
                    popped.append((tid, record))
        return sum(
            1 for turn_id, record in popped
            if self._mark_interrupted(turn_id, record, reason)
        )

    def reconcile_interrupted(
        self,
        *,
        reason: str = "process_restart",
        profiles: Iterable[str] | str | None = None,
        stale_after_s: float | None = None,
    ) -> int:
        """Startup self-heal: leftover ``in_flight`` rows ⇒ ``interrupted``.

        Scoped and age-bounded (GitHub #301):

        - Only rows whose ``profile_id`` is in this process's reconcile scope
          are touched.  An empty scope reconciles **nothing** (fail-closed) —
          there is deliberately no process-global sweep, because every gateway
          and the web runner share one ``runtime.db``.
        - Only rows whose ``updated_at`` is older than the conservative stale
          window (:data:`RECONCILE_STALE_WINDOW_S`) are leftovers; a row that
          was updated recently may belong to a live sibling process still
          waiting on a long tool.

        The 7-day retention prune of ``completed`` rows is unchanged (idempotent
        housekeeping; it never touches an active turn).
        """
        if not self.db_path:
            return 0
        scope = (
            self.reconcile_profiles
            if profiles is None
            else _normalize_profiles(profiles)
        )
        window = (
            self.reconcile_stale_after_s
            if stale_after_s is None
            else max(0.0, float(stale_after_s))
        )
        try:
            conn = self._connect()
            try:
                updated = 0
                if scope:
                    ordered = sorted(scope)
                    placeholders = ",".join("?" for _ in ordered)
                    cursor = conn.execute(
                        "UPDATE turn_journal SET status = 'interrupted', "
                        "interrupt_reason = ?, "
                        "updated_at = datetime('now','localtime'), "
                        "ended_at = COALESCE(ended_at, datetime('now','localtime')) "
                        "WHERE status = 'in_flight' "
                        f"AND profile_id IN ({placeholders}) "
                        "AND updated_at < datetime('now','localtime', ?)",
                        (reason, *ordered, f"-{int(window)} seconds"),
                    )
                    updated = int(cursor.rowcount or 0)
                else:
                    logger.warning(
                        "TurnJournal: reconcile skipped — no profile scope "
                        "(fail-closed; global sweep removed, GitHub #301)"
                    )
                conn.execute(
                    "DELETE FROM turn_journal WHERE status = 'completed' "
                    "AND ended_at IS NOT NULL AND ended_at < "
                    "datetime('now','localtime', ?)",
                    (f"-{COMPLETED_RETENTION_DAYS} days",),
                )
                conn.commit()
                return updated
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("TurnJournal: reconcile failed: %s", exc)
            return 0

    # ── read side (restart notice) ──────────────

    def latest_unsurfaced_interrupted(self, session_id: str) -> dict[str, Any] | None:
        """Most recent ``interrupted`` turn of *session_id* not yet surfaced."""
        if not self.db_path:
            return None
        try:
            conn = self._connect()
            conn.row_factory = sqlite3.Row
            try:
                row = conn.execute(
                    "SELECT * FROM turn_journal WHERE session_id = ? "
                    "AND status = 'interrupted' AND surfaced_at IS NULL "
                    "ORDER BY started_at DESC, rowid DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("TurnJournal: interrupted lookup failed: %s", exc)
            return None
        return dict(row) if row is not None else None

    def mark_surfaced(self, turn_id: str) -> None:
        """Mark an interrupted turn as surfaced to the model (one notice only)."""
        self._execute([
            (
                "UPDATE turn_journal SET surfaced_at = datetime('now','localtime') "
                "WHERE turn_id = ? AND status = 'interrupted' AND surfaced_at IS NULL",
                (turn_id,),
            )
        ])


class TurnRecorder:
    """Bound handle for the agent loop — ``ctx.turn_recorder``.

    Every method is a no-op on failure: journaling must never disturb a run.
    """

    __slots__ = ("_journal", "turn_id")

    def __init__(self, journal: TurnJournal, turn_id: str):
        self._journal = journal
        self.turn_id = turn_id

    def note_tool(self, tool_name: str, *, ok: bool = True, elapsed_ms: float = 0.0) -> None:
        try:
            self._journal.note_tool(self.turn_id, tool_name, ok=ok, elapsed_ms=elapsed_ms)
        except Exception:  # noqa: BLE001 - journaling is advisory
            pass

    def note_model_turn(self, *, turn: int = 0, partial_text: str = "") -> None:
        try:
            self._journal.note_model_turn(self.turn_id, turn=turn, partial_text=partial_text)
        except Exception:  # noqa: BLE001
            pass

    def note_steer(self, text: str) -> None:
        try:
            self._journal.note_steer(self.turn_id, text)
        except Exception:  # noqa: BLE001
            pass


def format_interrupted_notice(row: dict[str, Any]) -> str:
    """Render the restart notice for an interrupted turn (model-visible)."""
    if not row:
        return ""
    reason = str(row.get("interrupt_reason") or "unknown")
    started = str(row.get("started_at") or "")
    user_content = _clip(row.get("user_content") or "", 400)
    partial = _clip(row.get("partial_content") or "", 600)
    steer = _clip(row.get("steer_text") or "", 400)

    counts: dict[str, int] = {}
    try:
        trace = json.loads(row.get("tool_trace") or "[]")
    except (TypeError, ValueError):
        trace = []
    if isinstance(trace, list):
        for entry in trace:
            if isinstance(entry, dict) and entry.get("tool"):
                name = str(entry["tool"])
                counts[name] = counts.get(name, 0) + 1
    tool_summary = ", ".join(
        f"{name} ×{count}" for name, count in list(counts.items())[:20]
    )
    if not tool_summary and int(row.get("tool_count") or 0) > 0:
        tool_summary = f"{int(row['tool_count'])} call(s)"

    lines = [
        "## ⚠️ 上一轮被中断 · Previous turn was interrupted",
        f"本会话上一次回合没有正常完成（原因 reason={reason}，开始于 {started}）。",
        f"- 用户消息 · User message: {user_content}",
        f"- 已执行工具 · Tools executed: {tool_summary or '（无 none）'}",
        f"- 部分助手输出 · Partial assistant output: {partial or '（无 none）'}",
    ]
    if steer:
        lines.append(f"- 中途注入的用户补充 · Mid-turn user message: {steer}")
    lines.append(
        "⚠️ 这些工具调用的外部副作用可能已经发生。重试或继续之前，请先读回/核对当前状态，"
        "不要盲目重复不可幂等的操作。 · Those tool calls may already have had "
        "external side effects — verify what already happened (read back state) "
        "before retrying; do not blindly repeat non-idempotent actions."
    )
    return "\n".join(lines)
