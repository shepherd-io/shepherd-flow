"""session_search — 跨 profile 只读会话检索 · Read-only cross-profile session search.

设计 · Design: docs/design/session-and-memory.md §2.6

「定时巡检型」成员要周期性回看自己（或指定范围）的历史会话做归纳，此前没有读通道
（``session_search`` 在 ``src/`` 下零命中）。本工具补的就是这一条。

## 形状：关键词检索，不是 SQL 通道

与 ``db_query`` 的分工（``docs/design/tool-system.md`` §2.2 的工具纪律）：

- ``db_query`` —— 白名单库 + 任意只读 SQL（通用勘探）
- ``session_search`` —— **只查会话**：参数只有关键词 / 范围 / 时间 / 角色，
  **不接受 SQL 文本**，也不接受库路径（库路径走 ``paths.get_runtime_db_path()``
  这一条统一出口）。查询语句由本模块**自己拼**，全部走占位符绑定。

⇒ 「写操作 / 多语句」在这里不是「被关键字拦截」，而是**根本没有落点**；
  仍复用 ``db_query.validate_sql`` 的判定思路对**输入文本**做一次闸门
  （首词是 SQL 语句词、或出现未闭合引号外的 ``;`` ⇒ 拒绝），避免这条工具
  被当成 SQL 面来用。

## 可见范围：默认最小

``profile`` 缺省 = **调用者自己**。要查别人，那个 profile 必须出现在**调用者**
Profile 配置的 ``capabilities.session_search_allow`` 名单里（缺省 ``[]`` ⇒ 只能查
自己）。名单由装配处读入并闭包持有（``core/loop.py::_register_session_search``），
**不是**工具参数 —— 模型改不了自己的可见范围。

🔴 强制 ``sessions.profile_id`` 过滤走 ``JOIN sessions``（不是只按
   ``messages.content LIKE`` 扫全表）：漏掉这一层就是跨 profile 泄露。

## 两个维度：消息（缺省）与会话列表（``mode``）

- ``mode="messages"``（**缺省**）—— 按关键词 / 时间列出**消息**（既有一切语义不变）
- ``mode="sessions"`` —— 列出当前可见 profile 的**会话摘要**
  （``session_id`` / ``profile_id`` / ``platform`` / ``title`` / ``message_count`` /
  ``created_at`` / ``updated_at``），按最近活跃（``updated_at``）倒序；``since`` /
  ``until`` 在这一模式下比的是 ``updated_at``。``mode=sessions`` **不接受** ``query`` /
  ``role`` / ``session_id``（给了就**显式报错**，不静默忽略）；未知 ``mode`` 同样报错。

缺省仍是 ``messages``：无 query 的既有「按时间列消息」语义**不**被改成会话列表
（issue 里建议的「无 query 即 sessions」因兼容性保留为显式 mode）。

## ``session_id`` 过滤（精确到一条会话）

可选参数 ``session_id``：只返回该会话的消息。它**不改变**可见范围 ——
``s.profile_id = ?`` 永远是第一条 WHERE 子句，别人 profile 的 session_id 不因「点名了」
而可见（查询照样按调用者可见的 profile 过滤 ⇒ 返回**无匹配**，不泄露该会话的存在性）。
``session_id`` 必须像会话 id（字母数字 + ``._:@-``，≤128 字符）；乱码显式报错。

## 输出裁剪

单次 ≤ 50 条，``content`` 每条 ≤ 500 字符（超出打「已截断」），总输出 ≤ 8000 字符。
裁剪一律**明说**，不静默。

## 时间边界（since / until）

两端都**含端点**（SQL 用 ``>=`` / ``<=``），按**服务器本地时区**解析：

- 绝对：``YYYY-MM-DD`` / ``YYYY-MM-DD HH:MM[:SS]``（``T`` 分隔也认）
- 日历词：``today``、``yesterday``（``since=yesterday`` ⇒ 昨天 00:00:00；
  ``until=yesterday`` ⇒ 昨天 23:59:59）
- 相对时长：``Nh`` / ``Nd`` / ``Nw``（正整数 + 单位，大小写不敏感）——
  ``Nh`` 精确到秒（``now - N 小时``）；``Nd`` / ``Nw`` 按自然日对齐且**含今天**
  （``since=7d`` ⇒ 含今天的过去 7 天起点；``until=7d`` ⇒ 7 天前那天的 23:59:59）

解析不了的值（``0d`` / 负号 / 小数 / ``1m`` 之类未知单位 / 乱码）**返回错误并列出可用格式**，
绝不静默丢弃成「无过滤」—— 事故现场（#459）的形态正是「猜错日期 ⇒ 0 命中却看着正常」，
静默是这类误判的共犯。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare
from .concurrency import session_search_is_concurrency_safe

# ── 裁剪常量 · Clip constants ────────────────────────────────────────────

#: 单次返回条数上限 · Hard row cap per call.
MAX_RESULTS = 50
#: ``limit`` 缺省值 · Default row limit.
DEFAULT_RESULTS = 20
#: 单条 ``content`` 字符上限 · Per-message content cap.
CONTENT_LIMIT = 500
#: 会话标题字符上限（mode=sessions 输出）· Per-session title cap.
TITLE_LIMIT = 200
#: 单次输出总字符上限 · Total output cap.
MAX_OUTPUT_CHARS = 8000
#: 查询超时（秒）· Query timeout in seconds.
QUERY_TIMEOUT_SECONDS = 5.0

#: 合法角色取值 · Allowed ``role`` values (messages.role).
ROLE_VALUES: tuple[str, ...] = ("user", "assistant", "tool", "system")

#: 输出维度取值 · Allowed ``mode`` values.
MODE_VALUES: tuple[str, ...] = ("messages", "sessions")
#: 缺省维度 · Default mode (existing message-listing semantics).
DEFAULT_MODE = "messages"

#: session id 形状（字母数字开头 + 字母数字/``._:@-``，≤128 字符）· Session id shape.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}\Z")

#: SQL 语句首词（输入文本以这些词开头 ⇒ 当成 SQL 通道来用，拒绝）
#: Statement words — text starting with one of these is treated as SQL and refused.
_STATEMENT_WORDS: tuple[str, ...] = (
    "SELECT", "WITH", "UPDATE", "DELETE", "INSERT", "REPLACE", "DROP", "ALTER",
    "CREATE", "PRAGMA", "ATTACH", "DETACH", "VACUUM", "REINDEX", "BEGIN",
    "COMMIT", "ROLLBACK", "TRUNCATE", "GRANT", "REVOKE",
)

#: profile 名形状（点分名 / 连字符名；**不支持通配符**）· Profile name shape.
_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")

#: 时间参数形状：``YYYY-MM-DD`` 或 ``YYYY-MM-DD HH:MM[:SS]``（``T`` 分隔也认）
_DATE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?\Z"
)

#: 相对时长形状：正整数 + 单位 h/d/w（大小写不敏感；0 / 负号 / 小数 / 其它单位都不认）
_RELATIVE_RE = re.compile(r"(\d+)\s*([hdw])\Z", re.IGNORECASE)

#: 日历词（相对「今天」回退的天数）· Calendar words → days back from today.
_RELATIVE_DAY_WORDS: dict[str, int] = {"today": 0, "yesterday": 1}

#: 非法值错误文案里列出的可用格式（失败显式化 —— 只说「非法」模型改不对）
_TIME_FORMAT_HINT = (
    "可用格式：YYYY-MM-DD | YYYY-MM-DD HH:MM[:SS] | today | yesterday | "
    "Nh | Nd | Nw（正整数 + h/d/w，如 24h、7d、2w）"
)

#: 常驻线程池（超时不泄漏线程）· Resident pool (timeout doesn't leak threads).
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="session_search")


# ── 输入闸门 · Input gates ───────────────────────────────────────────────


def _strip_string_literals(sql: str) -> str:
    """剥掉 SQL 字符串字面量，避免分号/关键字误判 · Strip string literals.

    与 ``tools/db_query.py`` 的同名 helper 同一思路（只抄判据，不抄任意 SQL 面）。
    """
    return re.sub(r"'([^']|'')*'|\"([^\"]|\"\")*\"", "", sql)


def reject_sql_text(text: str) -> str | None:
    """输入文本是否像 SQL（像 ⇒ 返回拒绝文案）· Refuse SQL-looking input.

    Returns:
        拒绝文案；合法（当关键词用）返回 ``None``。

    判据（对应设计文档 §3「不开放任意 SQL」）：

    1. 未闭合引号外的 ``;`` ⇒ 多语句，拒绝
    2. 首词是 SQL 语句词（``SELECT`` / ``UPDATE`` / ``DELETE`` …）⇒ 拒绝
    3. 关键字出现在**句中**不算（「怎么 delete 旧备份」是正常检索词）
    """
    stripped = (text or "").strip()
    if not stripped:
        return None
    without_strings = _strip_string_literals(stripped)
    if ";" in without_strings:
        return (
            "❌ 本工具只做关键词检索，不接受多语句 · "
            "This tool takes search terms, not SQL — multiple statements refused"
        )
    first = re.match(r"[A-Za-z]+", stripped)
    if first and first.group(0).upper() in _STATEMENT_WORDS:
        return (
            f"❌ 本工具不接受 SQL 文本（首词 {first.group(0).upper()}）· "
            "no SQL here: pass search terms only (read-only, single query built by "
            "the tool itself)"
        )
    return None


def _like_escape(text: str) -> str:
    """转义 LIKE 通配符 · Escape ``%`` / ``_`` / ``\\`` for LIKE … ESCAPE '\\'."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _local_now() -> datetime:
    """服务器本地时间（朴素）· Server-local now.

    与库内 ``created_at`` 同一时间基准（``datetime('now','localtime')``）。
    相对时间（today / yesterday / Nh / Nd / Nw）全部按它解析 —— 单独抽成函数
    是为了测试可注入（monkeypatch 即可钉死「今天」）。
    """
    return datetime.now()  # noqa: DTZ005 - 故意取服务器本地朴素时间（与库内口径一致）


