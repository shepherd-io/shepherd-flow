"""话题增量同步引擎 · Incremental topic (thread) history sync（runtime.db）.

为什么需要它
    群话题里**只有 @ 本 bot 的消息**会进入处理（准入判据见
    :mod:`shepherd.gateway.group_admission`）。智能体被 @ 时看见的上下文只有
    「之前被 @ 的几条」，话题里其他成员（以及自己）说过的**非 @ 消息**一条都看不见
    —— 回复必然缺前情。本模块在 lane 入口把话题历史**补进会话**，让上下文组装
    看到整个话题；已同步过的部分按游标增量补齐，不每轮拉全量。

两条口径（与 ``feishu_thread`` 客户端分工明确）
    1. **客户端只拉一页**（``page_token`` 入参、``has_more`` / ``next_page_token``
       出参）。「首次最多 4 页 / 增量最多 3 页」「命中 ``last_message_id`` 即停」
       是**本模块**的策略 —— 同步策略放客户端会让「拉到一半停」变成客户端的事，
       调用方再也说不清「这次到底拉全了没有」。
    2. **不做时间过滤**。``thread`` 容器不支持 ``start_time`` / ``end_time``
       （见 :mod:`shepherd.gateway.feishu_thread`）；增量边界只认消息 id 游标。

分页预算（写死在常量，测试与文档同一口径）
    ============  =========  ============  ==============================
    场景          最多页数    最多条数      停止条件
    ============  =========  ============  ==============================
    首次进话题    4 页       200 条        ``has_more`` 为空 / 页数用尽
    已有游标      3 页       150 条        命中 ``last_message_id`` 即停
    ============  =========  ============  ==============================

    **首次** 的判据是「没有状态行 **或** 状态行里没有 ``last_message_id``」
    （空话题也会写一条状态行，但它不构成边界 —— 空话题不能永远按增量跑）。

落库语义（``messages`` 表，会话历史）
    - 逐条写入 ``session_id`` 对应的会话：``role`` 按发言人类型给
      （``user`` / ``app`` ⇒ ``assistant``），``content`` = 客户端提取好的纯文本；
    - **带发言人**：``sender_id`` / ``sender_name`` / ``sender_type`` 一起落库，姓名
      优先用接口返回值，其次 :func:`load_member_names`（``chat_members_cache``），
      两处都没有就留空 —— **不猜名字**（猜错比空着更难发现）；
    - ``deleted=true`` 的消息存为 ``[撤回]``（内容已不可读，留一条时间线占位，
      而不是让时间线出现空洞）；
    - ``created_at`` 用**平台 create_time**（秒级，转本地时间串），不是入库时刻
      —— 上下文按 ``(created_at, id)`` 排序，回填的时间点必须是「当时说的」。

    🔴 **整批一次性提交**（消息 + 游标同一事务）：抓取阶段先把所有页收进内存，
    全部成功才落库并把游标推到最新。中途失败 ⇒ 一条都不写、游标不动
    （"失败只 warning，返回已落库部分" —— 这里的「已落库部分」是**上一次同步
    已经落库的历史**，不是半截本批：半截写入 + 游标前移会让中间段永久丢失，
    不回滚则下次重复插入 —— 两种都比如实报告失败更坏）。

去重与游标
    - 单次抓取内按 ``message_id`` 去重（飞书分页在消息被撤回/插入时可能重复返回）；
    - 跨次按 ``topic_sync_state.last_message_id``：倒序翻页，命中即停（不含该条，
      它已经落库）；游标取**本批最新一条**（含被 ``exclude_message_ids`` 排除的）。
    - ``exclude_message_ids`` 给「调用方随后会自己落库」的消息（如本轮正在处理的
      那条 @ 消息）：不重复写，但游标照常越过它。

失败语义（调用方永远不需要 try）
    - 拉取失败（权限 / 限流 / 网络 / 话题无效）⇒ 只 ``warning`` + 返回
      ``ok=False``（``error_kind`` = 客户端的分类），调用方拿库内已有历史继续；
    - 落库失败 ⇒ ``ok=False``、``error_kind='storage'``，同样不抛。
    - 参数错误（``topic_id`` / ``session_id`` 为空）⇒ ``ValueError``：这是编程错误，
      与「接口失败」不是一回事。

权限现实（不要在交付里吹能力）
    ``im:message.group_msg`` 属敏感权限，需应用管理员审批。**未获批时群历史调用
    必然 230027**，本模块会如实返回 ``ok=False / error_kind='permission'``。
    上线本模块 ≠ 群历史已可用；开关 ``gateway.topic_sync.enabled`` 默认 **关**。

Design: docs/design/topic-sync.md
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..paths import get_runtime_db_path
from .feishu_adapter import _to_epoch_seconds
from .feishu_thread import (
    DEFAULT_PAGE_SIZE as THREAD_PAGE_SIZE,
)
from .feishu_thread import (
    SORT_BY_CREATE_TIME_DESC,
    FeishuThreadClient,
    FeishuThreadError,
)

logger = logging.getLogger(__name__)

# ── 常量：分页预算 / 落库口径 ───────────────────────────────────────────────

#: 单页条数（与话题客户端同一上限 50；本模块不另立一个数字）。
PAGE_SIZE = THREAD_PAGE_SIZE

#: 首次进话题：最多 4 页 = 200 条（足够覆盖「被拉进一个正在讨论的话题」）。
FIRST_SYNC_MAX_PAGES = 4

#: 已有游标：最多 3 页 = 150 条（命中游标即停，正常只会拉 1 页）。
INCREMENTAL_MAX_PAGES = 3

#: 撤回消息的占位文本（内容已不可读，时间线不能出现空洞）。
RETRACTED_TEXT = "[撤回]"

#: 回填消息的来源通道（``messages.origin``）。
ORIGIN = "feishu"

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"

#: 飞书发言人类型里「非人类」的一类（``app`` = 机器人/应用，``bot`` = 兼容取值）。
_ASSISTANT_SENDER_TYPES = frozenset({"app", "bot"})

#: 连接忙等待（秒）—— runtime.db 与网关共用，写事务必须短暂。
CONNECT_TIMEOUT = 5.0

#: 失败分类：落库失败（客户端错误直接用 ``FeishuThreadError.kind``）。
ERROR_STORAGE = "storage"
ERROR_UNEXPECTED = "unexpected"

#: 配置键（开关默认**关**：群历史权限未获批前不接线也不误报）。
CONFIG_ENABLED = "gateway.topic_sync.enabled"
DEFAULT_ENABLED = False

#: 🔴 运行时自愈 DDL —— 与 ``migrations-runtime/031_topic_sync_state.sql``
#: **逐字一致**（去注释与空白后比较，测试守护）。runtime.db 不在启动时跑
#: MigrationRunner，写入路径必须自己把表补出来；迁移文件是可审阅契约与 repair 基线。
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS topic_sync_state (
    topic_id        TEXT PRIMARY KEY,
    chat_id         TEXT NOT NULL DEFAULT '',
    last_message_id TEXT NOT NULL DEFAULT '',
    last_sync_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    truncated       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_members_cache (
    chat_id    TEXT NOT NULL,
    open_id    TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (chat_id, open_id)
);
"""

