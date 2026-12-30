"""牧笛会话义务状态的**持久读模型** —— 当前由谁欠下一步（GitHub #307）.

**真源**：`docs/design/flute-adapter.md` §3.11（本仓实现）。

一句话：**一行 = 一个会话当前由谁欠下一步**（不是消息日志）。

`flute_closure` 的 `_awaiting` / `_unclosed` / `_round_open` 都是模块级 dict（进程内）
—— `visible_surface()` 只读内存，进程重启即丢：「该会话还欠一条收尾 / 在等对端回话」
这件事重启后看不见。迁移 037 的 `flute_closure_outbox` 存的是**收尾声明**
（pending / delivered / abandoned），没有 open / awaiting_feedback 这两个义务状态 ——
不能直接当读面。

本模块提供：

  · **表自愈 DDL**（:data:`SURFACE_DDL`）—— 与 runtime 迁移
    ``migrations-runtime/039_flute_conversation_surface.sql`` **逐句一致**（由
    ``tests/test_flute_conversation_surface.py`` 守护）。
  · :class:`SurfaceStore` —— 写穿路径（``upsert`` / ``delete`` / ``query`` /
    ``hydrate``），**只从显式 ``profile_id`` + runtime ``db_path`` 构造**：不读全局
    默认路径、不猜 profile（多 profile 共用 ``runtime.db`` 时按 ``profile_id`` 隔离）。
  · :func:`read_surface` —— **只读**查询（``mode=ro``，不建表、不自愈），专供 CLI。

⚠️ 状态**不是消息日志**：`updated_at` 是最近一次状态迁移时间，**不是**精确的
``last_message_at``；这里也不存消息正文。状态只由 `flute_closure` 的现有写手更新
（写穿），本模块不新增第二套业务语义。

⚠️ 只读面**不建表**：表缺失（迁移 039 未应用）⇒ :class:`SurfaceUnavailable`，
由 CLI 给明确非零错误，**不静默当空**。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from typing import Any, Iterable, Optional
from urllib.parse import quote

#: 三种义务状态（**唯一一处**）· The three obligation states.
#:   · ``open``              —— 回合进行中（本方正在处理这一路）
#:   · ``unclosed``          —— 本方欠一条收尾（没声明 / 补投失败 / 启动中断）
#:   · ``awaiting_feedback`` —— 已发 ``feedback``，等对端 ``reply``
STATES: tuple[str, ...] = ("open", "unclosed", "awaiting_feedback")

#: runtime.db 表 DDL · Single source of truth (mirrored by migrations-runtime/039).
SURFACE_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS flute_conversation_surface (
        profile_id       TEXT NOT NULL DEFAULT '',
        peer_key         TEXT NOT NULL,
        conversation_id  TEXT NOT NULL DEFAULT '',
        target           TEXT NOT NULL DEFAULT '',
        state            TEXT NOT NULL CHECK (state IN ('open', 'unclosed', 'awaiting_feedback')),
        story_id         TEXT NOT NULL DEFAULT '',
        reason           TEXT NOT NULL DEFAULT '',
        turn_id          TEXT NOT NULL DEFAULT '',
        since            TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        PRIMARY KEY (profile_id, peer_key, conversation_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_flute_conversation_surface_state "
    "ON flute_conversation_surface(profile_id, state, updated_at)",
)

#: 读面选列（次序 = 输出字段次序，**不含**消息正文——本表本来也不存）· Read columns.
_SELECT_COLUMNS = (
    "peer_key, conversation_id, target, state, story_id, reason, turn_id, since, updated_at"
)


class SurfaceUnavailable(RuntimeError):
    """只读面读不到（表缺失 / 库不在 / 读失败）· The surface cannot be read.

    与「空结果」分开：空结果 = 没有欠着的会话（正常退 0）；本异常 = 读面本身不可用
    （CLI 非零退出并给原因，不静默当空）。
    """


def next_speaker(state: str) -> str:
    """该状态下**谁**欠下一步 · Who owes the next step.

    ``awaiting_feedback`` ⇒ ``peer``（等对端 reply）；``unclosed`` / ``open`` ⇒
    ``self``（本方欠收尾 / 本方正处理）。判不出（状态不在 :data:`STATES`）⇒ ``self``。
    """
    return "peer" if str(state or "") == "awaiting_feedback" else "self"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _view(row: Any) -> dict:
    """表行 → 只读面输出字段（**固定次序**，不泄露内部列）· Project one row."""
    state = str(row["state"] or "")
    return {
        "peer": str(row["peer_key"] or ""),
        "conversation_id": str(row["conversation_id"] or ""),
        "state": state,
        "next_speaker": next_speaker(state),
        "since": str(row["since"] or ""),
        "updated_at": str(row["updated_at"] or ""),
        "story_id": str(row["story_id"] or ""),
        "reason": str(row["reason"] or ""),
    }


class SurfaceStore:
    """会话义务状态的写穿仓库（``runtime.db`` · ``flute_conversation_surface``）.

    只接受**显式**的 ``profile_id`` 与 runtime ``db_path``（关键字参数，防写反）：
    不读全局默认路径 —— 多 profile 共用 ``runtime.db`` 时，读写的隔离键只有这一个。

    写穿语义（与 ``flute_closure`` 的内存状态同键同语义）：

      · 键 = ``(profile_id, peer_key, conversation_id)``；
      · :meth:`upsert` —— 同状态重复写**不重置** ``since``，状态迁移才重置；
        ``target`` / ``turn_id`` 缺省沿用旧值；``story_id`` / ``reason`` 属于**当前状态**
        （迁移时按新状态取值，不沿用旧状态的原因）；
      · :meth:`delete` —— 闭合 / 解除待答时删行（可按状态过滤）；
      · :meth:`hydrate` —— 启动回灌：残留 ``open`` 转 ``unclosed``
        （``reason='process-restart'``），其余原样返回；
      · :meth:`rows` —— 本 profile 的行，``updated_at`` 升序（最久的义务在前）。
    """

    def __init__(self, db_path: str, *, profile_id: str):
        self.profile_id = _clean(profile_id)
        self.db_path = os.path.expanduser(_clean(db_path))
        self._lock = threading.Lock()
        self.ensure_schema()

    # ── 连接 / 自愈 ──────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=2.0)
        conn.execute("PRAGMA busy_timeout=2000")
        conn.row_factory = sqlite3.Row
        return conn

    def ensure_schema(self) -> None:
        """幂等自愈（与迁移 039 同一份 DDL）· Self-heal the table."""
        if not self.db_path:
            raise sqlite3.OperationalError("surface store: db_path is empty")
        conn = self._connect()
        try:
            for statement in SURFACE_DDL:
                conn.execute(statement)
            conn.commit()
        finally:
            conn.close()

    # ── 读 ───────────────────────────────────────────────────────────
    def rows(self) -> list[dict]:
        """本 profile 的行（``updated_at`` 升序，同刻按写入序）· Rows for this profile."""
        conn = self._connect()
        try:
            found = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM flute_conversation_surface "
                "WHERE profile_id = ? ORDER BY updated_at ASC, rowid ASC",
                (self.profile_id,),
            ).fetchall()
        finally:
            conn.close()
        return [_view(row) for row in found]

    def get(self, *, peer_key: str, conversation_id: str = "") -> Optional[dict]:
        """单条查询（不存在 ⇒ ``None``；含原始列，供写穿合并用）."""
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM flute_conversation_surface "
                "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ?",
                (self.profile_id, _clean(peer_key), _clean(conversation_id)),
            ).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None

    # ── 写 ───────────────────────────────────────────────────────────
    def upsert(
        self,
        *,
        peer_key: str,
        conversation_id: str = "",
        state: str,
        target: str = "",
        story_id: str = "",
        reason: str = "",
        turn_id: str = "",
    ) -> None:
        """写入 / 覆盖一个会话的当前义务状态 · Upsert one conversation's obligation.

        Args:
            peer_key: 规范对端键（``flute_target.state_key`` 第一维）。
            conversation_id: 会话号（第二维；空串 = 按对端兜底槽）。
            state: :data:`STATES` 之一。
            target: 寻址用的原始目标（不参与键；空 ⇒ 沿用旧值 / 回落 ``peer_key``）。
            story_id: 脉络锚点（属于 ``awaiting_feedback`` 状态）。
            reason: 当前状态的原因（迁移时按新值取，不沿用旧状态的原因）。
            turn_id: 本次状态迁移所在回合（空 ⇒ 沿用旧值）。
        """
        peer = _clean(peer_key)
        if not peer:
            raise ValueError("surface upsert: peer_key 不能为空 · peer_key is required")
        conv = _clean(conversation_id)
        new_state = _clean(state)
        if new_state not in STATES:
            raise ValueError(
                f"surface upsert: `{new_state}` 不是合法状态（只有 {' / '.join(STATES)}）"
            )
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM flute_conversation_surface "
                    "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ?",
                    (self.profile_id, peer, conv),
                ).fetchone()
                old = dict(existing) if existing is not None else None
                same_state = old is not None and old["state"] == new_state
                conn.execute(
                    "INSERT INTO flute_conversation_surface ("
                    " profile_id, peer_key, conversation_id, target, state, story_id,"
                    " reason, turn_id, since, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?,"
                    " datetime('now','localtime'), datetime('now','localtime')) "
                    "ON CONFLICT(profile_id, peer_key, conversation_id) DO UPDATE SET "
                    " target = excluded.target, state = excluded.state,"
                    " story_id = excluded.story_id, reason = excluded.reason,"
                    " turn_id = excluded.turn_id,"
                    " since = CASE WHEN flute_conversation_surface.state = excluded.state"
                    " THEN flute_conversation_surface.since ELSE excluded.since END,"
                    " updated_at = excluded.updated_at",
                    (
                        self.profile_id,
                        peer,
                        conv,
                        _clean(target) or (old or {}).get("target") or peer,
                        new_state,
                        (_clean(story_id) or (old or {}).get("story_id", ""))
                        if same_state else _clean(story_id),
                        (_clean(reason) or (old or {}).get("reason", ""))
                        if same_state else _clean(reason),
                        _clean(turn_id) or (old or {}).get("turn_id", ""),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def delete(
        self,
        *,
        peer_key: str,
        conversation_id: str = "",
        all_conversations: bool = False,
        states: Optional[Iterable[str]] = None,
    ) -> int:
        """删除行（闭合 / 解除待答）· Delete rows for one conversation.

        Args:
            peer_key: 规范对端键。
            conversation_id: 会话号。
            all_conversations: ``True`` ⇒ 该对端**全部**会话一起删（会话未知时的旧行为：
                与 ``flute_closure`` 的按对端兜底同口径）。
            states: 只删这些状态的行（缺省 = 全部状态）。

        Returns:
            删除的行数。
        """
        peer = _clean(peer_key)
        if not peer:
            return 0
        where = ["profile_id = ?", "peer_key = ?"]
        params: list[Any] = [self.profile_id, peer]
        if not all_conversations:
            where.append("conversation_id = ?")
            params.append(_clean(conversation_id))
        wanted = [_clean(s) for s in (states or []) if _clean(s)]
        if wanted:
            where.append(f"state IN ({','.join('?' * len(wanted))})")
            params.extend(wanted)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM flute_conversation_surface WHERE " + " AND ".join(where),
                    tuple(params),
                )
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    # ── 启动回灌（库侧）──────────────────────────────────────────────
    def hydrate(self) -> dict:
        """启动回灌：残留 ``open`` 转 ``unclosed``（``process-restart``）· Hydrate rows.

        上一进程在回合进行中中断 ⇒ 行留 ``open``；读面不该永远显示「进行中」。
        转成 ``unclosed`` + ``reason='process-restart'``（``since`` / ``updated_at``
        置当前时刻），并把本 profile 的行按状态分组返回。

        Returns:
            ``{"awaiting": [...], "unclosed": [...], "restarted": [...]}`` —— 每项 =
            :func:`_view` 形状的只读面字段。
        """
        with self._lock:
            conn = self._connect()
            try:
                found = conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM flute_conversation_surface "
                    "WHERE profile_id = ? ORDER BY updated_at ASC, rowid ASC",
                    (self.profile_id,),
                ).fetchall()
                awaiting: list[dict] = []
                unclosed: list[dict] = []
                restarted: list[dict] = []
                for row in found:
                    view = _view(row)
                    if view["state"] == "open":
                        conn.execute(
                            "UPDATE flute_conversation_surface SET state = 'unclosed',"
                            " reason = 'process-restart',"
                            " since = datetime('now','localtime'),"
                            " updated_at = datetime('now','localtime') "
                            "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ? "
                            "AND state = 'open'",
                            (self.profile_id, view["peer"], view["conversation_id"]),
                        )
                        changed = conn.execute(
                            f"SELECT {_SELECT_COLUMNS} FROM flute_conversation_surface "
                            "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ?",
                            (self.profile_id, view["peer"], view["conversation_id"]),
                        ).fetchone()
                        if changed is not None:
                            view = _view(changed)
                        restarted.append(view)
                    if view["state"] == "awaiting_feedback":
                        awaiting.append(view)
                    elif view["state"] == "unclosed":
                        unclosed.append(view)
                conn.commit()
            finally:
                conn.close()
        return {"awaiting": awaiting, "unclosed": unclosed, "restarted": restarted}


def read_surface(profile_id: str, db_path: str) -> list[dict]:
    """**只读**查询本 profile 的会话义务状态（CLI 专用）· Read-only surface query.

    用 SQLite ``mode=ro`` 打开 ``runtime.db``：**不建表、不自愈、不写任何东西**。
    按 ``updated_at`` 升序（最久的义务在前）。

    Args:
        profile_id: 只返回这个 profile 的行（不提供跨 profile 聚合）。
        db_path: ``runtime.db`` 路径（唯一路径出口仍是 ``paths.get_runtime_db_path()``）。

    Returns:
        :func:`_view` 形状的列表（空列表 = 没有欠着的会话）。

    Raises:
        SurfaceUnavailable: 库不在 / 表缺失（迁移 039 未应用）/ 读失败 —— 明确非零，
            不静默当空。
    """
    path = os.path.expanduser(_clean(db_path))
    if not path:
        raise SurfaceUnavailable("runtime db 路径为空 · runtime db path is empty")
    if not os.path.exists(path):
        raise SurfaceUnavailable(f"runtime db 不存在 · runtime db not found: {path}")
    uri = f"file:{quote(path)}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        raise SurfaceUnavailable(
            f"无法只读打开 runtime db · cannot open runtime db read-only: {exc}"
        ) from exc
    try:
        conn.row_factory = sqlite3.Row
        present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("flute_conversation_surface",),
        ).fetchone()
        if present is None:
            raise SurfaceUnavailable(
                "表 flute_conversation_surface 缺失（迁移 039 未应用）· "
                "table flute_conversation_surface is missing (migration 039 not applied)"
            )
        found = conn.execute(
            f"SELECT {_SELECT_COLUMNS} FROM flute_conversation_surface "
            "WHERE profile_id = ? ORDER BY updated_at ASC, rowid ASC",
            (_clean(profile_id),),
        ).fetchall()
    except sqlite3.Error as exc:
        raise SurfaceUnavailable(
            f"读取 flute_conversation_surface 失败 · failed to read surface: {exc}"
        ) from exc
    finally:
        conn.close()
    return [_view(row) for row in found]