def _relative_bound(lowered: str, *, end_of_day: bool, now: datetime) -> str | None:
    """相对写法 → ``YYYY-MM-DD HH:MM:SS`` · Resolve a relative bound.

    *lowered* 已 trim + 小写（调用方保证）。语义见 :func:`_time_bound`。
    """
    back_days = _RELATIVE_DAY_WORDS.get(lowered)
    if back_days is not None:
        day = (now - timedelta(days=back_days)).date()
        return f"{day.isoformat()} {'23:59:59' if end_of_day else '00:00:00'}"

    match = _RELATIVE_RE.match(lowered)
    if not match:
        return None
    count = int(match.group(1))
    unit = match.group(2).lower()
    if count <= 0:                    # 0d / 0h —— 「最近 0 天」不是时间范围，拒绝
        return None
    try:
        if unit == "h":               # 小时：精确到秒（截掉微秒）
            stamp = now.replace(microsecond=0) - timedelta(hours=count)
            return stamp.strftime("%Y-%m-%d %H:%M:%S")
        days = count if unit == "d" else count * 7      # 1w = 7d
        if end_of_day:                # until：第 N 天前那一天的末尾（含当天）
            day = (now - timedelta(days=days)).date()
            return f"{day.isoformat()} 23:59:59"
        day = (now - timedelta(days=days - 1)).date()   # since：含今天的 N 天起点
        return f"{day.isoformat()} 00:00:00"
    except (OverflowError, ValueError):                 # N 大得离谱 ⇒ 当成解析不了
        return None