#: 游标 upsert —— ``chat_id`` 为空时不覆盖已有的值（旧状态来自带群 id 的调用）。
_UPSERT_STATE_SQL = """
INSERT INTO topic_sync_state
    (topic_id, chat_id, last_message_id, last_sync_at, truncated)
VALUES (?, ?, ?, datetime('now','localtime'), ?)
ON CONFLICT(topic_id) DO UPDATE SET
    chat_id = COALESCE(NULLIF(excluded.chat_id, ''), topic_sync_state.chat_id),
    last_message_id = excluded.last_message_id,
    last_sync_at = excluded.last_sync_at,
    truncated = excluded.truncated
"""

#: 成员缓存 upsert：姓名没变就**不写**（no-op 不产生无谓的 updated_at 漂移）。
_UPSERT_MEMBER_SQL = """
INSERT INTO chat_members_cache (chat_id, open_id, name, updated_at)
VALUES (?, ?, ?, datetime('now','localtime'))
ON CONFLICT(chat_id, open_id) DO UPDATE SET
    name = excluded.name,
    updated_at = excluded.updated_at
WHERE chat_members_cache.name != excluded.name
"""


class _StorageError(Exception):
    """runtime.db 不可用 / 写入失败（内部异常，对外折成 ``ok=False``）。"""


# ── 数据结构 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TopicSyncState:
    """``topic_sync_state`` 的一行 · Persisted cursor of one topic."""

    topic_id: str
    chat_id: str = ""
    last_message_id: str = ""
    last_sync_at: str = ""
    truncated: bool = False


