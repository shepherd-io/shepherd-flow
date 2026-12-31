"""memory_search — 按调用者归属、内容只读的记忆检索 · Caller-bound content-read-only memory search.

Design: docs/design/memory-retrieval-governance.md §2.2（#534 · D2–D7）/ §2.3.2（#535）/
§7.9（0.9.0 M3 · FTS5 + 归档检索入口）

两级读模型（§2.1）的第二级：常驻注入块是「稳定前缀」，本工具是回合内显式召回的
出口 —— 注入块出现 ``另有 N 条未注入`` 时，模型用关键词把未注入的记忆查回来。

五条纪律：

① **归属闭包持有** —— ``agent_profile`` 不进 ``input_schema``，模型不能给自己扩权；
   ``scope=own`` 只查自己（``scope='user'`` 与 ``scope='agent'`` 两种行都算），
   ``scope=shared`` 只读 ``is_shared=1`` 的共享长期行（设计上就是跨 profile 可见）。
   ``source=archive`` 只允许 own profile（归档副本没有跨 profile 共享语义）。
② **记忆内容只读 + 使用计量写入**（#535）—— 查询连接 ``mode=ro``；
   ``content`` / ``predicate`` / ``object`` / ``confidence`` / ``evidence_count`` /
   ``updated_at`` / ``status`` 一概不写。唯一的写入是 active 命中后 best-effort 的
   :func:`_touch_hits` → ``backend.touch_accessed(ids)``：**只更新 active 命中行的
   ``last_accessed``**，走后端独立写连接，失败只记一条 warning、不影响召回结果。
   ``source=archive`` 的命中**绝不写** ``last_accessed``，也不把归档行重新激活。
③ **过滤与排序与注入器同源** —— active 排序键引用 ``MEMORY_ORDER_BY`` 单一常量；共享长期段
   直接复用 ``MemoryInjector._shared_long_filter(None)``；两个 scope 都排除
   ``category='signal'`` 的广播信封（JSON 信封不是可召回的知识）；archive 的排序键见
   ``ARCHIVE_ORDER_BY``（归档表没有 ``updated_at`` / ``last_accessed``）。
④ **参数非法一律明确报错** —— 不静默降级成「无过滤」，也不静默夹取 ``limit``。
⑤ **FTS5 主索引 + LIKE 语义保底**（0.9.0 M3）—— 词项走 ``memories_fts MATCH``
   （``source=archive`` 走 ``memory_archive_fts``）：多词仍是 AND、词项加引号转义
   （见 :func:`build_fts_match_expression`）。M1 的 FTS5 用默认 ``unicode61`` 分词
   （CJK 整段成词、没有子串语义）⇒ 为保持 0.8.x 的「子串命中 / ASCII 大小写不敏感 /
   ``%`` ``_`` ``\\`` 字面」语义不变，SQL 以 ``(FTS 命中) OR (原 LIKE 各项 AND)`` 取并集；
   FTS 解析失败 / 无 FTS 表（或后端未接线）时**整段去掉 FTS 分支**、回退纯 LIKE 并
   在 stderr 留痕，不崩。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .session_search import reject_sql_text
from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

from ..context.injector import MemoryInjector
from ..memory_backend import MEMORY_ORDER_BY, MemoryBackend, parse_keywords

#: query 上限（去空白后字符数）· Max query length in characters.
QUERY_MAX_CHARS = 200

#: 按空白切词上限（多词之间是 AND）· Max whitespace-separated terms (AND).
MAX_TERMS = 8

#: 单条 object 片段上限· Per-hit object fragment cap.
OBJECT_LIMIT = 200

#: 单次总输出上限（≈1K tokens）· Total output cap in characters.
MAX_OUTPUT_CHARS = 4000

DEFAULT_LIMIT = 5
MAX_LIMIT = 20

SCOPE_VALUES: tuple[str, ...] = ("own", "shared")
TIER_VALUES: tuple[str, ...] = ("any", "short_term", "decay", "long_term")
DEFAULT_SCOPE = "own"
DEFAULT_TIER = "any"

#: 检索来源（0.9.0 M3）—— ``active``（缺省，memories）/ ``archive``（memory_archive 归档副本）。
SOURCE_VALUES: tuple[str, ...] = ("active", "archive")
DEFAULT_SOURCE = "active"

#: FTS5 列过滤：active 索引含已确认关键词（M1 的 ``memories_fts`` 列），归档副本没有 keywords 列。
ACTIVE_FTS_COLUMNS: tuple[str, ...] = ("predicate", "object", "keywords")
ARCHIVE_FTS_COLUMNS: tuple[str, ...] = ("predicate", "object")

#: archive 命中的排序键（memory_archive 没有 updated_at / last_accessed）。
ARCHIVE_ORDER_BY = "confidence DESC, evidence_count DESC, archived_at DESC, id DESC"

#: 归档副本没有 keywords / trust_score 列（迁移 015 形状）⇒ 缺省值。
DEFAULT_TRUST_SCORE = 0.5

#: 截断标注（不静默丢字）· Truncation marker for clipped objects.
_CLIPPED_MARK = "（已截断）"


def _escape_like(term: str) -> str:
    """把 ``%`` / ``_`` / ``\\`` 转义成字面量（配合 ``ESCAPE '\\'``）· Escape LIKE wildcards."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_quote_term(term: str) -> str:
    """把一个词项包成 FTS5 字符串 + 前缀通配（引号按 FTS5 规则双写转义）.

    ``"deploy"*`` = 以 ``deploy`` 开头的词元（token）—— 没有前缀通配时
    ``deploy_target`` 这种「词元更长」的命中会丢（LIKE 的 ``%deploy%`` 会命中）。
    """
    escaped = str(term).replace('"', '""')
    return f'"{escaped}"*'


