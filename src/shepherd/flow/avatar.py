"""C1 · 分身号数标识与归属 · Avatar incarnation numbering & attribution.

依据 · Design:
  ``设计文档「本体身份与号数」``
  —— 附录 C（v2.3 补入 · 含 v2.3.1 订正）+ 决策记录 v2.2 ③/④
  ``设计文档「批处理规模拆分」`` §三（C → C1）

三件事（本模块只做这三件）· Scope (exactly three):
  ① **号数分配器** —— 唯一 · 单调递增 · 持久化 · 用完即弃（**不复用**）
  ② **归属标识** —— 每条分身记录可追溯 ``{本体 agent, 号数, Story, 起止时间}``
  ③ **名称生成** —— ``<本体名>·<N>号``（**本体名不带号**）

为什么号数必须唯一 · Why the number must be unique (附录 C.1 推论 2):
  1. **归属需要唯一** —— 记忆回流必须能指认「这条经验是哪一次分身产生的」
  2. **复用会在展示层再造身份混淆** —— 若号数复用，人类看到「本体A·1号」昨天
     与今天的发言，会误判成**同一个持续存在的个体**（决策记录 ③ 理由 2）

⚠️ 两件正交的事 · Two orthogonal things（附录 C.1 订正）:
  - **并发上限** 约束「同时最多几个在跑」→ **C2 / C3 的范围，本模块不做**
  - **号数** 约束「这一次分身叫什么」→ 本模块
  「**上限管并发，号数管标识。**」因此**号数会超过 3**（会出现 4 号、5 号……），
  **本模块不设号数上限。**

⚠️ 守界线（决策记录 ③ / ④）· Boundary:
  号数**不是人类可寻址的门牌号** —— 人类仍然只跟**本体**说话；号数只用于
  **本体内部与自己对话**与**只读展示**（展示时写「本体A · 2号」，而不是把
  「2号」当成一个独立个体看待）。

语义自洽 · Semantic alignment（附录 C.1 推论 4）:
  **本体永远无号，分身永远有号** —— 「有号」这件事本身就表示「这是一次性的」。

复用既有基础（不另起一套）· Reuse, don't reinvent:
  - 「**具现**」= ``session_id``（沿用 ``sessions.id`` 口径，见
    ``migrations/016_session_lineage.sql``）
  - 「**脉络**」= ``story_id``（沿用 flow story id 口径，同 ``story_session_bindings``）
  - 跨体系字段沿用 016 的 ``scope`` / ``flute_conv_id``
  - 本体**显示名**取自既有 ``profile_registry.name``（memory.db），不新建名字表
  - 落库位置沿用 B 类审批先例（``flow/phase_approval.py``）：**flow.db**，
    ``flow/db.py::ensure_schema()`` 幂等自愈（flow.db 表不走版本化迁移）

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import db as _flow_db

logger = logging.getLogger(__name__)

# ── 常量 · Constants ─────────────────────────────────────────────────

# 跨体系作用域（口径与 migrations/016 的 story_session_bindings.scope 一致）
SCOPE_INTERNAL = "internal"   # Shepherd 内部会话
SCOPE_FLUTE = "flute"         # 跨体系协作（经 flute conversation 关联）
VALID_SCOPES: tuple[str, ...] = (SCOPE_INTERNAL, SCOPE_FLUTE)

# 结束原因（C1 只区分「正常释放」与调用方自定义；后续 C2/C3 可扩展）
END_REASON_RELEASED = "released"

# 号数下界：**本体无号，分身从 1 号起**（不存在 0 号）
MIN_AVATAR_NUMBER = 1

# 分身名形态：``<本体名>·<N>号``（· = U+00B7，与设计文档逐字一致）
AVATAR_NAME_SEP = "\u00b7"          # ·
AVATAR_NAME_SUFFIX = "号"
_AVATAR_NAME_RE = re.compile(r"^(?P<host>.+?)\u00b7(?P<number>\d+)号$")

# 并发申请的最大重试次数：``BEGIN IMMEDIATE`` 已把并发串行化，
# 重试只是**唯一约束的兜底**（万一锁语义被绕过，靠 UNIQUE(agent, number) 拦下）。
_ALLOC_MAX_ATTEMPTS = 8


# ── 数据类 · Data class ──────────────────────────────────────────────

@dataclass
class AvatarIncarnation:
    """一次分身具现 · One avatar incarnation.

    字段对齐设计文档附录 C（① 号数分配器 + ② 归属标识）：
    ``{本体 agent, 号数, Story, 起止时间}``，另带**具现标识**（``session_id``）
    与跨体系字段（``scope`` / ``flute_conv_id`` —— 沿用 016 词汇）。

    ⚠️ 本对象只描述「**哪一次分身**」；并发额度 / 挂起 / 排队状态属 C2 / C3。
    """

    agent: str                    # 本体 agent（profile id）· host identity
    number: int                   # 号数 N（唯一 · 单调递增 · 用完即弃）
    record_id: int = 0            # 行号（同号数的历史留痕可查）
    story_id: str = ""            # 脉络 · Story
    session_id: str = ""          # 具现 · 会话（sessions.id 口径）
    scope: str = SCOPE_INTERNAL   # internal | flute（沿用 016 词汇）
    flute_conv_id: str = ""       # 跨体系协作时的 flute conversation id
    started_at: str = ""          # 起 · 本地时间字符串
    ended_at: str = ""            # 止 · 空 = 在用
    end_reason: str = ""          # 结束原因（空 = 未结束）

    # ── 状态判定 · State checks ──

    def is_open(self) -> bool:
        """是否仍在用（未释放）· Still open (not released)."""
        return not self.ended_at

    # ── ③ 名称生成 · Name generation ──

    @property
    def host(self) -> str:
        """本体名（**不带号**）· Host display name, resolved via ``profile_registry``."""
        return display_name(self.agent)

    @property
    def name(self) -> str:
        """分身名 ``<本体名>·<N>号`` · Avatar display name.

        本体名经 ``display_name()`` 解析（既有 ``profile_registry``，失败回退
        agent id）—— 因此同一条记录在展示层始终写作「本体A · 2号」，
        而**本体**始终是「本体A」。
        """
        return avatar_name(self.host, self.number)

    def to_dict(self) -> dict[str, Any]:
        """序列化（归属可查 / 只读展示 / 调试）· Serialize for query & read-only display."""
        return {
            "agent": self.agent,            # 本体 agent
            "number": self.number,          # 号数
            "name": self.name,              # 分身名 <本体名>·<N>号
            "host": self.host,              # 本体名（不带号）
            "record_id": self.record_id,
            "story_id": self.story_id,      # Story
            "session_id": self.session_id,
            "scope": self.scope,
            "flute_conv_id": self.flute_conv_id,
            "started_at": self.started_at,  # 起
            "ended_at": self.ended_at,      # 止（空 = 在用）
            "end_reason": self.end_reason,
            "open": self.is_open(),
        }


# ── ③ 名称生成 · Name generation ─────────────────────────────────────

def avatar_name(host: str, number: int) -> str:
    """生成分身名 ``<本体名>·<N>号`` · Build an avatar name.

    🔴 **本体名不带号**（附录 C.1 推论 4）：传入的本体名若**本身已是分身名**
    （形如 ``本体A·1号``），直接报错 —— 否则会生成 ``本体A·1号·2号``，
    把「一次性的分身」当成「本体」再套一层，语义立刻自相矛盾。

    Args:
        host: 本体名（如 ``本体A``）；**不得带号**
        number: 号数 N（≥ 1）

    Raises:
        ValueError: 本体名为空 / 本体名带号 / 号数 < 1
    """
    host = (host or "").strip()
    if not host:
        raise ValueError("host name is required (avatar name = '<host>\u00b7<N>号')")
    if is_avatar_name(host):
        raise ValueError(
            f"host name must carry NO number, got {host!r} "
            "(本体永远无号；分身名不能再作为本体名)"
        )
    if isinstance(number, bool) or not isinstance(number, int):
        raise ValueError(f"number must be an int, got {number!r}")
    if number < MIN_AVATAR_NUMBER:
        raise ValueError(
            f"number must be >= {MIN_AVATAR_NUMBER}, got {number!r} (本体无号，分身从 1 号起)"
        )
    return f"{host}{AVATAR_NAME_SEP}{number}{AVATAR_NAME_SUFFIX}"


def is_avatar_name(name: str) -> bool:
    """``name`` 是否**已是分身名**（``<本体名>·<N>号``）· Is this already an avatar name?"""
    return _AVATAR_NAME_RE.match((name or "").strip()) is not None


def host_of(name: str) -> str:
    """从分身名取回**本体名**（不带号）· Extract the host name from an avatar name.

    不是分身名 → 原样返回（本体名本来就无号，这是最常见的情形）。
    """
    name = (name or "").strip()
    m = _AVATAR_NAME_RE.match(name)
    return m.group("host") if m else name


def number_of(name: str) -> int:
    """从分身名取回号数 · Extract the avatar number.

    Raises:
        ValueError: ``name`` 不是分身名
    """
    m = _AVATAR_NAME_RE.match((name or "").strip())
    if m is None:
        raise ValueError(f"not an avatar name: {name!r} (expected '<host>\u00b7<N>号')")
    return int(m.group("number"))


def display_name(agent: str) -> str:
    """本体显示名 · Host display name（复用既有 ``profile_registry.name``）.

    解析顺序：``profile_registry.name`` → 回退 ``agent`` id。
    **永不抛错** —— 展示层不该因为查不到名字而失败（查不到就显示 id，
    这是「可发现的缺失」而不是「静默的错误值」）。
    """
    agent = (agent or "").strip()
    if not agent:
        return ""
    name = ""
    try:
        conn = sqlite3.connect(_memory_db_path(), timeout=5)
        try:
            row = conn.execute(
                "SELECT name FROM profile_registry WHERE id = ?", (agent,)
            ).fetchone()
        finally:
            conn.close()
        name = (row[0] or "").strip() if row else ""
    except sqlite3.Error as exc:  # 库不存在 / 表不存在 / 锁 → 回退 id
        logger.debug("display_name fallback to agent id (%s): %s", agent, exc)
    return name or agent


# ── 连接 · Connection ────────────────────────────────────────────────

def _now() -> str:
    """本地时间字符串（与 SQLite ``datetime('now','localtime')`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _memory_db_path() -> str:
    """共享/记忆库路径（延迟 import，测试可 monkeypatch paths/env）."""
    from ..paths import get_memory_db_path

    return get_memory_db_path()


def _connect() -> sqlite3.Connection:
    """打开 flow.db（运行时读 ``flow.db.DB_PATH`` → 测试 monkeypatch 即生效）.

    ``timeout`` = busy_timeout：并发写时**等待锁**而不是立刻报 ``database is locked``
    （与 ``cron/storage.py`` 同口径）。
    """
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db（含 ``avatar_incarnations``）就绪."""
    try:
        _flow_db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 失败不静默：调用方据此报错
        logger.warning("avatar: ensure_schema failed: %s", exc)


def _row_to_avatar(row: sqlite3.Row) -> AvatarIncarnation:
    keys = row.keys()

    def col(name: str, default: Any = "") -> Any:
        return row[name] if name in keys else default

    return AvatarIncarnation(
        agent=row["agent"],
        number=int(row["number"]),
        record_id=int(col("id", 0) or 0),
        story_id=col("story_id"),
        session_id=col("session_id"),
        scope=col("scope", SCOPE_INTERNAL) or SCOPE_INTERNAL,
        flute_conv_id=col("flute_conv_id"),
        started_at=col("started_at"),
        ended_at=col("ended_at") or "",
        end_reason=col("end_reason"),
    )


# ── ① 号数分配器 · Number allocator ──────────────────────────────────

def allocate(
    agent: str,
    *,
    story_id: str = "",
    session_id: str = "",
    scope: str = SCOPE_INTERNAL,
    flute_conv_id: str = "",
    started_at: str = "",
) -> AvatarIncarnation:
    """申请一个**新号数**并登记归属 · Allocate a new number and record attribution.

    语义（附录 C.1）· Semantics:
      - **唯一** —— 同一本体（agent）内不重号；``UNIQUE(agent, number)`` 是硬约束
      - **单调递增** —— 号数 = ``该本体历史最大号 + 1``，**只增不减**
      - **用完即弃（不复用）** —— 释放 1 号后再申请，拿到的是 **2 号**，不是 1 号；
        即使 1/2/3 都释放过，下一个仍是 **4 号**
      - **持久化** —— 落在 flow.db，进程重启后仍从历史最大号继续
      - **不设上限** —— 号数是实例标识（上限管并发，号数管标识）

    并发安全 · Concurrency:
      ``BEGIN IMMEDIATE``（写锁）让并发申请在 SQLite 层被**串行化**，
      因此「取最大号 → 插入」不是竞态；``UNIQUE(agent, number)`` 作为兜底，
      万一撞号则重取（重试上限 ``_ALLOC_MAX_ATTEMPTS``）。

    Args:
        agent: 本体 agent（profile id）· host identity
        story_id: 脉络 · Story（任务的身份在脉络上）
        session_id: 具现 · 会话 id（``sessions.id`` 口径）
        scope: ``internal`` | ``flute``（沿用 016 词汇）
        flute_conv_id: 跨体系协作时的 flute conversation id
        started_at: 起（默认取当前本地时间）

    Returns:
        AvatarIncarnation（``ended_at`` 为空 = 在用）

    Raises:
        ValueError: agent 为空 / scope 非法
        RuntimeError: 连续撞号超过重试上限（理论上不可达 —— fail loudly，不静默）
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required (号数按本体分配，本体不可匿名)")
    if scope not in VALID_SCOPES:
        raise ValueError(f"invalid scope: {scope!r} (valid: {VALID_SCOPES})")

    _ensure_schema()
    started = started_at or _now()
    story_id = (story_id or "").strip()
    session_id = (session_id or "").strip()
    flute_conv_id = (flute_conv_id or "").strip()

    last_exc: Exception | None = None
    for _attempt in range(_ALLOC_MAX_ATTEMPTS):
        conn = _connect()
        try:
            # 写锁：并发申请在 SQLite 层串行化（号数唯一不靠应用层时序）
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(number), 0) AS mx FROM avatar_incarnations WHERE agent = ?",
                (agent,),
            ).fetchone()
            number = int(row["mx"]) + 1
            cur = conn.execute(
                "INSERT INTO avatar_incarnations "
                "(agent, number, story_id, session_id, scope, flute_conv_id, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (agent, number, story_id, session_id, scope, flute_conv_id, started),
            )
            record_id = int(cur.lastrowid or 0)
            conn.commit()
        except sqlite3.IntegrityError as exc:
            # 唯一约束兜底：撞号 → 重取（不静默吞掉，最后一次失败会抛 RuntimeError）
            conn.rollback()
            last_exc = exc
            logger.warning("avatar: number collision for %s, retrying (%s)", agent, exc)
            continue
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        incarnation = AvatarIncarnation(
            agent=agent,
            number=number,
            record_id=record_id,
            story_id=story_id,
            session_id=session_id,
            scope=scope,
            flute_conv_id=flute_conv_id,
            started_at=started,
        )
        logger.info(
            "Avatar incarnated: %s (agent=%s number=%s story=%s session=%s)",
            incarnation.name, agent, number, story_id or "-", session_id or "-",
        )
        return incarnation

    raise RuntimeError(
        f"avatar number allocation failed after {_ALLOC_MAX_ATTEMPTS} attempts "
        f"for agent={agent!r} (last error: {last_exc})"
    )


def release(
    agent: str,
    number: int,
    *,
    reason: str = END_REASON_RELEASED,
    ended_at: str = "",
) -> AvatarIncarnation | None:
    """释放一个分身（记「止」）· Release an avatar (record the end time).

    **幂等**：已释放的记录**不覆盖**原结束时间与原因，返回 ``None``。
    **不影响号数序列**：释放**不会**回收号数 —— 下一个分身仍拿更大的号
    （这就是「用完即弃」的判据）。

    Returns:
        被本次释放的记录；记录不存在 / 已释放 → ``None``。
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required")
    _ensure_schema()

    ended = ended_at or _now()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE avatar_incarnations SET ended_at = ?, end_reason = ? "
            "WHERE agent = ? AND number = ? AND ended_at IS NULL",
            (ended, reason or END_REASON_RELEASED, agent, int(number)),
        )
        changed = cur.rowcount > 0
        row = conn.execute(
            "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
            (agent, int(number)),
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if row is None or not changed:
        return None
    incarnation = _row_to_avatar(row)
    logger.info(
        "Avatar released: %s (agent=%s number=%s reason=%s)",
        incarnation.name, agent, number, incarnation.end_reason,
    )
    return incarnation


def release_session(
    session_id: str,
    *,
    reason: str = END_REASON_RELEASED,
    ended_at: str = "",
) -> list[AvatarIncarnation]:
    """按**具现**（会话）释放 · Release by incarnation (session).

    一个会话可能承载多次登记（重入 / 跨 Story），因此返回列表。
    幂等：已释放的不再重复处理。
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return []
    _ensure_schema()

    ended = ended_at or _now()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        open_ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM avatar_incarnations "
                "WHERE session_id = ? AND ended_at IS NULL ORDER BY id",
                (session_id,),
            ).fetchall()
        ]
        if open_ids:
            marks = ",".join("?" * len(open_ids))
            conn.execute(
                f"UPDATE avatar_incarnations SET ended_at = ?, end_reason = ? "
                f"WHERE id IN ({marks})",
                (ended, reason or END_REASON_RELEASED, *open_ids),
            )
        rows = [
            r for r in conn.execute(
                f"SELECT * FROM avatar_incarnations WHERE id IN ({','.join('?' * len(open_ids))}) "
                f"ORDER BY id",
                tuple(open_ids),
            ).fetchall()
        ] if open_ids else []
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return [_row_to_avatar(r) for r in rows]


# ── ② 归属标识 · Attribution ─────────────────────────────────────────

def get(agent: str, number: int) -> AvatarIncarnation | None:
    """精确取一条分身记录（本体 + 号数）· Exact lookup by (agent, number)."""
    records = _select(
        "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
        ((agent or "").strip(), int(number)),
    )
    return records[0] if records else None


def lookup(number: int, *, agent: str = "") -> list[AvatarIncarnation]:
    """**给一个号数，查归属** · Attribution lookup by number.

    号数只在**本体内部**唯一（``本体A·1号`` 与 ``本体B·1号`` 可以并存），
    因此 ``agent`` 缺省时返回**全部匹配**（显式返回多条，而不是静默只给一条 ——
    「静默取第一条」正是本设计要消灭的那种错）。

    Returns:
        匹配的记录列表（每条含 本体 agent + Story + 起止时间）；无匹配 → 空列表。
    """
    if agent:
        return _select(
            "SELECT * FROM avatar_incarnations WHERE number = ? AND agent = ? "
            "ORDER BY agent, number, id",
            (int(number), agent.strip()),
        )
    return _select(
        "SELECT * FROM avatar_incarnations WHERE number = ? ORDER BY agent, number, id",
        (int(number),),
    )


def list_incarnations(
    agent: str = "",
    *,
    active_only: bool = False,
    limit: int = 0,
) -> list[AvatarIncarnation]:
    """列分身记录（可按本体过滤 / 只看在用）· List incarnations.

    ⚠️ ``active_only`` 只描述「**这条记录的起止时间**」是否已闭合；
    **并发额度与挂起语义是 C2 / C3 的事，本函数不判定额度**。
    """
    sql = "SELECT * FROM avatar_incarnations WHERE 1 = 1"
    params: list[Any] = []
    if agent:
        sql += " AND agent = ?"
        params.append(agent.strip())
    if active_only:
        sql += " AND ended_at IS NULL"
    sql += " ORDER BY agent, number, id"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return _select(sql, tuple(params))


def _select(sql: str, params: tuple) -> list[AvatarIncarnation]:
    _ensure_schema()
    conn = _connect()
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [_row_to_avatar(r) for r in rows]