@dataclass(frozen=True)
class TopicSyncResult:
    """一次同步的结果 · Outcome of one sync run.

    Attributes:
        ok: 是否完整成功（拉取与落库都成功）。``False`` 时调用方用库内已有历史继续。
        messages: **本次新增并已落库**的消息（按 ``create_time`` 升序；被
            ``exclude_message_ids`` 排除的不在内）。
        fetched: 接口返回的原始条数（含重复与被排除的）。
        stored: 实际写入 ``messages`` 的条数。
        duplicates: 单次抓取里重复出现的 ``message_id`` 条数。
        excluded: 被 ``exclude_message_ids`` 跳过落库的条数。
        pages: **成功完成**的页数（失败时不含抛错的那次请求）。
        truncated: 是否**因页数预算用尽**而没拉全更早的消息（``True`` ⇒ 上下文里
            必须标注「更早消息未纳入」，不能假装完整）。
        first_sync: 本次是否按「首次进话题」预算跑（无游标）。
        error / error_kind: ``ok=False`` 时的原因与分类（``permission`` /
            ``rate_limited`` / ``invalid_thread`` / ``network`` / ``api_error`` /
            ``storage`` / ``unexpected``）。
    """

    topic_id: str
    session_id: str
    chat_id: str = ""
    messages: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    fetched: int = 0
    stored: int = 0
    duplicates: int = 0
    excluded: int = 0
    pages: int = 0
    truncated: bool = False
    first_sync: bool = False
    ok: bool = True
    error: str = ""
    error_kind: str = ""

    def __len__(self) -> int:
        """本次新增条数（当列表用）。"""
        return len(self.messages)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.messages)

    def as_list(self) -> list[dict[str, Any]]:
        """裸列表副本（**不共享内部 tuple**）。"""
        return list(self.messages)


# ── 连接 / schema ───────────────────────────────────────────────────────────


def _runtime_db_path() -> str:
    """运行时库路径（``SHEPHERD_RUNTIME_DB_PATH`` 可覆盖）· Runtime DB path.

    名字带下划线：公开助手的 ``db_path`` **参数**要能覆盖它 —— 同名函数会在
    每个函数体里被参数遮蔽，那种「明明调了却没生效」最难查。
    """
    return get_runtime_db_path()


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=CONNECT_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(CONNECT_TIMEOUT * 1000)}")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表（写入路径调用；读路径不创建任何东西）."""
    conn.executescript(SCHEMA_SQL)


def ensure_schema(path: str | None = None) -> None:
    """给运维 / 部署脚本显式建表（幂等）· Idempotent schema bootstrap.

    生产写入路径本来就会自愈；这个入口给 doctor / 部署脚本一条不写业务数据的
    建表通道。``path`` 省略 ⇒ :func:`db_path`。
    """
    target = os.path.expanduser(path) if path else _runtime_db_path()
    conn = sqlite3.connect(target, timeout=CONNECT_TIMEOUT)
    try:
        _ensure_schema(conn)
        conn.commit()
    finally:
        conn.close()