def build_fts_match_expression(
    terms: Sequence[str],
    columns: Sequence[str] = ACTIVE_FTS_COLUMNS,
) -> str:
    """组装 FTS5 ``MATCH`` 表达式：列过滤 + 词项引号转义 + 多词 AND.

    例：``{predicate object keywords} : ("deploy"* AND "蓝绿"*)``。
    列过滤把 ``category`` / ``agent_profile`` 列排除在可命中面之外（否则查
    ``agent-alpha`` 会把整个 profile 的行都命中）。
    """
    if not columns:
        raise ValueError("FTS columns must not be empty")
    column_filter = "{" + " ".join(columns) + "} : "
    joined = " AND ".join(_fts_quote_term(term) for term in terms)
    return f"{column_filter}({joined})"


def _base_predicate(agent_profile: str, *, scope: str, tier: str) -> tuple[str, list[Any]]:
    """active 过滤条件（不含词项；与既有实现逐字一致）· Scope filters on ``memories``."""
    params: list[Any] = []
    if scope == "shared":
        # 与注入器共享长期段**同一过滤函数**（§2.2.2）—— 不是在这里再抄一份 WHERE。
        shared_where, shared_params = MemoryInjector._shared_long_filter(None)  # noqa: SLF001
        predicate = shared_where.strip()
        if predicate[:5].upper() == "WHERE":
            predicate = predicate[5:].strip()
        params.extend(shared_params)
    else:
        predicate = "status = 'active' AND agent_profile = ?"
        params.append(agent_profile)
        if tier != "any":
            predicate += " AND tier = ?"
            params.append(tier)
    # 信号行的 object 是 JSON 信封 —— 两个 scope 都不召回（§2.2.2）。
    predicate += " AND category <> 'signal'"
    return predicate, params


def _archive_predicate(agent_profile: str, *, tier: str) -> tuple[str, list[Any]]:
    """archive 过滤条件（只 own profile；无 status 列）· Own-profile filters on archive."""
    predicate = "agent_profile = ?"
    params: list[Any] = [agent_profile]
    if tier != "any":
        predicate += " AND tier = ?"
        params.append(tier)
    predicate += " AND category <> 'signal'"
    return predicate, params


def _like_clause(terms: Sequence[str]) -> tuple[str, list[Any]]:
    """原有子串语义（``%term%`` 转义、多词 AND）· Legacy LIKE clause (semantic floor)."""
    parts: list[str] = []
    params: list[Any] = []
    for term in terms:
        pattern = f"%{_escape_like(term)}%"
        parts.append("(predicate LIKE ? ESCAPE '\\' OR object LIKE ? ESCAPE '\\')")
        params.extend((pattern, pattern))
    return " AND ".join(parts), params


#: active / archive 的命中列（archive 多 original_id / archived_reason / archived_at）
_ACTIVE_SELECT = (
    "id, agent_profile, category, predicate, object, tier,"
    " confidence, evidence_count, updated_at, is_shared, keywords, trust_score"
)
_ARCHIVE_SELECT = (
    "id, original_id, agent_profile, category, predicate, object, tier,"
    " confidence, evidence_count, archived_reason, archived_at, is_shared"
)


