"""memory_search — 按调用者归属、内容只读的记忆检索 · Caller-bound content-read-only memory search.

Design: docs/design/memory-retrieval-governance.md §2.2（#534 · D2–D7）/ §2.3.2（#535）

两级读模型（§2.1）的第二级：常驻注入块是「稳定前缀」，本工具是回合内显式召回的
出口 —— 注入块出现 ``另有 N 条未注入`` 时，模型用关键词把未注入的记忆查回来。

四条纪律：

① **归属闭包持有** —— ``agent_profile`` 不进 ``input_schema``，模型不能给自己扩权；
   ``scope=own`` 只查自己（``scope='user'`` 与 ``scope='agent'`` 两种行都算），
   ``scope=shared`` 只读 ``is_shared=1`` 的共享长期行（设计上就是跨 profile 可见）。
② **记忆内容只读 + 使用计量写入**（#535）—— 查询连接 ``mode=ro``；
   ``content`` / ``predicate`` / ``object`` / ``confidence`` / ``evidence_count`` /
   ``updated_at`` / ``status`` 一概不写。唯一的写入是命中后 best-effort 的
   :func:`_touch_hits` → ``backend.touch_accessed(ids)``：**只更新命中行的
   ``last_accessed``**，走后端独立写连接，失败只记一条 warning、不影响召回结果。
③ **过滤与排序与注入器同源** —— 排序键引用 ``MEMORY_ORDER_BY`` 单一常量；共享长期段
   直接复用 ``MemoryInjector._shared_long_filter(None)``；两个 scope 都排除
   ``category='signal'`` 的广播信封（JSON 信封不是可召回的知识）。
④ **参数非法一律明确报错** —— 不静默降级成「无过滤」，也不静默夹取 ``limit``。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .session_search import reject_sql_text
from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

from ..context.injector import MemoryInjector
from ..memory_backend import MEMORY_ORDER_BY, MemoryBackend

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

#: 截断标注（不静默丢字）· Truncation marker for clipped objects.
_CLIPPED_MARK = "（已截断）"


def _escape_like(term: str) -> str:
    """把 ``%`` / ``_`` / ``\\`` 转义成字面量（配合 ``ESCAPE '\\'``）· Escape LIKE wildcards."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def build_search_sql(
    agent_profile: str,
    *,
    scope: str,
    tier: str,
    terms: Sequence[str],
    limit: int,
) -> tuple[str, str, str, list[Any]]:
    """组装 WHERE / COUNT / 命中查询（全部占位符绑定）· Compose SQL with bound params.

    Returns:
        ``(where_sql, count_sql, rows_sql, params)`` —— params 顺序与各 SQL 的占位符一致
        （``rows_sql`` 的 ``LIMIT ?`` 由调用方追加）。
    """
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
    for term in terms:
        pattern = f"%{_escape_like(term)}%"
        predicate += " AND (predicate LIKE ? ESCAPE '\\' OR object LIKE ? ESCAPE '\\')"
        params.extend((pattern, pattern))

    where_sql = f"WHERE {predicate}"
    count_sql = f"SELECT COUNT(*) AS n FROM memories {where_sql}"
    rows_sql = (
        "SELECT id, agent_profile, category, predicate, object, tier,"
        " confidence, evidence_count, updated_at, is_shared"
        f" FROM memories {where_sql} ORDER BY {MEMORY_ORDER_BY} LIMIT ?"
    )
    return where_sql, count_sql, rows_sql, params


def _fetch_sync(
    db_path: str,
    count_sql: str,
    rows_sql: str,
    params: Sequence[Any],
    limit: int,
) -> tuple[int, list[dict]]:
    """只读连接（``mode=ro``）跑计数 + 命中 · Read-only fetch.

    🔴 连接级只读：即使查询拼错，这个连接也写不了任何列（只读是连接事实，不是承诺）。
    使用计量写入（``last_accessed``）不走这条连接 —— 见 :func:`_touch_hits`。
    """
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        total_row = conn.execute(count_sql, list(params)).fetchone()
        total = int(total_row["n"]) if total_row else 0
        fetched = conn.execute(rows_sql, [*params, limit]).fetchall()
        return total, [dict(row) for row in fetched]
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


def _hit_line(index: int, row: dict, scope: str) -> str:
    """格式化一条命中（带 id 可引用）· Format one hit."""
    head = (
        f"{index}. [{scope} · {row['tier']} · {row['category']} · id={row['id']}"
        f" · profile={row['agent_profile']}"
    )
    if row.get("is_shared"):
        head += " · shared"
    head += "]"
    updated = str(row.get("updated_at") or "")[:10] or "-"
    conf = float(row.get("confidence") or 0.0)
    ev = row.get("evidence_count")
    return (
        f"{head} {row['predicate']}: {_clip_object(row['object'])}"
        f"（conf {conf:.2f} · ev {ev if ev is not None else 0} · {updated}）"
    )