def _ensure_message_columns(conn: sqlite3.Connection) -> None:
    """补齐 ``messages`` 的发言人 / 来源列（老库自愈，与迁移 030 同形）.

    ``messages`` 属 ``SessionManager`` 的表；这里不建表，只按列存在性幂等补列
    —— 极老库 / 外部工具恢复的库缺列时，回填不该因为「少一列」整批失败。
    """
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(messages)")}
    for name, ddl in (
        ("origin", "TEXT NOT NULL DEFAULT ''"),
        ("sender_id", "TEXT NOT NULL DEFAULT ''"),
        ("sender_name", "TEXT NOT NULL DEFAULT ''"),
        ("sender_type", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {ddl}")


# ── 游标读 · State read ─────────────────────────────────────────────────────


def get_state(topic_id: str, *, db_path: str | None = None) -> TopicSyncState | None:
    """读话题同步游标；没有状态行 / 表不存在 / 库打不开 ⇒ ``None``（**不抛**）.

    调用方（lane 入口）每条 @ 消息都会问一次，读失败抛异常等于「一个坏库打死整群
    消息」；「没有同步过」是正常状态，不是故障。
    """
    tid = str(topic_id or "").strip()
    if not tid:
        return None
    path = os.path.expanduser(db_path) if db_path else _runtime_db_path()
    if not os.path.exists(path):
        return None
    try:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT topic_id, chat_id, last_message_id, last_sync_at, truncated "
                "FROM topic_sync_state WHERE topic_id = ?",
                (tid,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        # 表还没建 = 这个库第一次同步（正常状态），不是「读失败」
        if "no such table" in str(exc).lower():
            logger.debug("topic_sync: 游标表尚未建立（topic=%s）", tid)
        else:
            logger.warning("topic_sync: 读游标失败（topic=%s）：%s", tid, exc)
        return None
    except sqlite3.Error as exc:
        logger.warning("topic_sync: 读游标失败（topic=%s）：%s", tid, exc)
        return None
    except Exception as exc:  # noqa: BLE001 - 读路径绝不因意外异常炸掉调用方
        logger.warning("topic_sync: 读游标崩溃（topic=%s）：%s", tid, exc)
        return None
    if row is None:
        return None
    return TopicSyncState(
        topic_id=str(row["topic_id"] or ""),
        chat_id=str(row["chat_id"] or ""),
        last_message_id=str(row["last_message_id"] or ""),
        last_sync_at=str(row["last_sync_at"] or ""),
        truncated=bool(row["truncated"]),
    )


# ── 成员姓名缓存 · Member name cache ────────────────────────────────────────


def _member_path(db_path: str | None) -> str:
    return os.path.expanduser(db_path) if db_path else _runtime_db_path()


def upsert_members(
    chat_id: str,
    members: Mapping[str, str] | Iterable[tuple[str, str]],
    *,
    db_path: str | None = None,
) -> int:
    """写入 / 更新群成员姓名缓存（**失败只 warning**，返回实际变更行数）.

    Args:
        chat_id: 群 id；空 ⇒ 什么都不做（缓存按群隔离）。
        members: ``{open_id: name}`` 或 ``[(open_id, name), ...]``。
            任一侧为空串的项被跳过（空 id 写进去只会污染缓存）。
        db_path: 库路径覆盖（测试用）。

    Returns:
        **真正写入 / 改名**的行数（姓名没变的重复写入计 0 —— no-op 不该让
        ``updated_at`` 跟着漂移）。
    """
    cid = str(chat_id or "").strip()
    if not cid:
        return 0
    items = members.items() if isinstance(members, Mapping) else members
    pairs = [
        (str(open_id or "").strip(), str(name or "").strip())
        for open_id, name in items
    ]
    pairs = [(open_id, name) for open_id, name in pairs if open_id and name]
    if not pairs:
        return 0
    path = _member_path(db_path)
    if not os.path.exists(path):
        return 0
    written = 0
    try:
        conn = _connect(path)
        try:
            _ensure_schema(conn)
            for open_id, name in pairs:
                cur = conn.execute(_UPSERT_MEMBER_SQL, (cid, open_id, name))
                if cur.rowcount and cur.rowcount > 0:
                    written += int(cur.rowcount)
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("topic_sync: 写成员缓存失败（chat=%s）：%s", cid, exc)
        return 0
    except Exception as exc:  # noqa: BLE001 - 缓存是加速层，绝不阻断同步
        logger.warning("topic_sync: 写成员缓存崩溃（chat=%s）：%s", cid, exc)
        return 0
    return written


def load_member_names(
    chat_id: str,
    open_ids: Iterable[str],
    *,
    db_path: str | None = None,
) -> dict[str, str]:
    """批量读群成员姓名（未缓存 / 库错误 ⇒ 缺项，**不抛**）."""
    cid = str(chat_id or "").strip()
    ids = [str(x or "").strip() for x in open_ids]
    ids = [x for x in ids if x]
    if not cid or not ids:
        return {}
    path = _member_path(db_path)
    if not os.path.exists(path):
        return {}
    placeholders = ",".join("?" for _ in ids)
    try:
        conn = _connect(path)
        try:
            rows = conn.execute(
                "SELECT open_id, name FROM chat_members_cache "
                f"WHERE chat_id = ? AND open_id IN ({placeholders})",
                (cid, *ids),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            logger.debug("topic_sync: 成员缓存表尚未建立（chat=%s）", cid)
        else:
            logger.warning("topic_sync: 读成员缓存失败（chat=%s）：%s", cid, exc)
        return {}
    except sqlite3.Error as exc:
        logger.warning("topic_sync: 读成员缓存失败（chat=%s）：%s", cid, exc)
        return {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("topic_sync: 读成员缓存崩溃（chat=%s）：%s", cid, exc)
        return {}
    return {
        str(row["open_id"]): str(row["name"] or "")
        for row in rows
        if str(row["name"] or "")
    }


def get_member_name(chat_id: str, open_id: str, *, db_path: str | None = None) -> str:
    """单个成员姓名（未缓存 ⇒ 空串）."""
    return load_member_names(chat_id, [open_id], db_path=db_path).get(
        str(open_id or "").strip(), ""
    )


# ── 开关 ────────────────────────────────────────────────────────────────────


def enabled(agent: str = "") -> bool:
    """话题同步是否启用 · Is topic sync enabled?（关 = 回到接线前）

    🔴 键未声明（当前版本的实例配置还没登记）或读取失败 ⇒ **按「关」处理**：
    群历史权限还没获批时，宁可不同步，也不要每轮打一条 230027 告警假装在工作。
    """
    try:
        from ..config_loader import load_feature_flag

        return bool(load_feature_flag(CONFIG_ENABLED, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮入站
        logger.debug(
            "topic_sync 开关读取失败（%s agent=%s）⇒ 按默认「关」处理：%s",
            CONFIG_ENABLED,
            agent or "-",
            exc,
        )
        return DEFAULT_ENABLED


# ── 抓取 · Fetch（客户端只拉一页，策略在这里）───────────────────────────────


async def _refresh_members(
    client: Any, chat_id: str, *, db_path: str | None = None
) -> dict[str, str]:
    """缺名时刷一次群成员并沉淀缓存；失败只 warning（不影响主同步）.

    只在「本批有发言人姓名缺失」时调用；客户端没有 ``list_chat_members``
    （测试 fake / 老客户端）⇒ 直接返回空，绝不报错。
    """
    fn = getattr(client, "list_chat_members", None)
    if not callable(fn):
        return {}
    try:
        members = await fn(chat_id)
    except Exception as exc:  # noqa: BLE001 - 姓名是加速层，失败不阻断
        logger.warning("群成员姓名刷新失败（chat=%s）：%s", chat_id, exc)
        return {}
    learned: dict[str, str] = {}
    for item in members or []:
        if not isinstance(item, dict):
            continue
        open_id = str(item.get("open_id") or "").strip()
        name = str(item.get("name") or "").strip()
        if open_id and name:
            learned[open_id] = name
    if learned:
        try:
            upsert_members(chat_id, learned, db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("群成员姓名写缓存失败（chat=%s）：%s", chat_id, exc)
    return learned


async def _fetch_pages(
    client: Any,
    topic_id: str,
    *,
    stop_id: str,
    page_size: int,
    max_pages: int,
    stats: dict[str, int],
) -> tuple[list[dict[str, Any]], bool, bool]:
    """倒序翻页抓取，返回 ``(chunks, stop_hit, truncated)``.

    ``chunks`` 是**新 → 旧**（与接口排序一致）；落库前由调用方反转为正序。
    只在这里决定「拉几页 / 停在哪」——客户端不知道策略。

    ``stats`` 原地累计 ``pages`` / ``fetched`` / ``duplicates``：中途抛错时调用方
    仍能报告「失败前拉了几页」，而不是一个全 0 的结果（排障第一手证据）。
    """
    chunks: list[dict[str, Any]] = []
    seen: set[str] = set()
    stop_hit = False
    last_has_more = False
    last_items = 0
    token: str | None = None

    while stats["pages"] < max_pages:
        page = await client.list_thread_messages(
            topic_id,
            page_size=page_size,
            sort=SORT_BY_CREATE_TIME_DESC,
            page_token=token,
        )
        stats["pages"] += 1
        items = [item for item in page if isinstance(item, dict)]
        last_items = len(items)
        stats["fetched"] += last_items
        for item in items:
            mid = str(item.get("message_id") or "")
            if not mid:
                # 没有 message_id 就无法去重、也无法当游标 —— 不落库（不猜）。
                continue
            if stop_id and mid == stop_id:
                # 命中游标：本条及之后（更旧）都已经落过库，不再往下翻。
                stop_hit = True
                break
            if mid in seen:
                stats["duplicates"] += 1
                continue
            seen.add(mid)
            chunks.append(item)
        last_has_more = bool(getattr(page, "has_more", False))
        next_token = str(getattr(page, "next_page_token", "") or "")
        if stop_hit or not last_has_more or not next_token or last_items == 0:
            break
        token = next_token

    truncated = (
        (not stop_hit)
        and last_has_more
        and (stats["pages"] >= max_pages or last_items == 0)
    )
    return chunks, stop_hit, truncated


# ── 落库 · Persist ──────────────────────────────────────────────────────────


def _created_at(create_time: int) -> str:
    """平台 ``create_time``（秒）⇒ 本地时间串（取不到 ⇒ 当前时刻，不留 NULL）."""
    ts = int(create_time or 0)
    if ts <= 0:
        ts = int(time.time())
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _persist(
    path: str,
    *,
    session_id: str,
    rows: list[dict[str, Any]],
    topic_id: str,
    chat_id: str,
    last_message_id: str,
    truncated: bool,
    names_map: dict[str, str] | None = None,
) -> int:
    """消息 + 游标**同一事务**落库 · Persist messages and cursor atomically.

    抓取已经全部成功才会走到这里；任何一步失败都回滚 —— 半截写入 + 游标前移
    会让中间段永久丢失。
    """
    if not os.path.exists(path):
        raise _StorageError(f"runtime.db 不存在：{path}")
    conn = _connect(path)
    try:
        _ensure_schema(conn)
        try:
            conn.execute("SELECT 1 FROM messages LIMIT 1")
        except sqlite3.Error as exc:
            raise _StorageError(f"messages 表不可用（{path}）：{exc}") from exc
        _ensure_message_columns(conn)

        row = conn.execute(
            "SELECT COALESCE(MAX(turn_number), 0) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        turn = int(row[0] or 0)
        for item in rows:
            turn += 1
            conn.execute(
                "INSERT INTO messages "
                "(session_id, role, content, turn_number, origin, "
                " sender_id, sender_name, sender_type, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    item["role"],
                    item["content"],
                    turn,
                    ORIGIN,
                    item["sender_id"],
                    item["sender_name"],
                    item["sender_type"],
                    _created_at(item["create_time"]),
                ),
            )
        if rows:
            conn.execute(
                "UPDATE sessions SET updated_at = datetime('now','localtime'), "
                "message_count = message_count + ? WHERE id = ?",
                (len(rows), session_id),
            )
        # 已有行补名：本会话里同发言人、名字还空的，用刚学到的缓存补上（不覆盖）。
        for oid, nm in (names_map or {}).items():
            if oid and nm:
                conn.execute(
                    "UPDATE messages SET sender_name = ? "
                    "WHERE session_id = ? AND sender_id = ? "
                    "AND COALESCE(sender_name, '') = ''",
                    (nm, session_id, oid),
                )
        conn.execute(
            _UPSERT_STATE_SQL,
            (topic_id, chat_id, last_message_id, 1 if truncated else 0),
        )
        conn.commit()
    except _StorageError:
        conn.rollback()
        raise
    except sqlite3.Error as exc:
        conn.rollback()
        raise _StorageError(f"写 runtime.db 失败：{exc}") from exc
    finally:
        conn.close()
    return len(rows)


# ── 主入口 · Sync ───────────────────────────────────────────────────────────


def _sender_of(item: dict[str, Any]) -> tuple[str, str, str]:
    """``(sender_id, sender_name_from_api, sender_type)``（缺项 ⇒ 空串）."""
    sender = item.get("sender") or {}
    if not isinstance(sender, dict):
        sender = {}
    return (
        str(sender.get("id") or "").strip(),
        str(sender.get("name") or "").strip(),
        str(sender.get("sender_type") or "").strip(),
    )


async def sync_topic(
    topic_id: str,
    *,
    session_id: str,
    chat_id: str = "",
    thread_id: str = "",
    client: Any = None,
    app_id: str = "",
    app_secret: str = "",
    profile: str = "",
    self_app_id: str = "",
    db_path: str | None = None,
    page_size: int = PAGE_SIZE,
    first_sync_max_pages: int = FIRST_SYNC_MAX_PAGES,
    incremental_max_pages: int = INCREMENTAL_MAX_PAGES,
    exclude_message_ids: Iterable[str] = (),
) -> TopicSyncResult:
    """把话题里尚未落库的消息补进会话（首次 200 / 增量 150）· Sync a topic.

    Args:
        topic_id: 会话侧的话题键（可能是 thread 根消息 id ``om_…``；**不保证**
            是接口要的 ``omt_…``）。状态表按它存。
        session_id: 落库目标会话（``profile × project × topic`` 解析出来的那个）。
        chat_id: 群 id；给定时顺便维护 ``chat_members_cache``。
        thread_id: 接口侧的 thread 句柄（``omt_…``）。为空 ⇒ 退回 ``topic_id``
            （只有调用方确认 ``topic_id`` 本身就是 ``omt_…`` 时才可省略）。
        client: 注入点 —— 需要 ``async list_thread_messages(...)`` 的对象；
            省略 ⇒ 新建 :class:`FeishuThreadClient`（测试一律注入 fake）。
        app_id / app_secret: 省略 ``client`` 时给客户端的凭据；为空 ⇒ 走
            ``resolve_feishu_credentials``（env / JSON）。
        profile: 省略 ``client`` 时按该 Profile 声明的环境变量名解析凭据
            （如 ``TUNAN_FEISHU_APP_ID``）；空 ⇒ 通用名，仅适合单 App 脚本。
        self_app_id: 本智能体的 App ID。**自身发出的消息一律不回填** —— 管线
            已经把每条出站写进会话，再回填一遍就是上下文里的重复。空 ⇒ 用
            ``app_id`` / 客户端的 ``app_id``；仍为空则不做这层过滤（脚本调用）。
        db_path: runtime.db 路径覆盖（测试用）。
        page_size: 单页条数（客户端夹到 1..50）。
        first_sync_max_pages / incremental_max_pages: 页数预算（默认 4 / 3）。
        exclude_message_ids: 不落库的消息 id（调用方稍后会自己落库，如本轮 @ 消息）。
            游标**照常越过**它 —— 排除不等于没看见。

    Returns:
        :class:`TopicSyncResult` —— ``ok=False`` 时不抛异常，调用方用库内历史继续。

    Raises:
        ValueError: ``topic_id`` / ``session_id`` 为空（编程错误，不是接口失败）。
    """
    tid = str(topic_id or "").strip()
    sid = str(session_id or "").strip()
    if not tid:
        raise ValueError("topic_sync: topic_id 不能为空（话题回填必须给出会话话题键）")
    if not sid:
        raise ValueError("topic_sync: session_id 不能为空（回填必须有落库的会话）")
    fetch_id = str(thread_id or "").strip() or tid
    cid = str(chat_id or "").strip()
    path = _member_path(db_path)
    excluded = {
        str(mid or "").strip()
        for mid in exclude_message_ids
        if str(mid or "").strip()
    }

    state = get_state(tid, db_path=path)
    stop_id = str(state.last_message_id) if state is not None else ""
    first_sync = not stop_id
    max_pages = max(1, int(first_sync_max_pages if first_sync else incremental_max_pages))

    thread_client = client if client is not None else FeishuThreadClient(
        app_id=app_id, app_secret=app_secret, profile=profile
    )
    self_id = str(
        self_app_id or app_id or getattr(thread_client, "app_id", "") or ""
    ).strip()
    stats = {"pages": 0, "fetched": 0, "duplicates": 0}
    try:
        chunks, _stop_hit, truncated = await _fetch_pages(
            thread_client,
            fetch_id,
            stop_id=stop_id,
            page_size=page_size,
            max_pages=max_pages,
            stats=stats,
        )
    except FeishuThreadError as exc:
        logger.warning(
            "话题同步失败（topic=%s session=%s kind=%s pages=%d）：%s",
            tid,
            sid,
            exc.kind,
            stats["pages"],
            exc,
        )
        return TopicSyncResult(
            topic_id=tid,
            session_id=sid,
            chat_id=cid,
            fetched=stats["fetched"],
            duplicates=stats["duplicates"],
            pages=stats["pages"],
            first_sync=first_sync,
            ok=False,
            error=str(exc),
            error_kind=exc.kind,
        )
    except Exception as exc:  # noqa: BLE001 - 同步是旁路，绝不打断入站
        logger.warning(
            "话题同步意外失败（topic=%s session=%s pages=%d）：%s: %s",
            tid,
            sid,
            stats["pages"],
            type(exc).__name__,
            exc,
        )
        return TopicSyncResult(
            topic_id=tid,
            session_id=sid,
            chat_id=cid,
            fetched=stats["fetched"],
            duplicates=stats["duplicates"],
            pages=stats["pages"],
            first_sync=first_sync,
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            error_kind=ERROR_UNEXPECTED,
        )

    fetched = stats["fetched"]
    duplicates = stats["duplicates"]
    pages = stats["pages"]

    # 发言人姓名：接口返回值 > chat_members_cache > 空串（不猜）
    sender_ids = {_sender_of(item)[0] for item in chunks}
    names = load_member_names(cid, sender_ids, db_path=path) if cid else {}
    learned: dict[str, str] = {}
    for item in chunks:
        open_id, api_name, _sender_type = _sender_of(item)
        if open_id and api_name:
            learned[open_id] = api_name
    # 接口消息体通常不带姓名 ⇒ 缺名时主动刷一次群成员（有缓存就不刷）。
    missing = {
        open_id for open_id in sender_ids
        if open_id and open_id not in names and open_id not in learned
    }
    if cid and missing:
        refreshed = await _refresh_members(thread_client, cid, db_path=path)
        if refreshed:
            names.update(refreshed)
            learned.update(refreshed)
    if cid and learned:
        # 顺手把接口给的姓名沉淀进缓存（失败只 warning；缓存是加速层）
        upsert_members(cid, learned, db_path=path)
    names.update(learned)

    rows: list[dict[str, Any]] = []
    skipped = 0
    for item in reversed(chunks):
        mid = str(item.get("message_id") or "")
        if mid in excluded:
            skipped += 1
            continue
        open_id, api_name, sender_type = _sender_of(item)
        # 自身出站不回填：管线已写过一遍，再写就是重复（见 ``self_app_id``）。
        if self_id and open_id == self_id and sender_type in _ASSISTANT_SENDER_TYPES:
            skipped += 1
            continue
        deleted = bool(item.get("deleted"))
        rows.append(
            {
                "message_id": mid,
                "role": ROLE_ASSISTANT if sender_type in _ASSISTANT_SENDER_TYPES else ROLE_USER,
                "content": RETRACTED_TEXT if deleted else str(item.get("text") or ""),
                "sender_id": open_id,
                "sender_name": api_name or names.get(open_id, ""),
                "sender_type": sender_type,
                "create_time": _to_epoch_seconds(item.get("create_time")),
                "deleted": deleted,
            }
        )

    # 游标 = 本批最新一条（含被排除的）；没有新消息 ⇒ 保持原游标。
    last_message_id = (
        str(chunks[0].get("message_id") or "") if chunks else stop_id
    )

    try:
        stored = _persist(
            path,
            session_id=sid,
            rows=rows,
            topic_id=tid,
            chat_id=cid,
            last_message_id=last_message_id,
            truncated=truncated,
            names_map=learned,
        )
    except _StorageError as exc:
        logger.warning(
            "话题同步落库失败（topic=%s session=%s）：%s", tid, sid, exc
        )
        return TopicSyncResult(
            topic_id=tid,
            session_id=sid,
            chat_id=cid,
            fetched=fetched,
            duplicates=duplicates,
            excluded=skipped,
            pages=pages,
            truncated=truncated,
            first_sync=first_sync,
            ok=False,
            error=str(exc),
            error_kind=ERROR_STORAGE,
        )

    if truncated:
        logger.info(
            "话题同步达页数上限（topic=%s 页=%d 新增=%d）：更早消息未纳入，游标=%s",
            tid,
            pages,
            stored,
            last_message_id,
        )
    return TopicSyncResult(
        topic_id=tid,
        session_id=sid,
        chat_id=cid,
        messages=tuple(rows),
        fetched=fetched,
        stored=stored,
        duplicates=duplicates,
        excluded=skipped,
        pages=pages,
        truncated=truncated,
        first_sync=first_sync,
        ok=True,
    )


__all__ = [
    "CONFIG_ENABLED",
    "DEFAULT_ENABLED",
    "ERROR_STORAGE",
    "ERROR_UNEXPECTED",
    "FIRST_SYNC_MAX_PAGES",
    "INCREMENTAL_MAX_PAGES",
    "ORIGIN",
    "PAGE_SIZE",
    "RETRACTED_TEXT",
    "ROLE_ASSISTANT",
    "ROLE_USER",
    "SCHEMA_SQL",
    "TopicSyncResult",
    "TopicSyncState",
    "enabled",
    "ensure_schema",
    "get_member_name",
    "get_state",
    "load_member_names",
    "sync_topic",
    "upsert_members",
]