def build_search_sql(
    agent_profile: str,
    *,
    scope: str,
    tier: str,
    terms: Sequence[str],
    limit: int,
    source: str = DEFAULT_SOURCE,
    use_fts: bool = True,
) -> tuple[str, str, str, list[Any]]:
    """组装 WHERE / COUNT / 命中查询（全部占位符绑定）· Compose SQL with bound params.

    两种形态：

    * ``use_fts=True``（缺省）—— ``WITH fts_hit AS MATERIALIZED (SELECT rowid …
      FROM memories_fts WHERE memories_fts MATCH ? AND rowid IN (SELECT id FROM
      memories WHERE <scope/status/category 过滤>))`` + 外层 ``(id IN fts_hit OR
      <原 LIKE 各项 AND>)``。**先在 SQL 里按 profile / scope / status /
      category≠signal 收窄，再 MATCH**（``fts_hit`` 的 ``rowid IN`` 子查询），禁止跨 profile。
    * ``use_fts=False`` —— 就是 0.8.x 的纯 LIKE 查询（FTS 解析失败 / 无 FTS 表时的回退）。

    Returns:
        ``(where_sql, count_sql, rows_sql, params)`` —— params 顺序与各 SQL 的占位符一致
        （``rows_sql`` 的 ``LIMIT ?`` 由调用方追加）。
    """
    if source == "archive":
        table = "memory_archive"
        order_by, select_cols = ARCHIVE_ORDER_BY, _ARCHIVE_SELECT
        predicate, base_params = _archive_predicate(agent_profile, tier=tier)
    else:
        table = "memories"
        order_by, select_cols = MEMORY_ORDER_BY, _ACTIVE_SELECT
        predicate, base_params = _base_predicate(agent_profile, scope=scope, tier=tier)
    fts_table, columns = _fts_target(source)

    like_sql, like_params = _like_clause(terms)
    if use_fts:
        match_expr = build_fts_match_expression(terms, columns)
        cte = (
            f"WITH fts_hit AS MATERIALIZED ("
            f"SELECT rowid AS id FROM {fts_table} WHERE {fts_table} MATCH ? "
            f"AND rowid IN (SELECT id FROM {table} WHERE {predicate}))"
        )
        where_sql = (
            f"WHERE {predicate}"
            f" AND ({table}.id IN (SELECT id FROM fts_hit) OR ({like_sql}))"
        )
        # 占位符顺序：CTE（MATCH 表达式 → 子查询的过滤参数）→ 外层 WHERE（过滤 → LIKE）。
        params: list[Any] = [match_expr, *base_params, *base_params, *like_params]
    else:
        cte = ""
        where_sql = f"WHERE {predicate} AND ({like_sql})"
        params = [*base_params, *like_params]

    count_sql = f"{cte + ' ' if cte else ''}SELECT COUNT(*) AS n FROM {table} {where_sql}"
    rows_sql = (
        f"{cte + ' ' if cte else ''}SELECT {select_cols} FROM {table} {where_sql}"
        f" ORDER BY {order_by} LIMIT ?"
    )
    return where_sql, count_sql, rows_sql, params


def _fts_target(source: str) -> tuple[str, tuple[str, ...]]:
    """(FTS 虚表名, 可检索列) —— active 走 ``memories_fts``，archive 走 ``memory_archive_fts``."""
    if source == "archive":
        return "memory_archive_fts", ARCHIVE_FTS_COLUMNS
    return "memories_fts", ACTIVE_FTS_COLUMNS


class FtsUnavailable(RuntimeError):
    """FTS 表缺失 / 无 fts5 模块 / MATCH 表达式解析失败 ⇒ 调用方回退纯 LIKE。"""


def _query_entities(conn: sqlite3.Connection, memory_ids: Sequence[int]) -> dict[int, list[str]]:
    """按记忆 id 查关联实体名（``memory_entity_links`` ⋈ ``memory_entities``）.

    只读；实体表缺失 / 损坏时**只记 warning、entities 置空**（不让召回失败）——
    实体是 0.9.0 M1 的自愈结构，老库/半升级库可能还没有。
    """
    ids = sorted({int(i) for i in memory_ids})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            "SELECT l.memory_id AS memory_id, e.canonical_name AS name"
            " FROM memory_entity_links l"
            " JOIN memory_entities e ON e.entity_id = l.entity_id"
            f" WHERE l.memory_id IN ({marks}) ORDER BY e.canonical_name",
            ids,
        ).fetchall()
    except sqlite3.Error as exc:
        print(
            f"[memory-search] ⚠️ 关联实体读取失败（entities 置空，召回不受影响）: {exc}",
            file=sys.stderr, flush=True,
        )
        return {}
    out: dict[int, list[str]] = {}
    for row in rows:
        name = str(row["name"] or "").strip()
        if not name:
            continue
        bucket = out.setdefault(int(row["memory_id"]), [])
        if name not in bucket:
            bucket.append(name)
    return out


def _normalize_row(row: dict, *, source: str, entities: dict[int, list[str]]) -> dict:
    """补齐输出字段：``keywords``（列表）/ ``entities``（列表）/ ``trust_score``."""
    if source == "archive":
        # 归档副本（迁移 015 形状）没有 keywords / trust_score 列 ⇒ 空列表 + 缺省分。
        row["keywords"] = []
        row["trust_score"] = DEFAULT_TRUST_SCORE
        original_id = row.get("original_id")
        row["entities"] = entities.get(int(original_id), []) if original_id is not None else []
    else:
        # 列是空格分隔词表 —— 解析沿用 memory_backend.parse_keywords（同一真源）。
        row["keywords"] = parse_keywords(row.get("keywords"))
        trust = row.get("trust_score")
        row["trust_score"] = DEFAULT_TRUST_SCORE if trust is None else float(trust)
        row["entities"] = entities.get(int(row["id"]), [])
    return row