def _time_bound(
    value: str,
    *,
    end_of_day: bool,
    now: datetime | None = None,
) -> str | None:
    """归一化时间参数 · Normalise a time bound to ``YYYY-MM-DD HH:MM:SS``.

    三种形态（**大小写不敏感**、首尾空白忽略），一律按**服务器本地时区**解析，
    ``since`` / ``until`` 两端都**含端点**（SQL 用 ``>=`` / ``<=``）：

    1. **绝对时间** —— ``YYYY-MM-DD`` / ``YYYY-MM-DD HH:MM`` / ``YYYY-MM-DD HH:MM:SS``
       （``T`` 分隔也认）。只给日期时：``since`` ⇒ 当天 00:00:00，
       ``until`` ⇒ 当天 23:59:59。日期不存在（``2026-02-30``）⇒ 解析不了。
    2. **日历词** —— ``today`` / ``yesterday``（按自然日）：
       - ``since=today`` ⇒ 今天 00:00:00；``until=today`` ⇒ 今天 23:59:59
       - ``since=yesterday`` ⇒ 昨天 00:00:00；``until=yesterday`` ⇒ 昨天 23:59:59
    3. **相对时长** —— ``Nh`` / ``Nd`` / ``Nw``（``N`` **正整数**；``0`` / 负号 /
       小数 / 其它单位一律不认）：
       - ``Nh``（小时 · **精确到秒**）：``now - N 小时``（截掉微秒）；
         ``since=24h`` 与 ``until=24h`` 取的是同一刻
       - ``Nd`` / ``Nw``（自然日 · ``1w = 7d`` · **按自然日对齐且含今天**）：
         ``since=7d`` ⇒ 含今天在内的过去 7 天起点（``today-6`` 的 00:00:00）；
         ``until=7d`` ⇒ 第 7 天前那一天的末尾（``today-7`` 的 23:59:59）。
         于是 ``since=1d`` ≡ ``since=today``、``until=1d`` ≡ ``until=yesterday``，
         且 ``since=Nd`` 与 ``until=Nd`` 两份结果不重叠也不留缝。

    Returns:
        归一化后的 ``YYYY-MM-DD HH:MM:SS``；解析不了 ⇒ ``None``
        （调用方**必须报错**，不得静默当成「无过滤」）。
    """
    text = (value or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered in _RELATIVE_DAY_WORDS or _RELATIVE_RE.match(lowered):
        return _relative_bound(
            lowered,
            end_of_day=end_of_day,
            now=now if now is not None else _local_now(),
        )
    match = _DATE_RE.match(text)
    if not match:
        return None
    day, clock = match.group(1), match.group(2)
    if clock is None:
        bound = f"{day} {'23:59:59' if end_of_day else '00:00:00'}"
    else:
        if len(clock) == 5:  # HH:MM
            clock = f"{clock}:{'59' if end_of_day else '00'}"
        hour, minute, second = (int(part) for part in clock.split(":"))
        if hour > 23 or minute > 59 or second > 59:
            return None
        bound = f"{day} {clock}"
    try:
        datetime.strptime(bound, "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007 - 只验日期存在性，不参与比较
    except ValueError:                 # 2026-02-30 / 2026-13-01 之类：日期不存在
        return None
    return bound


# ── 查询 · Query ────────────────────────────────────────────────────────


def build_query(
    *,
    target: str,
    query: str,
    role: str,
    since: str | None,
    until: str | None,
    limit: int,
    session_id: str | None = None,
) -> tuple[str, list[Any]]:
    """拼一条**只读**查询（占位符绑定 + 强制 JOIN 限定 profile）· Build the query.

    🔴 ``s.profile_id = ?`` 是**第一条** WHERE 子句，且永远在：可见范围是结构性的，
       不是「调用方记得传」的。``session_id`` 只是在它**之后**加一条精确等值条件 ——
       点名别人的 session_id 不会放宽可见范围（查出来是无匹配，不是别人的消息）。
       多取一条用于判定「是不是还有更多」。
    """
    sql = [
        "SELECT s.profile_id AS profile_id,",
        "       s.id AS session_id,",
        "       s.title AS session_title,",
        "       m.id AS message_id,",
        "       m.role AS role,",
        "       m.tool_name AS tool_name,",
        "       m.created_at AS created_at,",
        "       m.content AS content",
        "  FROM messages AS m",
        "  JOIN sessions AS s ON s.id = m.session_id",
        " WHERE s.profile_id = ?",
    ]
    params: list[Any] = [target]
    if session_id:
        sql.append("   AND s.id = ?")
        params.append(session_id)
    if query:
        sql.append("   AND m.content LIKE ? ESCAPE '\\'")
        params.append(f"%{_like_escape(query)}%")
    if role:
        sql.append("   AND m.role = ?")
        params.append(role)
    if since:
        sql.append("   AND m.created_at >= ?")
        params.append(since)
    if until:
        sql.append("   AND m.created_at <= ?")
        params.append(until)
    sql.append(" ORDER BY m.created_at DESC, m.id DESC")
    sql.append(" LIMIT ?")
    params.append(limit + 1)  # +1 ⇒ 能判断「还有更多」
    return "\n".join(sql), params


def build_sessions_query(
    *,
    target: str,
    since: str | None,
    until: str | None,
    limit: int,
) -> tuple[str, list[Any]]:
    """拼会话列表查询（mode=sessions）· Build the session-summary query.

    🔴 ``s.profile_id = ?`` 同样是**第一条** WHERE 子句：会话列表也只看得见当前
       可见范围里的 profile。``message_count`` 用相关子查询实算（不依赖可能漂移的
       计数列）。``since`` / ``until`` 在这一模式下比的是 ``s.updated_at``（最近活跃）。
    """
    sql = [
        "SELECT s.profile_id AS profile_id,",
        "       s.id AS session_id,",
        "       s.platform AS platform,",
        "       s.title AS title,",
        "       (SELECT COUNT(*) FROM messages AS m WHERE m.session_id = s.id)",
        "           AS message_count,",
        "       s.created_at AS created_at,",
        "       s.updated_at AS updated_at",
        "  FROM sessions AS s",
        " WHERE s.profile_id = ?",
    ]
    params: list[Any] = [target]
    if since:
        sql.append("   AND s.updated_at >= ?")
        params.append(since)
    if until:
        sql.append("   AND s.updated_at <= ?")
        params.append(until)
    sql.append(" ORDER BY s.updated_at DESC, s.id DESC")
    sql.append(" LIMIT ?")
    params.append(limit + 1)
    return "\n".join(sql), params


def _query_sync(db_path: str, sql: str, params: Sequence[Any], limit: int) -> tuple[list[dict], bool]:
    """同步执行（在线程池里跑；连接是 ``mode=ro`` 只读）· Run synchronously, read-only.

    🔴 连接用 ``file:…?mode=ro``：即使查询拼错，这个连接**写不了**任何东西 ——
       只读是连接级事实，不是「本模块承诺不写」。
    """
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        fetched = conn.execute(sql, list(params)).fetchmany(limit + 1)
        truncated = len(fetched) > limit
        rows = [dict(row) for row in fetched[:limit]]
        return rows, truncated
    finally:
        conn.close()


async def _run_query(
    db_path: str, sql: str, params: Sequence[Any], limit: int
) -> tuple[list[dict], bool]:
    """带超时执行 · Execute with a timeout."""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(_EXECUTOR, _query_sync, db_path, sql, list(params), limit)
    try:
        return await asyncio.wait_for(future, timeout=QUERY_TIMEOUT_SECONDS)
    except TimeoutError:
        raise TimeoutError(
            f"查询超时（>{int(QUERY_TIMEOUT_SECONDS)}s）· Query timed out"
        ) from None


# ── 输出 · Formatting ───────────────────────────────────────────────────


def _one_line(value: Any) -> str:
    """压成一行（会话内容里的换行会毁掉列表排版）· Collapse whitespace."""
    return " ".join(str(value or "").split())


def _format_row(index: int, row: dict) -> tuple[str, bool]:
    """格式化一条命中 · Format one hit. Returns (text, content_truncated)."""
    head = (
        f"[{index}] profile={row['profile_id']} · session={row['session_id']}"
        f" · msg={row['message_id']} · {row['created_at']}"
        f" · role={row['role']}"
        f" · tool={row['tool_name'] or '-'}"
    )
    content = _one_line(row["content"])
    clipped = len(content) > CONTENT_LIMIT
    if clipped:
        content = content[:CONTENT_LIMIT] + " …（已截断 · truncated）"
    return f"{head}\n    {content}", clipped


def _format_session_row(index: int, row: dict) -> tuple[str, bool]:
    """格式化一条会话摘要 · Format a session summary. Returns (text, title_clipped)."""
    head = (
        f"[{index}] profile={row['profile_id']} · session={row['session_id']}"
        f" · platform={row['platform'] or '-'}"
        f" · msgs={row['message_count']}"
        f" · created={row['created_at']} · updated={row['updated_at']}"
    )
    title = _one_line(row.get("title") or "") or "-"
    clipped = len(title) > TITLE_LIMIT
    if clipped:
        title = title[:TITLE_LIMIT] + " …（已截断 · truncated）"
    return f"{head}\n    title: {title}", clipped


def _render_output(
    lead: list[str],
    blocks: list[str],
    notes: list[str],
    *,
    no_match_note: str | None = None,
    output_truncated: bool = False,
) -> str:
    """逐块累加，超 8000 字符即停（裁剪一律明说）· Pack blocks under the output cap."""
    lines: list[str] = list(lead)
    used = sum(len(line) + 1 for line in lines)
    shown = 0
    cut = output_truncated
    for block in blocks:
        if used + len(block) + 1 > MAX_OUTPUT_CHARS:
            cut = True
            break
        lines.append(block)
        used += len(block) + 1
        shown += 1

    def compose() -> str:
        tail = list(notes)
        if not shown and no_match_note:
            tail.append(no_match_note)
        if cut:
            tail.append(
                f"（总输出已达 {MAX_OUTPUT_CHARS} 字符上限，已截断：仅显示前 {shown} 条"
                " · output truncated）"
            )
        return "\n".join(lines + tail)

    text = compose()
    # 硬上限 ≤ 8000 字符：先丢条目（条目可再生），说明行（「已截断」）必须留下 ——
    # 静默截断是这里最坏的失败方向。
    while len(text) > MAX_OUTPUT_CHARS and len(lines) > len(lead):
        lines.pop()
        shown -= 1
        cut = True
        text = compose()
    if len(text) > MAX_OUTPUT_CHARS:  # 极端：表头 + 说明本身已超
        marker = "\n…（输出已截断 · output truncated）"
        text = text[: MAX_OUTPUT_CHARS - len(marker)] + marker
    return text


def format_results(
    *,
    caller: str,
    target: str,
    rows: list[dict],
    more: bool,
    content_truncated: int,
    output_truncated: bool,
    prefix: str = "",
) -> str:
    """组装最终输出（逐条累加，超 8000 字符即停）· Compose the output.

    Args:
        prefix: 前置提示行（计入总预算 —— 否则「总输出 ≤ 8000」会在函数外被撑破）。

    Raises:
        nothing —— 裁剪一律在返回值里明说。
    """
    head = (
        f"[session_search] caller={caller} · scope={target}"
        f" · hits={len(rows)}（时间倒序）"
    )
    if caller != target:
        head += " · 跨 profile 只读（授权自 capabilities.session_search_allow）"
    lead = ([prefix] if prefix else []) + [head]
    blocks = [_format_row(i, row)[0] for i, row in enumerate(rows, start=1)]

    base_notes: list[str] = []
    if more:
        base_notes.append(
            "…（还有更多命中，已截断到本次 limit 条 · more rows exist, "
            "raise limit / narrow the query）"
        )
    if content_truncated:
        base_notes.append(
            f"（{content_truncated} 条 content 超过 {CONTENT_LIMIT} 字符，已截断 · "
            "content truncated）"
        )
    return _render_output(
        lead,
        blocks,
        base_notes,
        no_match_note="（无匹配 · no matches — 换关键词或放宽时间范围）",
        output_truncated=output_truncated,
    )


def format_sessions(
    *,
    caller: str,
    target: str,
    rows: list[dict],
    more: bool,
    title_truncated: int,
    output_truncated: bool = False,
    prefix: str = "",
) -> str:
    """组装会话列表输出（mode=sessions）· Compose the session-list output.

    与 :func:`format_results` 同一套上限纪律：单条 title ≤ ``TITLE_LIMIT``、
    总输出 ≤ ``MAX_OUTPUT_CHARS``，裁剪一律明说。
    """
    head = (
        f"[session_search] mode=sessions · caller={caller} · scope={target}"
        f" · sessions={len(rows)}（最近活跃倒序）"
    )
    if caller != target:
        head += " · 跨 profile 只读（授权自 capabilities.session_search_allow）"
    lead = ([prefix] if prefix else []) + [head]
    blocks = [
        _format_session_row(i, row)[0] for i, row in enumerate(rows, start=1)
    ]

    notes: list[str] = []
    if more:
        notes.append(
            "…（还有更多会话，已截断到本次 limit 条 · more sessions exist, raise limit）"
        )
    if title_truncated:
        notes.append(
            f"（{title_truncated} 条 title 超过 {TITLE_LIMIT} 字符，已截断 · title truncated）"
        )
    return _render_output(
        lead,
        blocks,
        notes,
        no_match_note="（无会话 · no sessions — 检查 profile 或时间范围）",
        output_truncated=output_truncated,
    )


# ── handler 工厂 · Handler factory ──────────────────────────────────────


def _normalise_allow(allowed: Sequence[str] | None) -> tuple[str, ...]:
    """名单归一化（去白、去重、保序）· Normalise the allow list."""
    seen: list[str] = []
    for item in allowed or ():
        name = str(item or "").strip()
        if name and name not in seen:
            seen.append(name)
    return tuple(seen)


def create_session_search_tool(
    caller: str,
    allowed: Sequence[str] | None = (),
) -> dict[str, Any]:
    """造一个**绑定调用者**的 session_search 工具 · Build a caller-bound tool.

    Args:
        caller: 调用者 Profile（装配时注入，**不进** ``input_schema``）——
            缺省可见范围 = 它自己。
        allowed: ``capabilities.session_search_allow`` 的解析结果（**不含** caller）。
            闭包持有 ⇒ 模型改不了自己的可见范围。
    """
    owner = str(caller or "").strip()
    allow = _normalise_allow(allowed)

    async def _handler(
        query: str = "",
        profile: str = "",
        role: str = "",
        since: str = "",
        until: str = "",
        limit: int = DEFAULT_RESULTS,
        session_id: str = "",
        mode: str = DEFAULT_MODE,
    ) -> str:
        """在可见范围内检索历史会话（只读）。

        Args:
            query: 关键词（子串匹配 messages.content；可空 = 按时间列出）。仅 mode=messages
            profile: 要查的 profile 名（缺省 = 自己；他人须在 session_search_allow 里）
            role: 角色过滤（user/assistant/tool/system，可空）。仅 mode=messages
            since: 起始时间（含端点）。YYYY-MM-DD / YYYY-MM-DD HH:MM[:SS] /
                today / yesterday / Nh / Nd / Nw（如 24h、7d、2w）
            until: 截止时间（含端点）。格式同上；只给日期或日历词 ⇒ 当天 23:59:59
            limit: 返回条数（1..50，缺省 20）
            session_id: 只返回该会话的消息（精确匹配；仍受 profile 可见范围约束）。
                仅 mode=messages
            mode: "messages"（缺省，按关键词/时间列消息）| "sessions"
                （会话摘要列表，按最近活跃倒序）
        """
        from ..paths import get_runtime_db_path

        # ── 1. 可见范围 · Visibility（默认最小）─────────────────────────
        target = str(profile or "").strip() or owner
        if not _PROFILE_RE.match(target):
            return (
                f"[session_search] ❌ 非法 profile 名: {target!r} · "
                "只接受点分/连字符名（不支持通配符 % 或 *）"
            )
        if target != owner and target not in allow:
            return (
                f"[session_search] ⛔ 拒绝：profile={target} 不在本 Profile 的 "
                f"capabilities.session_search_allow 里（当前可查：{owner}"
                + (f" + {', '.join(allow)}" if allow else "")
                + "）· refused: not in session_search_allow\n"
                "    可见范围默认最小（只能查自己）；要查别人，由人在调用者 Profile 的 "
                "profile.yaml 里把目标 profile 加进 capabilities.session_search_allow。"
            )

        # ── 2. 输入闸门 · Input gates ──────────────────────────────────
        mode_text = str(mode or DEFAULT_MODE).strip().lower()
        if mode_text not in MODE_VALUES:
            return (
                f"[session_search] ❌ 非法 mode: {mode!r}（可用："
                f"{'/'.join(MODE_VALUES)}；缺省 {DEFAULT_MODE}）· invalid mode"
            )

        query_text = str(query or "")
        if mode_text == "sessions" and query_text.strip():
            return (
                "[session_search] ❌ mode=sessions 不接受 query —— 会话列表只按 "
                "profile / 时间列出；关键词检索请用 mode=messages（缺省）· "
                "sessions mode takes no query"
            )

        err = reject_sql_text(query_text)
        if err:
            return f"[session_search] {err}"

        if role:
            if mode_text == "sessions":
                return (
                    "[session_search] ❌ mode=sessions 不接受 role（role 只作用于 "
                    "messages）· sessions mode takes no role"
                )
            role = str(role).strip().lower()
            if role not in ROLE_VALUES:
                return (
                    f"[session_search] ❌ 非法 role: {role!r}（可用："
                    f"{'/'.join(ROLE_VALUES)}）"
                )

        session_text = str(session_id or "").strip()
        if session_text:
            if mode_text == "sessions":
                return (
                    "[session_search] ❌ mode=sessions 不接受 session_id（session_id 只"
                    "作用于 messages）· sessions mode takes no session_id"
                )
            if not _SESSION_ID_RE.match(session_text):
                return (
                    f"[session_search] ❌ 非法 session_id: {session_id!r} —— 会话 id 形如"
                    "字母数字 + ._:-@（≤128 字符，不支持通配符 / 空白）"
                )

        since_bound = None
        if str(since or "").strip():
            since_bound = _time_bound(str(since), end_of_day=False)
            if since_bound is None:
                return f"[session_search] ❌ 非法 since: {since!r} —— {_TIME_FORMAT_HINT}"
        until_bound = None
        if str(until or "").strip():
            until_bound = _time_bound(str(until), end_of_day=True)
            if until_bound is None:
                return f"[session_search] ❌ 非法 until: {until!r} —— {_TIME_FORMAT_HINT}"

        try:
            wanted = int(limit)
        except (TypeError, ValueError):
            return f"[session_search] ❌ limit 必须是整数，得到 {limit!r}"
        clipped_limit = max(1, min(wanted, MAX_RESULTS))

        # ── 3. 库：唯一出口（不接受调用方指定路径）· Single source of path ──
        db_path = get_runtime_db_path()
        if not Path(db_path).exists():
            return (
                f"[session_search] ❌ 运行库不存在 · runtime db not found: {db_path}"
            )

        notes_prefix = ""
        if wanted > MAX_RESULTS:
            notes_prefix = (
                f"[session_search] ⚠️ limit={wanted} 超过上限，已按 {MAX_RESULTS} 条执行"
            )

        if mode_text == "sessions":
            sql, params = build_sessions_query(
                target=target,
                since=since_bound,
                until=until_bound,
                limit=clipped_limit,
            )
        else:
            sql, params = build_query(
                target=target,
                query=query_text.strip(),
                role=role,
                since=since_bound,
                until=until_bound,
                limit=clipped_limit,
                session_id=session_text or None,
            )
        try:
            rows, more = await _run_query(db_path, sql, params, clipped_limit)
        except TimeoutError as exc:
            return f"[session_search] ❌ {exc}"
        except sqlite3.Error as exc:
            return f"[session_search] ❌ SQL 执行失败 · SQL error: {exc}"

        if mode_text == "sessions":
            title_truncated = sum(
                1 for row in rows
                if len(_one_line(row.get("title") or "")) > TITLE_LIMIT
            )
            return format_sessions(
                caller=owner,
                target=target,
                rows=rows,
                prefix=notes_prefix,
                more=more,
                title_truncated=title_truncated,
                output_truncated=False,
            )

        content_truncated = sum(
            1 for row in rows
            if len(_one_line(row["content"])) > CONTENT_LIMIT
        )
        return format_results(
            caller=owner,
            target=target,
            rows=rows,
            prefix=notes_prefix,
            more=more,
            content_truncated=content_truncated,
            output_truncated=False,
        )

    tool = dict(SESSION_SEARCH_TOOL_DEF_TEMPLATE)
    tool["handler"] = _handler
    return tool


# ── 工具定义 · Tool definition ──────────────────────────────────────────

#: 工具定义模板（``handler`` 由 :func:`create_session_search_tool` 绑定）·
#: Definition template; the handler is bound per profile.
SESSION_SEARCH_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "session_search",
    # ── 动作级策略 · Per-action policy ────────────────────────────────────
    # 单动作（关键词检索）· 只读 ⇒ 汇总回合也给（汇总要能回看历史）。
    # 🔴 ``conditional=True``：本工具按 Profile 装配（需要在装配处绑定调用者归属），
    #    基座注册表里没有它 —— 声明先于注册出现在进程里是**设计**，不是漂移
    #    （同 ``remember``；防漂移守卫判据 ④）。
    "policy": declare(
        tool="session_search",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
        conditional=True,
    ),
    "description": (
        "检索历史会话（只读）· Read-only session history search.\n\n"
        "WHEN TO USE:\n"
        "- 周期性回看自己最近的会话做归纳（定期巡检）\n"
        "- 需要引用「之前某次对话里说过什么」时先查，而不是猜\n"
        "- 先列会话再读消息：mode=sessions 看会话摘要，再按 session_id 读该会话的消息\n\n"
        "SCOPE（默认最小）:\n"
        "- 缺省只能查**你自己**；profile 参数只在调用者的 "
        "capabilities.session_search_allow 显式授权时才生效，否则本条拒绝\n"
        "- 不传 profile ⇒ 查自己\n"
        "- session_id 不放宽可见范围：别人 profile 的 session_id 只会得到「无匹配」，"
        "不泄露该会话是否存在\n\n"
        "MODE（两个维度，缺省 messages）:\n"
        "- mode=messages（缺省）—— 按关键词 / 时间列出**消息**；"
        "可配 query / role / session_id / since / until / limit\n"
        "- mode=sessions —— 列出可见 profile 的**会话摘要**：session_id / profile_id / "
        "platform / title / message_count / created_at / updated_at，按最近活跃"
        "（updated_at）倒序；since / until 在这一模式比的是 updated_at\n"
        "- mode=sessions **不接受** query / role / session_id（给了直接报错，不静默忽略）；"
        "未知 mode 同样报错\n"
        "- session_id（仅 mode=messages）—— 只返回该会话的消息（精确匹配）；"
        "空 query + session_id ⇒ 该会话最近的消息\n\n"
        "NOT FOR:\n"
        "- 任意 SQL 查询 —— 那是 db_query；本工具不接受 SQL 文本\n"
        "- 找文件 / 找代码 —— 用 search_files\n\n"
        "TIME BOUNDS（since / until，两端都含端点，按服务器本地时区解析）:\n"
        "- 绝对时间：YYYY-MM-DD | YYYY-MM-DD HH:MM[:SS]\n"
        "- 相对时间（不用自己算日期，直接传）：\n"
        "  · today / yesterday —— 自然日；since=yesterday ⇒ 昨天 00:00:00，"
        "until=yesterday ⇒ 昨天 23:59:59\n"
        "  · Nh —— 精确到秒（now - N 小时）；Nd / Nw（1w=7d）—— 按自然日对齐且含今天："
        "since=7d ⇒ 过去 7 天起点 00:00:00，until=7d ⇒ 7 天前那天 23:59:59\n"
        "- 解析不了的写法（0d / 1m / 负号 / 小数）直接报错并列出可用格式\n\n"
        "OUTPUT:\n"
        "- 单次 ≤ 50 条，content 每条 ≤ 500 字符，title 每条 ≤ 200 字符，"
        "总输出 ≤ 8000 字符；被裁剪时会明说（「已截断」）\n"
        "- 每条消息带 profile / session_id / 时间 / 角色 / 片段；"
        "每条会话带 profile / session_id / platform / msgs / created / updated / title"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "关键词（对 messages.content 做子串匹配；可空 = 按时间列出）· "
                    "Keyword; empty lists recent messages"
                ),
            },
            "profile": {
                "type": "string",
                "description": (
                    "要查的 profile 名（缺省 = 自己；他人必须在 "
                    "capabilities.session_search_allow 里）· Target profile"
                ),
            },
            "role": {
                "type": "string",
                "enum": list(ROLE_VALUES),
                "description": "角色过滤（可省；仅 mode=messages）· Optional role filter",
            },
            "session_id": {
                "type": "string",
                "description": (
                    "只返回该会话的消息（精确匹配；仅 mode=messages；空 query + session_id "
                    "⇒ 该会话最近的消息）。仍受 profile 可见范围约束：别人 profile 的 "
                    "session_id 只会得到「无匹配」· Only this session's messages "
                    "(messages mode only; still bounded by profile visibility)"
                ),
            },
            "mode": {
                "type": "string",
                "enum": list(MODE_VALUES),
                "default": DEFAULT_MODE,
                "description": (
                    "输出维度：messages（缺省）= 按关键词/时间列**消息**；"
                    "sessions = 列可见 profile 的**会话摘要**（session_id / profile_id / "
                    "platform / title / message_count / created_at / updated_at），"
                    "按最近活跃（updated_at）倒序，since/until 比 updated_at，"
                    "不接受 query / role / session_id · messages (default) = message "
                    "search/listing; sessions = session summary list"
                ),
            },
            "since": {
                "type": "string",
                "description": (
                    "起始时间（含端点 · inclusive）· Lower time bound: "
                    "YYYY-MM-DD | YYYY-MM-DD HH:MM[:SS] | today | yesterday | "
                    "Nh | Nd | Nw（如 24h、7d、2w）。按服务器本地时区解析；"
                    "Nd/Nw 按自然日对齐且含今天（since=7d ⇒ 过去 7 天起点 00:00:00），"
                    "Nh 精确到秒（now - N 小时）"
                ),
            },
            "until": {
                "type": "string",
                "description": (
                    "截止时间（含端点 · inclusive）· Upper time bound: "
                    "YYYY-MM-DD | YYYY-MM-DD HH:MM[:SS] | today | yesterday | "
                    "Nh | Nd | Nw。只给日期或 today/yesterday ⇒ 当天 23:59:59"
                    "（yesterday 的 until 是昨天 23:59:59）；until=7d ⇒ 7 天前那天 23:59:59；"
                    "Nh 精确到秒（now - N 小时）"
                ),
            },
            "limit": {
                "type": "integer",
                "default": DEFAULT_RESULTS,
                "description": (
                    f"返回条数 1..{MAX_RESULTS}（缺省 {DEFAULT_RESULTS}）· Row limit"
                ),
            },
        },
        "required": [],
    },
    # 并发安全分类器（可选声明 · docs/design/tool-call-scheduling.md）
    "is_concurrency_safe": session_search_is_concurrency_safe,
}