def _header(
    *,
    caller: str,
    query: str,
    scope: str,
    tier: str,
    shown: int,
    total: int,
) -> str:
    """首行：参数回显 + 命中数（截断时带精确的「另有 N 条命中未列出」）· Lead line."""
    head = (
        f'🔎 memory_search · caller={caller} · query="{query}"'
        f" · scope={scope} · tier={tier} · 命中 {shown} 条"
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
) -> str:
    """组装最终输出（总长 ≤ 4000 字符；裁剪一律明说）· Compose the output."""
    if not rows:
        return "\n".join([
            _header(caller=caller, query=query, scope=scope, tier=tier, shown=0, total=0),
            "（无命中 · no matches —— 换关键词 / 试试 scope=shared / 去掉 tier 过滤）",
        ])

    blocks = [_hit_line(i, row, scope) for i, row in enumerate(rows, start=1)]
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
            shown=len(kept), total=total,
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
    ) -> str:
        """按关键词检索你自己的记忆（记忆内容只读 + 使用计量写入）。

        Args:
            query: 关键词（必填；多词空白分隔 = AND）
            scope: ``own``（缺省，只能查自己）| ``shared``（共享长期记忆）
            tier: ``any``（缺省）| ``short_term`` | ``decay`` | ``long_term``；仅 scope=own
            limit: 返回条数 1..20（缺省 5），越界直接拒绝
        """
        # ── 1. 输入闸门 · Input gates ──────────────────────────────────
        text = str(query or "").strip()
        if not text:
            return (
                "[memory_search] ❌ query 不能为空 · query is required"
                '（用法：query="关键词1 关键词2"，多词 AND；scope=own|shared）'
            )
        if len(text) > QUERY_MAX_CHARS:
            return (
                f"[memory_search] ❌ query 过长（{len(text)} 字符）—— 上限 "
                f"{QUERY_MAX_CHARS} 字符，已拒绝 · query too long"
            )
        terms = text.split()
        if len(terms) > MAX_TERMS:
            return (
                f"[memory_search] ❌ query 切出 {len(terms)} 个词 —— 上限 {MAX_TERMS} 个"
                "（多词之间是 AND），已拒绝 · too many terms"
            )
        refusal = reject_sql_text(text)
        if refusal:
            return f"[memory_search] {refusal}"

        scope_text = str(scope or DEFAULT_SCOPE).strip().lower()
        if scope_text not in SCOPE_VALUES:
            return (
                f"[memory_search] ❌ 非法 scope: {scope!r}（可用：{'/'.join(SCOPE_VALUES)}；"
                f"缺省 {DEFAULT_SCOPE}）· invalid scope"
            )
        tier_text = str(tier or DEFAULT_TIER).strip().lower()
        if tier_text not in TIER_VALUES:
            return (
                f"[memory_search] ❌ 非法 tier: {tier!r}（可用：{'/'.join(TIER_VALUES)}；"
                f"缺省 {DEFAULT_TIER}）· invalid tier"
            )
        if scope_text == "shared" and tier_text not in ("any", "long_term"):
            return (
                "[memory_search] ❌ scope=shared 只覆盖共享长期记忆（tier='long_term'）—— "
                f"tier={tier_text} 不适用；只接受 any / long_term（不静默忽略）· shared "
                "scope only serves long_term"
            )

        wanted = _parse_limit(limit)
        if wanted is None:
            return f"[memory_search] ❌ limit 必须是整数，得到 {limit!r}"
        if wanted < 1 or wanted > MAX_LIMIT:
            return (
                f"[memory_search] ❌ limit 越界（{wanted}）—— 必须在 1..{MAX_LIMIT} 之间，"
                "已拒绝，未夹取 · out of range, rejected"
            )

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

        # ── 3. 查询（只读连接；全部占位符绑定）──────────────────────────
        _, count_sql, rows_sql, params = build_search_sql(
            owner, scope=scope_text, tier=tier_text, terms=terms, limit=wanted,
        )
        try:
            total, rows = _fetch_sync(db_path, count_sql, rows_sql, params, wanted)
        except sqlite3.Error as exc:
            print(
                f"[memory-search] ⚠️ 记忆库不可用或结构不匹配: {exc}",
                file=sys.stderr, flush=True,
            )
            return (
                f"[memory_search] ❌ 记忆库不可用或结构不匹配：{exc}"
                " · memory db unavailable / schema mismatch"
            )

        # ── 4. 使用计量（best-effort，只在命中后；只动 last_accessed）────
        hit_ids = [row["id"] for row in rows]
        if hit_ids:
            await _touch_hits(backend, hit_ids)

        return format_hits(
            caller=owner, query=text, scope=scope_text, tier=tier_text,
            rows=rows, total=total,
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
        "QUERY:\\n"
        "- 必填；≤ 200 字符；按空白切词 ≤ 8 个，多词之间是 **AND**\\n"
        "- 每个词在 predicate 或 object 上做子串匹配（ASCII 不区分大小写）；"
        "% / _ / \\\\ 按字面匹配\\n"
        "- 不传 SQL：本工具不接受 SQL 文本 / 库路径 / 表名\\n\\n"
        "TIER（仅 scope=own）: any（缺省）| short_term | decay | long_term\\n"
        "LIMIT: 1..20（缺省 5），越界直接报错（不夹取）\\n\\n"
        "OUTPUT:\\n"
        "- 每条带 id / scope / tier / category / predicate / object 片段 / confidence / "
        "evidence_count / updated_at / agent_profile（谁写的）；object 截 200 字符并标"
        "「已截断」\\n"
        "- 单次总输出 ≤ 4000 字符；命中数超过 limit 时明说「另有 N 条命中未列出」\\n"
        "- 无命中也明确回「无命中 + 建议」；后端未接线 / 库结构不匹配一律明确报错\\n\\n"
        "USAGE METERING:\\n"
        "- 命中后**只**把命中行的 last_accessed 更新为当前时间（使用计量，best-effort）；"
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
        },
        "required": ["query"],
    },
}