def _fetch_sync(
    db_path: str,
    count_sql: str,
    rows_sql: str,
    params: Sequence[Any],
    limit: int,
    *,
    source: str = DEFAULT_SOURCE,
    fts_check: Optional[tuple[str, str]] = None,
) -> tuple[int, list[dict]]:
    """只读连接（``mode=ro``）跑计数 + 命中 + 关联实体 · Read-only fetch.

    🔴 连接级只读：即使查询拼错，这个连接也写不了任何列（只读是连接事实，不是承诺）。
    使用计量写入（``last_accessed``）不走这条连接 —— 见 :func:`_touch_hits`。

    ``fts_check=(虚表名, MATCH 表达式)`` 时先在同一连接上做一次 FTS 预检
    （``SELECT 1 … MATCH ? LIMIT 1``）：FTS 表缺失 / 表达式解析失败会在这里**确定性**
    地抛出 :class:`FtsUnavailable`（主查询里的 ``OR`` 短路会把 FTS 错误吞成「无命中」，
    不能等它），调用方据此整段回退纯 LIKE。
    """
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        if fts_check is not None:
            fts_table, match_expr = fts_check
            try:
                conn.execute(
                    f"SELECT 1 FROM {fts_table} WHERE {fts_table} MATCH ? LIMIT 1",
                    (match_expr,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise FtsUnavailable(str(exc)) from exc
        total_row = conn.execute(count_sql, list(params)).fetchone()
        total = int(total_row["n"]) if total_row else 0
        fetched = conn.execute(rows_sql, [*params, limit]).fetchall()
        rows = [dict(row) for row in fetched]
        if source == "archive":
            entity_keys = [
                int(row["original_id"]) for row in rows
                if row.get("original_id") is not None
            ]
        else:
            entity_keys = [int(row["id"]) for row in rows]
        entities = _query_entities(conn, entity_keys)
        return total, [_normalize_row(row, source=source, entities=entities) for row in rows]
    finally:
        conn.close()


async def _touch_hits(backend: Any, hit_ids: Sequence[int]) -> None:
    """使用计量：命中后 best-effort 更新命中行的 ``last_accessed``（#535）.

    只有这一处写库 —— 只写 ``last_accessed`` 一列（内容 / 证据 / 状态不动），
    走后端自己的写连接（查询连接仍是 ``mode=ro``）。**失败只记 warning**：
    计量失败不能影响已经拿到的召回结果。
    """
    touch = getattr(backend, "touch_accessed", None)
    if touch is None:
        print(
            "[memory-search] ⚠️ 使用计量跳过：后端没有 touch_accessed "
            "（召回结果不受影响）",
            file=sys.stderr, flush=True,
        )
        return
    try:
        await touch(list(hit_ids))
    except Exception as exc:  # noqa: BLE001
        # best-effort：计量失败 ≠ 召回失败
        print(
            f"[memory-search] ⚠️ 使用计量写入失败（召回结果不受影响）: {exc}",
            file=sys.stderr, flush=True,
        )


# ── 输出 · Formatting ───────────────────────────────────────────────────


def _clip_object(value: Any) -> str:
    """压成一行并按 ``OBJECT_LIMIT`` 截断（标「已截断」）· One-line object fragment."""
    text = " ".join(str(value or "").split())
    if len(text) > OBJECT_LIMIT:
        return text[:OBJECT_LIMIT] + _CLIPPED_MARK
    return text


def _hit_line(index: int, row: dict, scope: str, source: str = DEFAULT_SOURCE) -> str:
    """格式化一条命中（带 id 可引用）· Format one hit."""
    if source == "archive":
        return _archive_hit_line(index, row)
    head = (
        f"{index}. [{scope} · {row['tier']} · {row['category']} · id={row['id']}"
        f" · profile={row['agent_profile']}"
    )
    if row.get("is_shared"):
        head += " · shared"
    head += "]"
    updated = str(row.get("updated_at") or "")[:10] or "-"
    conf = float(row.get("confidence") or 0.0)
    trust_raw = row.get("trust_score")
    trust = 0.5 if trust_raw is None else float(trust_raw)
    ev = row.get("evidence_count")
    return (
        f"{head} {row['predicate']}: {_clip_object(row['object'])}"
        f"（conf {conf:.2f} · trust {trust:.2f} · ev {ev if ev is not None else 0} · {updated}）"
        f"\n{_detail_line(row)}"
    )


def _archive_hit_line(index: int, row: dict) -> str:
    """格式化一条归档命中（带 original_id / archived_reason / archived_at）."""
    original_id = row.get("original_id")
    head = (
        f"{index}. [archive · {row['tier']} · {row['category']} · id={row['id']}"
        f" · original_id={original_id if original_id is not None else '-'}"
        f" · profile={row['agent_profile']}"
    )
    if row.get("is_shared"):
        head += " · shared"
    head += "]"
    conf = float(row.get("confidence") or 0.0)
    ev = row.get("evidence_count")
    archived_at = str(row.get("archived_at") or "-")[:19]
    reason = str(row.get("archived_reason") or "-")
    return (
        f"{head} {row['predicate']}: {_clip_object(row['object'])}"
        f"（conf {conf:.2f} · ev {ev if ev is not None else 0}"
        f" · archived {archived_at} · reason={reason}）"
        f"\n{_detail_line(row)}"
    )


def _detail_line(row: dict) -> str:
    """第二行：已确认关键词 + 关联实体名（空列表显式写 ``-``）."""
    keywords = "、".join(str(k) for k in (row.get("keywords") or [])) or "-"
    entities = "、".join(str(e) for e in (row.get("entities") or [])) or "-"
    return f"   keywords: {keywords} · entities: {entities}"


#: 工具名 → 输出图标（``fact_store(action='search')`` 复用同一格式化器）。
TOOL_ICONS: dict[str, str] = {
    "memory_search": "🔎",
    "fact_store": "🧠",
}


def _header(
    *,
    caller: str,
    query: str,
    scope: str,
    tier: str,
    shown: int,
    total: int,
    source: str = DEFAULT_SOURCE,
    tool_name: str = "memory_search",
) -> str:
    """首行：参数回显 + 命中数（截断时带精确的「另有 N 条命中未列出」）· Lead line."""
    source_part = " · source=archive" if source == "archive" else ""
    icon = TOOL_ICONS.get(tool_name, "🔎")
    head = (
        f'{icon} {tool_name} · caller={caller} · query="{query}"'
        f" · scope={scope} · tier={tier}{source_part} · 命中 {shown} 条"
    )
    hidden = max(0, total - shown)
    if hidden:
        head += f"（另有 {hidden} 条命中未列出）"
    return head


def format_hits(
    *,
    caller: str,
    query: str,
    scope: str,
    tier: str,
    rows: list[dict],
    total: int,
    source: str = DEFAULT_SOURCE,
    tool_name: str = "memory_search",
    tail: Optional[str] = None,
) -> str:
    """组装最终输出（总长 ≤ 4000 字符；裁剪一律明说）· Compose the output.

    ``tool_name`` / ``tail`` 供 ``fact_store(action='search')`` 复用同一渲染
    （缺省逐字保持 ``memory_search`` 的输出）。
    """
    if not rows:
        hint = (
            "（无命中 · no matches —— 换关键词 / 去掉 tier 过滤 / 试试 source=active）"
            if source == "archive"
            else "（无命中 · no matches —— 换关键词 / 试试 scope=shared / 去掉 tier 过滤）"
        )
        return "\n".join([
            _header(
                caller=caller, query=query, scope=scope, tier=tier,
                shown=0, total=0, source=source, tool_name=tool_name,
            ),
            hint,
        ])

    blocks = [_hit_line(i, row, scope, source) for i, row in enumerate(rows, start=1)]
    if tail is None:
        tail = "↳ 可收窄：换关键词 / scope=shared / 调小 limit"
    kept = list(blocks)
    cut = False
    while True:
        notes: list[str] = []
        if cut:
            notes.append(
                f"（总输出已达 {MAX_OUTPUT_CHARS} 字符上限，已截断：仅显示前 {len(kept)} 条"
                " · output truncated）"
            )
        notes.append(tail)
        head = _header(
            caller=caller, query=query, scope=scope, tier=tier,
            shown=len(kept), total=total, source=source, tool_name=tool_name,
        )
        text = "\n".join([head, *kept, *notes])
        if len(text) <= MAX_OUTPUT_CHARS:
            return text
        if kept:
            kept.pop()
            cut = True
            continue
        marker = "\n…（输出已截断 · output truncated）"
        return text[: MAX_OUTPUT_CHARS - len(marker)] + marker


# ── handler 工厂 · Handler factory ──────────────────────────────────────


def _parse_limit(limit: Any) -> Optional[int]:
    """strict int parse（bool / 小数 / 非数字一律拒绝，不夹取）· Strict int parse."""
    if isinstance(limit, bool):
        return None
    if isinstance(limit, int):
        return limit
    if isinstance(limit, str):
        text = limit.strip()
        if text[:1] in ("+", "-"):
            text = text[1:]
        if text.isdigit():
            return int(limit.strip())
    return None


def parse_search_args(
    query: Any = "",
    scope: Any = DEFAULT_SCOPE,
    tier: Any = DEFAULT_TIER,
    limit: Any = DEFAULT_LIMIT,
    source: Any = DEFAULT_SOURCE,
    *,
    tool: str = "memory_search",
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """校验 search 的五个入参（``memory_search`` / ``fact_store(action='search')`` 共用）.

    Returns ``(parsed, error)``：``error`` 非空时 ``parsed=None``；非法一律明确报错，
    不静默降级成「无过滤」、也不静默夹取 ``limit``（``tool`` 只换报错前缀）。
    """
    text = str(query or "").strip()
    if not text:
        return None, (
            f"[{tool}] ❌ query 不能为空 · query is required"
            '（用法：query="关键词1 关键词2"，多词 AND；scope=own|shared）'
        )
    if len(text) > QUERY_MAX_CHARS:
        return None, (
            f"[{tool}] ❌ query 过长（{len(text)} 字符）—— 上限 "
            f"{QUERY_MAX_CHARS} 字符，已拒绝 · query too long"
        )
    terms = text.split()
    if len(terms) > MAX_TERMS:
        return None, (
            f"[{tool}] ❌ query 切出 {len(terms)} 个词 —— 上限 {MAX_TERMS} 个"
            "（多词之间是 AND），已拒绝 · too many terms"
        )
    refusal = reject_sql_text(text)
    if refusal:
        return None, f"[{tool}] {refusal}"

    scope_text = str(scope or DEFAULT_SCOPE).strip().lower()
    if scope_text not in SCOPE_VALUES:
        return None, (
            f"[{tool}] ❌ 非法 scope: {scope!r}（可用：{'/'.join(SCOPE_VALUES)}；"
            f"缺省 {DEFAULT_SCOPE}）· invalid scope"
        )
    tier_text = str(tier or DEFAULT_TIER).strip().lower()
    if tier_text not in TIER_VALUES:
        return None, (
            f"[{tool}] ❌ 非法 tier: {tier!r}（可用：{'/'.join(TIER_VALUES)}；"
            f"缺省 {DEFAULT_TIER}）· invalid tier"
        )
    if scope_text == "shared" and tier_text not in ("any", "long_term"):
        return None, (
            f"[{tool}] ❌ scope=shared 只覆盖共享长期记忆（tier='long_term'）—— "
            f"tier={tier_text} 不适用；只接受 any / long_term（不静默忽略）· shared "
            "scope only serves long_term"
        )
    source_text = str(source or DEFAULT_SOURCE).strip().lower()
    if source_text not in SOURCE_VALUES:
        return None, (
            f"[{tool}] ❌ 非法 source: {source!r}（可用：{'/'.join(SOURCE_VALUES)}；"
            f"缺省 {DEFAULT_SOURCE}）· invalid source"
        )
    if source_text == "archive" and scope_text != "own":
        return None, (
            f"[{tool}] ❌ source=archive 只允许 own profile（scope=own）—— "
            f"scope={scope_text} 不支持归档检索 · archive search is own-profile only"
        )

    wanted = _parse_limit(limit)
    if wanted is None:
        return None, f"[{tool}] ❌ limit 必须是整数，得到 {limit!r}"
    if wanted < 1 or wanted > MAX_LIMIT:
        return None, (
            f"[{tool}] ❌ limit 越界（{wanted}）—— 必须在 1..{MAX_LIMIT} 之间，"
            "已拒绝，未夹取 · out of range, rejected"
        )
    return {
        "query": text,
        "terms": terms,
        "scope": scope_text,
        "tier": tier_text,
        "limit": wanted,
        "source": source_text,
    }, None


def fetch_search_hits(
    db_path: str,
    agent_profile: str,
    parsed: dict[str, Any],
    *,
    log_tag: str = "memory-search",
) -> tuple[int, list[dict]]:
    """只读执行一次 search（FTS 主索引 + LIKE 回退）· Shared by both search entrypoints.

    只读连接 ``mode=ro``，不写任何列。FTS 表缺失 / 表达式解析失败 ⇒ 整段回退纯 LIKE
    并在 stderr 留痕（``[log_tag]`` 前缀）；真正的库结构错误往外冒（由调用方报错）。
    """
    def _run(use_fts: bool) -> tuple[int, list[dict]]:
        _, count_sql, rows_sql, params = build_search_sql(
            agent_profile, scope=parsed["scope"], tier=parsed["tier"],
            terms=parsed["terms"], limit=parsed["limit"],
            source=parsed["source"], use_fts=use_fts,
        )
        fts_check = None
        if use_fts:
            fts_table, columns = _fts_target(parsed["source"])
            fts_check = (fts_table, build_fts_match_expression(parsed["terms"], columns))
        return _fetch_sync(
            db_path, count_sql, rows_sql, params, parsed["limit"],
            source=parsed["source"], fts_check=fts_check,
        )

    try:
        return _run(True)
    except FtsUnavailable as exc:
        # FTS 解析失败 / 无 FTS 表 / 无 fts5 模块 ⇒ 回退现有 LIKE（留痕），不崩。
        print(
            f"[{log_tag}] ⚠️ FTS 查询失败，回退现有 LIKE: {exc}",
            file=sys.stderr, flush=True,
        )
        try:
            return _run(False)
        except sqlite3.Error as exc2:
            print(
                f"[{log_tag}] ⚠️ 记忆库不可用或结构不匹配: {exc2}",
                file=sys.stderr, flush=True,
            )
            raise
    except sqlite3.Error as exc:
        print(
            f"[{log_tag}] ⚠️ 记忆库不可用或结构不匹配: {exc}",
            file=sys.stderr, flush=True,
        )
        raise


def create_memory_search_tool(
    backend_getter: Callable[[], Optional[MemoryBackend]],
    agent_profile: str,
) -> dict[str, Any]:
    """造一个**绑定调用者**的 memory_search 工具 · Build a caller-bound tool.

    Args:
        backend_getter: 返回当前 ``MemoryBackend``（或 ``None`` = 未接线）的可调用。
            与 ``remember`` 共用 ``tools/_memory_backend.py`` 的同一个 getter。
        agent_profile: 调用者归属（装配时注入，**不进** ``input_schema``）。
    """
    owner = str(agent_profile or "").strip()

    async def _handler(
        query: str = "",
        scope: str = DEFAULT_SCOPE,
        tier: str = DEFAULT_TIER,
        limit: int = DEFAULT_LIMIT,
        source: str = DEFAULT_SOURCE,
    ) -> str:
        """按关键词检索你自己的记忆（记忆内容只读 + 使用计量写入）。

        Args:
            query: 关键词（必填；多词空白分隔 = AND）
            scope: ``own``（缺省，只能查自己）| ``shared``（共享长期记忆）
            tier: ``any``（缺省）| ``short_term`` | ``decay`` | ``long_term``；仅 scope=own
            limit: 返回条数 1..20（缺省 5），越界直接拒绝
            source: ``active``（缺省，现役 memories）| ``archive``（已归档副本，仅 own）
        """
        # ── 1. 输入闸门（与 fact_store(action='search') 共用 parse_search_args）──
        parsed, error = parse_search_args(
            query, scope=scope, tier=tier, limit=limit, source=source,
        )
        if error is not None or parsed is None:
            return error or "[memory_search] ❌ 参数校验失败"

        # ── 2. 后端 · Backend（未接线 ≠ 无命中）─────────────────────────
        backend = backend_getter()
        if backend is None:
            return "[memory_search] ❌ 后端不可用 · backend not initialized"
        db_path = getattr(backend, "db_path", None)
        if not db_path:
            print(
                "[memory-search] ⚠️ 后端没有 db_path —— 无法执行只读查询",
                file=sys.stderr, flush=True,
            )
            return "[memory_search] ❌ 后端不可用 · backend has no db_path"

        # ── 3. 查询（只读连接；全部占位符绑定；FTS 主索引 + LIKE 回退）──────
        try:
            total, rows = fetch_search_hits(db_path, owner, parsed)
        except sqlite3.Error as exc:
            return (
                f"[memory_search] ❌ 记忆库不可用或结构不匹配：{exc}"
                " · memory db unavailable / schema mismatch"
            )

        # ── 4. 使用计量（best-effort；只对 active 命中；只动 last_accessed）──
        # archive 命中绝不写 last_accessed（也不重新激活归档行）。
        if parsed["source"] == "active":
            hit_ids = [int(row["id"]) for row in rows]
            if hit_ids:
                await _touch_hits(backend, hit_ids)

        return format_hits(
            caller=owner, query=parsed["query"], scope=parsed["scope"],
            tier=parsed["tier"], rows=rows, total=total, source=parsed["source"],
        )

    tool = dict(MEMORY_SEARCH_TOOL_DEF_TEMPLATE)
    tool["handler"] = _handler
    return tool


# ── 工具定义 · Tool definition ──────────────────────────────────────────

#: 工具定义模板（``handler`` 由 :func:`create_memory_search_tool` 绑定）·
#: Definition template; the handler is bound per profile.
MEMORY_SEARCH_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "memory_search",
    # ── 动作级策略 · Per-action policy ────────────────────────────────────
    # 单动作（关键词检索）· 只读 ⇒ 汇总回合也给。
    # 🔴 风险档仍是 ``read_only``（#535）：只读的是**记忆内容**（predicate / object /
    #    confidence / evidence_count / status 一律不写）；命中后唯一写入是
    #    ``last_accessed`` 使用计量（best-effort、独立写连接、失败不影响结果）——
    #    计量不是内容写，也不该挡掉汇总回合。
    # 🔴 ``conditional=True``：本工具按 Profile 装配（要在装配处绑定调用者归属），
    #    基座注册表里没有它 —— 声明先于注册出现在进程里是**设计**，不是漂移
    #    （同 ``session_search`` / ``remember``；防漂移守卫判据 ④）。
    "policy": declare(
        tool="memory_search",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
        conditional=True,
    ),
    "description": (
        "按关键词检索记忆（**记忆内容只读** + 使用计量写入）· Read-only memory content search with usage metering.\\n\\n"
        "WHEN TO USE:\\n"
        "- 注入块末尾出现「另有 N 条未注入 → 用 memory_search(query=…) 检索」时，"
        "用关键词把未注入的记忆查回来\\n"
        "- 需要引用「我之前记过的某条经验」时先查，而不是猜\\n"
        "- 先看常驻注入块；一次 1–2 个查询，不要每轮反复刷\\n\\n"
        "SCOPE:\\n"
        "- scope=own（缺省）—— 只查**你自己**（agent_profile 由装配绑定，模型不能指定）\\n"
        "- scope=shared —— 只查跨 Agent 共享的长期记忆（is_shared=1 · tier=long_term）；"
        "tier 只接受 any / long_term\\n"
        "- 信号行（category='signal'）不召回 —— 它们走信号游标读模型\\n"
        "- 归属绑定是**默认范围，不是权限边界**：有 db_query 的模型仍可读整张表\\n\\n"
        "SOURCE:\\n"
        "- source=active（缺省）—— 现役 memories（FTS 主索引 memories_fts：predicate / "
        "object / keywords 三列）\\n"
        "- source=archive —— 已归档副本 memory_archive（FTS 索引 memory_archive_fts："
        "predicate / object）；**只允许 scope=own**；"
        "命中带 original_id / archived_reason / archived_at；"
        "只读、**不重新激活**、不写 last_accessed\\n\\n"
        "QUERY:\\n"
        "- 必填；≤ 200 字符；按空白切词 ≤ 8 个，多词之间是 **AND**\\n"
        "- 词项先走 FTS5 MATCH（每词加引号转义 + 前缀通配；命中面 predicate / object / "
        "已确认 keywords）；FTS5 用默认 unicode61 分词（中文整段成词、无子串语义） ⇒ "
        "同一条 SQL 里并上原有子串 LIKE 保底（ASCII 不区分大小写；% / _ / "
        "\\\\ 按字面匹配）；FTS 不可用或解析失败自动整段回退 LIKE（stderr 留痕）\\\\n"
        "- 不传 SQL：本工具不接受 SQL 文本 / 库路径 / 表名\\n\\n"
        "TIER（仅 scope=own）: any（缺省）| short_term | decay | long_term\\n"
        "LIMIT: 1..20（缺省 5），越界直接报错（不夹取）\\n\\n"
        "OUTPUT:\\n"
        "- 每条带 id / scope / tier / category / predicate / object 片段 / confidence / "
        "trust_score / evidence_count / updated_at / agent_profile（谁写的），第二行是 "
        "keywords（已确认关键词，空 = 未确认/未转正）与 entities（关联实体名）；"
        "archive 命中改带 original_id / archived_reason / archived_at。"
        "object 截 200 字符并标「已截断」\\n"
        "- 单次总输出 ≤ 4000 字符；命中数超过 limit 时明说「另有 N 条命中未列出」\\n"
        "- 无命中也明确回「无命中 + 建议」；后端未接线 / 库结构不匹配一律明确报错\\n\\n"
        "USAGE METERING:\\n"
        "- **active** 命中后**只**把命中行的 last_accessed 更新为当前时间（使用计量，"
        "best-effort）；source=archive 命中绝不写\\n"
        "记忆内容（predicate / object / confidence / evidence_count / status）"
        "与其 updated_at 一律不改\\n\\n"
        "NOT FOR:\\n"
        "- 任意 SQL —— 用 db_query（memory 库在它的白名单里）\\n"
        "- 找历史对话 —— 用 session_search\\n"
        "- 写记忆 —— 用 remember（自有长期）或 write_signal（广播）"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "关键词（必填；空白分隔多词 = AND；≤ 200 字符、≤ 8 个词）· "
                    "Keywords (whitespace = AND)"
                ),
            },
            "scope": {
                "type": "string",
                "enum": list(SCOPE_VALUES),
                "default": DEFAULT_SCOPE,
                "description": (
                    "可见范围：own（缺省，只查自己）| shared（共享长期记忆）· "
                    "Visibility scope"
                ),
            },
            "tier": {
                "type": "string",
                "enum": list(TIER_VALUES),
                "default": DEFAULT_TIER,
                "description": (
                    "层级收窄（仅 scope=own）：any（缺省）| short_term | decay | long_term；"
                    "scope=shared 只接受 any / long_term · Tier filter (own scope only)"
                ),
            },
            "limit": {
                "type": "integer",
                "default": DEFAULT_LIMIT,
                "minimum": 1,
                "maximum": MAX_LIMIT,
                "description": (
                    f"返回条数 1..{MAX_LIMIT}（缺省 {DEFAULT_LIMIT}），越界直接拒绝 · "
                    "Max hits"
                ),
            },
            "source": {
                "type": "string",
                "enum": list(SOURCE_VALUES),
                "default": DEFAULT_SOURCE,
                "description": (
                    "检索来源：active（缺省，现役 memories）| archive（已归档副本，"
                    "仅 scope=own；返回 original_id / archived_reason / archived_at，"
                    "不重新激活）· Where to search"
                ),
            },
        },
        "required": ["query"],
    },
}
