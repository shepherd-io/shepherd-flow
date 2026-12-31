"""fact_store — caller-bound 的 Fact Store 工具（检索 / 实体 / 关系 / 历史 / 反馈 / 关键词）.

设计 · Design: docs/design/memory-retrieval-governance.md §7.10（0.9.0 M4）/
《0.9.0 · 记忆检索与 Fact Store 设计》§二、§二·补。

与 ``memory_search`` 同形：**装配时绑定 ``agent_profile``**，不进 ``input_schema`` ——
模型不能给自己扩权、也不能替别的 profile 写。**按 Profile 装配**（条件工具
``conditional=True``，不进基座注册表；``core/loop.py::_register_fact_store`` 懒 import
+ 注册），所以声明先于注册出现在进程里是设计，不是漂移。

三条边界：

① **只读与安全写分离** —— ``search`` / ``probe`` / ``related`` / ``history`` /
   ``entities`` 用 ``mode=ro`` 只读连接，**零写入**（连 ``last_accessed`` 也不写：
   使用计量由 ``memory_search`` 负责）。``feedback`` / ``keywords`` 只作用于本 profile
   的 **active** 行；``add`` / ``update`` / ``forget`` **委托 ``remember`` 处理器**
   （同一写路径、不复制 SQL，``forget`` 只归档不物理删除）。
② **敏感边界** = 本 profile 的 own（``agent_profile = caller``）与
   ``is_shared = 1 AND tier = 'long_term'`` 的 shared；**不返回** ``category='signal'``
   的广播信封；history 只回本 profile 的归档副本。
③ **输出明确 ``keywords``** —— 空列表即「缺失 / 未确认」，模型可用 ``action='keywords'``
   补写；本工具**不改 fact 正文**（``predicate`` / ``object`` / ``confidence`` /
   ``evidence_count`` / ``status`` 都不动）。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from ._memory_backend import default_backend_getter as _shared_backend_getter
from .memory_search import (
    DEFAULT_LIMIT as SEARCH_DEFAULT_LIMIT,
    MAX_OUTPUT_CHARS,
    _clip_object,
    _detail_line,
    _normalize_row,
    _parse_limit,
    _query_entities,
    fetch_search_hits,
    format_hits,
    parse_search_args,
)
from .tool_policy import (
    CLASS_EXECUTE,
    CLASS_READ,
    RISK_READ_ONLY,
    RISK_SAFE_WRITE,
    declare,
)

from ..config_loader import load_config_value
from ..memory_backend import (
    MemoryBackend,
    keyword_policy_defaults,
    norm,
    validate_keywords,
)

#: 本工具的动作面（``input_schema`` 的 enum 与 policy 的 actions 必须同增同减）
ACTIONS: tuple[str, ...] = (
    "search", "probe", "related", "history", "entities",
    "feedback", "keywords", "add", "update", "forget",
)
READ_ACTIONS: tuple[str, ...] = ("search", "probe", "related", "history", "entities")
WRITE_ACTIONS: tuple[str, ...] = ("feedback", "keywords", "add", "update", "forget")

#: 各动作的 ``limit`` 边界（越界直接拒绝，不静默夹取）
PROBE_DEFAULT_LIMIT, PROBE_MAX_LIMIT = 10, 20
RELATED_DEFAULT_LIMIT, RELATED_MAX_LIMIT = 5, 20
ENTITIES_DEFAULT_LIMIT, ENTITIES_MAX_LIMIT = 20, 50

#: feedback ``reason`` 上限（超长拒绝，不静默截断）
REASON_MAX_CHARS = 500

#: 事实行排序键（同实体的其他 facts / probe 关联 facts）· Relevance order.
FACT_ORDER_BY = "m.trust_score DESC, m.confidence DESC, m.updated_at DESC, m.id DESC"

#: ``memories`` 行输出列（读取字段固定，不 ``SELECT *``）
_FACT_FIELDS: tuple[str, ...] = (
    "id", "agent_profile", "scope", "category", "predicate", "object", "tier",
    "confidence", "evidence_count", "status", "superseded_by", "is_shared",
    "keywords", "trust_score", "expires_at", "created_at", "updated_at",
)


def _fact_select(alias: str = "") -> str:
    """按别名拼出固定列清单（``m.`` / 空）."""
    prefix = f"{alias}." if alias else ""
    return ", ".join(f"{prefix}{col}" for col in _FACT_FIELDS)


def _visibility(
    owner: str, alias: str = "", *, include_archived_own: bool = False,
) -> tuple[str, list[Any]]:
    """可见性过滤：本 profile own + shared long_term；排除 signal。

    ``include_archived_own=True`` 只给 ``related`` / ``history`` 用（本 profile 的归档行
    仍可追溯 lineage）；默认只回 active 行（检索 / 探测不召回 archived）。
    """
    prefix = f"{alias}." if alias else ""
    active = f"{prefix}status = 'active'"
    own = f"({prefix}agent_profile = ?"
    own += "" if include_archived_own else f" AND {active}"
    own += ")"
    shared = (
        f"({prefix}is_shared = 1 AND {prefix}tier = 'long_term' AND {prefix}status = 'active')"
    )
    return f"({own} OR {shared}) AND {prefix}category <> 'signal'", [owner]


def _connect_ro(db_path: str) -> sqlite3.Connection:
    """连接级只读（``mode=ro``）：这个连接写不了任何列 · Read-only connection."""
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    return conn


def _keyword_limit(agent_profile: str) -> int:
    """显式 ``keywords`` 条数上限 —— 唯一真源 ``memory.keywords.max``（默认 12）."""
    try:
        value = int(load_config_value("memory.keywords.max", agent=agent_profile))
    except (ValueError, TypeError):
        value = keyword_policy_defaults()[1]
    return max(1, value)


def _fmt_list(values: Any) -> str:
    items = [str(v) for v in (values or []) if str(v)]
    return "、".join(items) if items else "-"


def _resolve_limit(
    limit: Any, *, default: int, maximum: int,
) -> tuple[int, Optional[str]]:
    """各动作的 ``limit`` 解析：缺省 ⇒ default；非法 / 越界 ⇒ 明确报错（不夹取）."""
    if limit is None:
        return default, None
    wanted = _parse_limit(limit)
    if wanted is None:
        return 0, f"[fact_store] ❌ limit 必须是整数，得到 {limit!r}"
    if wanted < 1 or wanted > maximum:
        return 0, (
            f"[fact_store] ❌ limit 越界（{wanted}）—— 必须在 1..{maximum} 之间，"
            "已拒绝，未夹取 · out of range, rejected"
        )
    return wanted, None


def _require_fact_id(value: Any) -> tuple[Optional[int], Optional[str]]:
    """``fact_id`` 必须是正整数（bool / 小数 / 非数字一律拒绝）."""
    fid = _parse_limit(value)
    if fid is None or fid < 1:
        return None, f"[fact_store] ❌ fact_id 必须是正整数，得到 {value!r}"
    return fid, None


def _fact_line(index: int, row: dict) -> str:
    """格式化一条事实（带 id / status / scope / tier / category / trust）."""
    shared = " · shared" if row.get("is_shared") else ""
    status = row.get("status") or "active"
    updated = str(row.get("updated_at") or "")[:10] or "-"
    conf = float(row.get("confidence") or 0.0)
    trust_raw = row.get("trust_score")
    trust = 0.5 if trust_raw is None else float(trust_raw)
    ev = row.get("evidence_count")
    head = (
        f"{index}. [id={row['id']} · {status} · {row.get('scope') or 'agent'}"
        f" · {row.get('tier') or '-'} · {row.get('category') or '-'}"
        f" · profile={row.get('agent_profile') or '-'}{shared}]"
    )
    return (
        f"{head} {row.get('predicate')}: {_clip_object(row.get('object'))}"
        f"（conf {conf:.2f} · trust {trust:.2f} · ev {ev if ev is not None else 0}"
        f" · {updated}）"
        f"\n{_detail_line(row)}"
    )


def _archive_line(index: int, row: dict) -> str:
    """格式化一条 ``memory_archive`` 归档副本 · One archive copy line."""
    conf = float(row.get("confidence") or 0.0)
    ev = row.get("evidence_count")
    return (
        f"{index}. [archive id={row['id']} · original_id={row.get('original_id')}"
        f" · archived {str(row.get('archived_at') or '-')[:19]}"
        f" · reason={row.get('archived_reason') or '-'}]"
        f" {row.get('predicate')}: {_clip_object(row.get('object'))}"
        f"（conf {conf:.2f} · ev {ev if ev is not None else 0}）"
    )


def _compose(head: str, blocks: Sequence[str], tail: str) -> str:
    """按 ``MAX_OUTPUT_CHARS`` 预算拼装输出（裁剪一律明说）· Bound the output."""
    lines = [head]
    budget = MAX_OUTPUT_CHARS - len(head) - len(tail) - 2
    shown = 0
    for block in blocks:
        cost = len(block) + 1
        if cost > budget:
            break
        lines.append(block)
        budget -= cost
        shown += 1
    if shown < len(blocks):
        lines.append(
            f"（总输出已达 {MAX_OUTPUT_CHARS} 字符上限，已截断：仅显示前 {shown} 条"
            " · output truncated）"
        )
    lines.append(tail)
    return "\n".join(lines)


def _normalize_facts(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> list[dict]:
    """dict 化 + 补齐 keywords / trust_score / entities（复用 memory_search 口径）."""
    dicts = [dict(row) for row in rows]
    entities = _query_entities(conn, [int(row["id"]) for row in dicts])
    return [_normalize_row(d, source="active", entities=entities) for d in dicts]


def _load_fact(
    conn: sqlite3.Connection, owner: str, fact_id: int, *,
    include_archived_own: bool = True,
) -> Optional[dict]:
    """按 id 取一条可见事实（含 entities）."""
    where, params = _visibility(owner, "", include_archived_own=include_archived_own)
    row = conn.execute(
        f"SELECT {_fact_select()} FROM memories WHERE id = ? AND {where}",
        [fact_id, *params],
    ).fetchone()
    if row is None:
        return None
    facts = _normalize_facts(conn, [row])
    return facts[0]


def _load_facts_by_ids(
    conn: sqlite3.Connection, owner: str, ids: Sequence[int], *,
    include_archived_own: bool = True,
) -> dict[int, dict]:
    """批量按 id 取可见事实（link 邻居 / 详情展示用）."""
    unique = sorted({int(i) for i in ids})
    if not unique:
        return {}
    marks = ",".join("?" for _ in unique)
    where, params = _visibility(owner, "", include_archived_own=include_archived_own)
    rows = conn.execute(
        f"SELECT {_fact_select()} FROM memories WHERE id IN ({marks}) AND {where}",
        [*unique, *params],
    ).fetchall()
    out: dict[int, dict] = {}
    for fact in _normalize_facts(conn, rows):
        out[int(fact["id"])] = fact
    return out


def _entity_links(conn: sqlite3.Connection, fact_id: int) -> list[int]:
    """该事实关联的 entity_id 列表."""
    rows = conn.execute(
        "SELECT entity_id FROM memory_entity_links WHERE memory_id = ? ORDER BY entity_id",
        (fact_id,),
    ).fetchall()
    return [int(r["entity_id"]) for r in rows]


def _fact_links(conn: sqlite3.Connection, fact_id: int) -> list[sqlite3.Row]:
    """``memory_links`` 里与该事实相邻的全部边（child 或 parent）."""
    return conn.execute(
        "SELECT child_id, parent_id, relation, created_at FROM memory_links"
        " WHERE child_id = ? OR parent_id = ? ORDER BY relation, child_id, parent_id",
        (fact_id, fact_id),
    ).fetchall()


def _link_lines(links: Sequence[sqlite3.Row], facts: dict[int, dict], fact_id: int) -> list[str]:
    """把边渲染成 parents / children 两组的可读行（1 层，不递归）."""
    parents: list[tuple[str, int]] = []
    children: list[tuple[str, int]] = []
    for link in links:
        child_id, parent_id = int(link["child_id"]), int(link["parent_id"])
        relation = str(link["relation"])
        if child_id == fact_id:
            parents.append((relation, parent_id))
        if parent_id == fact_id:
            children.append((relation, child_id))

    def _describe(neighbor: int) -> str:
        fact = facts.get(neighbor)
        if fact is None:
            return f"id={neighbor}（不在可见范围 / 已不在 memories）"
        status = fact.get("status") or "active"
        return (
            f"id={neighbor}（status={status} · {fact.get('predicate')}:"
            f" {_clip_object(fact.get('object'))}）"
        )

    lines: list[str] = []
    for relation, neighbor in parents:
        lines.append(f" - fact --{relation}--> parent {_describe(neighbor)}")
    for relation, neighbor in children:
        lines.append(f" - child {_describe(neighbor)} --{relation}--> fact")
    return lines


# ── 只读动作 · Read-only actions ─────────────────────────────────────────


def _probe(conn: sqlite3.Connection, owner: str, entity: str, limit: int) -> Optional[dict]:
    """按实体规范名 / 别名精确匹配（``norm``：strip + casefold + 空白折叠）."""
    key = norm(entity)
    if not key:
        return None
    row = conn.execute(
        "SELECT entity_id, canonical_name, norm_name, kind FROM memory_entities"
        " WHERE agent_profile = ? AND norm_name = ?",
        (owner, key),
    ).fetchone()
    matched_by = "canonical"
    if row is None:
        row = conn.execute(
            "SELECT e.entity_id, e.canonical_name, e.norm_name, e.kind"
            " FROM memory_entity_aliases a"
            " JOIN memory_entities e ON e.entity_id = a.entity_id"
            " WHERE a.agent_profile = ? AND a.norm_alias = ?",
            (owner, key),
        ).fetchone()
        matched_by = "alias"
    if row is None:
        return None
    entity_id = int(row["entity_id"])
    aliases = [
        str(r["alias"])
        for r in conn.execute(
            "SELECT alias FROM memory_entity_aliases"
            " WHERE entity_id = ? AND agent_profile = ? ORDER BY alias",
            (entity_id, owner),
        ).fetchall()
    ]
    where, params = _visibility(owner, "m")
    where += (
        " AND m.id IN (SELECT l.memory_id FROM memory_entity_links l"
        " WHERE l.entity_id = ?)"
    )
    params = [*params, entity_id]
    total_row = conn.execute(
        f"SELECT COUNT(*) AS n FROM memories m WHERE {where}", params
    ).fetchone()
    total = int(total_row["n"]) if total_row else 0
    rows = conn.execute(
        f"SELECT {_fact_select('m')} FROM memories m WHERE {where}"
        f" ORDER BY {FACT_ORDER_BY} LIMIT ?",
        [*params, limit],
    ).fetchall()
    return {
        "entity": {
            "entity_id": entity_id,
            "canonical_name": row["canonical_name"],
            "kind": row["kind"],
            "aliases": aliases,
        },
        "matched_by": matched_by,
        "total": total,
        "facts": _normalize_facts(conn, rows),
    }


def _run_probe(conn: sqlite3.Connection, owner: str, entity: Any, limit: int) -> str:
    entity_text = str(entity or "").strip()
    if not entity_text:
        return (
            "[fact_store] ❌ probe 需要 entity（实体规范名或别名）· entity is required"
            "（不知道实体名可先 action=entities 列出本 profile 的实体）"
        )
    result = _probe(conn, owner, entity_text, limit)
    if result is None:
        return (
            f'🧠 fact_store · action=probe · caller={owner} · entity="{entity_text}"\n'
            f"（无命中 · 本 profile 没有规范名 / 别名匹配「{entity_text}」的实体 ——"
            " 可先用 action=entities 看现有实体；只做 norm 精确匹配，不做模糊匹配）"
        )
    ent = result["entity"]
    hidden = max(0, int(result["total"]) - len(result["facts"]))
    hidden_note = f"（另有 {hidden} 条未列出）" if hidden else ""
    head = (
        f'🧠 fact_store · action=probe · caller={owner} · entity="{entity_text}"'
        f" → canonical={ent['canonical_name']}（matched_by={result['matched_by']}"
        f" · kind={ent['kind']} · aliases: {_fmt_list(ent['aliases'])}"
        f" · facts {result['total']}）{hidden_note}"
    )
    blocks = [_fact_line(i, row) for i, row in enumerate(result["facts"], start=1)]
    if not blocks:
        blocks = [f"（该实体暂无可见的 active facts · entity_id={ent['entity_id']}）"]
    tail = "↳ 可按 id 看 related / history；keywords 为空 = 未确认（action=keywords 可补写）"
    return _compose(head, blocks, tail)


def _same_entity_facts(
    conn: sqlite3.Connection, owner: str, fact_id: int,
    entity_ids: Sequence[int], limit: int,
) -> tuple[int, list[dict]]:
    """同实体（``memory_entity_links``）的其他可见 active 事实."""
    ids = sorted({int(e) for e in entity_ids})
    if not ids:
        return 0, []
    marks = ",".join("?" for _ in ids)
    where, params = _visibility(owner, "m")
    where = f"{where} AND m.id <> ? AND l.entity_id IN ({marks})"
    base = (
        "FROM memories m JOIN memory_entity_links l ON l.memory_id = m.id"
        f" WHERE {where}"
    )
    query_params = [*params, fact_id, *ids]
    total_row = conn.execute(
        f"SELECT COUNT(DISTINCT m.id) AS n {base}", query_params
    ).fetchone()
    total = int(total_row["n"]) if total_row else 0
    rows = conn.execute(
        f"SELECT DISTINCT {_fact_select('m')} {base}"
        f" ORDER BY {FACT_ORDER_BY} LIMIT ?",
        [*query_params, limit],
    ).fetchall()
    return total, _normalize_facts(conn, rows)


def _run_related(
    conn: sqlite3.Connection, owner: str, fact_id: Any, limit: int,
) -> str:
    fid, err = _require_fact_id(fact_id)
    if err is not None or fid is None:
        return err or "[fact_store] ❌ fact_id 非法"
    fact = _load_fact(conn, owner, fid)
    if fact is None:
        return (
            f"[fact_store] ❌ fact_id={fid} 不存在或不在可见范围"
            "（本 profile own / shared long_term）· fact not visible"
        )
    entity_ids = _entity_links(conn, fid)
    links = _fact_links(conn, fid)
    neighbor_ids = [
        int(link["parent_id"]) if int(link["child_id"]) == fid else int(link["child_id"])
        for link in links
    ]
    neighbors = _load_facts_by_ids(conn, owner, neighbor_ids)
    same_total, same_facts = _same_entity_facts(conn, owner, fid, entity_ids, limit)

    head = f"🧠 fact_store · action=related · caller={owner} · fact_id={fid}"
    blocks: list[str] = [_fact_line(1, fact)]
    blocks.append(f"entities: {_fmt_list(fact.get('entities') or [])}")
    if links:
        blocks.append(f"memory_links（1 层 · {len(links)} 条）:")
        blocks.extend(_link_lines(links, neighbors, fid))
    else:
        blocks.append("memory_links（1 层）: -")
    hidden = max(0, same_total - len(same_facts))
    hidden_note = f"（另有 {hidden} 条未列出）" if hidden else ""
    blocks.append(f"同实体其他 facts（{same_total} 条）{hidden_note}:")
    if same_facts:
        blocks.extend(_fact_line(i, row) for i, row in enumerate(same_facts, start=1))
    else:
        blocks.append(" -")
    tail = "↳ 关系只展开 1 层（不递归）；按 id 可看 history / feedback"
    return _compose(head, blocks, tail)


def _run_history(conn: sqlite3.Connection, owner: str, fact_id: Any) -> str:
    fid, err = _require_fact_id(fact_id)
    if err is not None or fid is None:
        return err or "[fact_store] ❌ fact_id 非法"
    fact = _load_fact(conn, owner, fid)
    archive_rows = conn.execute(
        "SELECT id, original_id, agent_profile, category, predicate, object, tier,"
        " confidence, evidence_count, archived_reason, archived_at, is_shared"
        " FROM memory_archive WHERE original_id = ? AND agent_profile = ?"
        " ORDER BY archived_at DESC, id DESC",
        (fid, owner),
    ).fetchall()
    if fact is None and not archive_rows:
        return (
            f"[fact_store] ❌ fact_id={fid} 不存在或不在可见范围"
            "（本 profile own / shared long_term）· fact not visible"
        )
    links = _fact_links(conn, fid)
    neighbor_ids = [
        int(link["parent_id"]) if int(link["child_id"]) == fid else int(link["child_id"])
        for link in links
    ]
    neighbors = _load_facts_by_ids(conn, owner, neighbor_ids)
    entities = _query_entities(conn, [fid]).get(fid, [])

    head = f"🧠 fact_store · action=history · caller={owner} · fact_id={fid}"
    blocks: list[str] = ["CURRENT:"]
    if fact is not None:
        current = _fact_line(1, fact)
        superseded = fact.get("superseded_by")
        blocks.append(
            f"{current}\n   status: {fact.get('status') or 'active'}"
            f" · superseded_by: {superseded if superseded is not None else '-'}"
            f" · expires_at: {fact.get('expires_at') or '-'}"
        )
    else:
        blocks.append(
            "（当前行已不在 memories —— 仅存在于 memory_archive 归档副本）"
            f"\n   entities: {_fmt_list(entities)}"
        )
    blocks.append(f"ARCHIVE COPIES（memory_archive · original_id={fid} · 本 profile）: {len(archive_rows)} 条")
    if archive_rows:
        blocks.extend(
            _archive_line(i, dict(row)) for i, row in enumerate(archive_rows, start=1)
        )
    else:
        blocks.append(" -")
    blocks.append(f"LINEAGE（memory_links · {len(links)} 条）:")
    if links:
        blocks.extend(_link_lines(links, neighbors, fid))
    else:
        blocks.append(" -")
    blocks.append("FIELD DIFF: v1 不提供字段级 diff（只列当前行 + 归档副本 + lineage 边，不猜差异）")
    tail = "↳ 归档副本只读；历史不重新激活归档行"
    return _compose(head, blocks, tail)


def _run_entities(conn: sqlite3.Connection, owner: str, limit: int) -> str:
    where, params = _visibility(owner, "m")
    total_row = conn.execute(
        "SELECT COUNT(*) AS n FROM memory_entities WHERE agent_profile = ?", (owner,)
    ).fetchone()
    total = int(total_row["n"]) if total_row else 0
    rows = conn.execute(
        "SELECT e.entity_id, e.canonical_name, e.kind,"
        " (SELECT COUNT(*) FROM memory_entity_links l"
        "  JOIN memories m ON m.id = l.memory_id"
        f" WHERE l.entity_id = e.entity_id AND {where}) AS fact_count"
        " FROM memory_entities e WHERE e.agent_profile = ?"
        " ORDER BY fact_count DESC, e.canonical_name ASC LIMIT ?",
        [*params, owner, limit],
    ).fetchall()
    ids = [int(r["entity_id"]) for r in rows]
    alias_map: dict[int, list[str]] = {}
    if ids:
        marks = ",".join("?" for _ in ids)
        for a in conn.execute(
            f"SELECT entity_id, alias FROM memory_entity_aliases"
            f" WHERE entity_id IN ({marks}) AND agent_profile = ? ORDER BY alias",
            [*ids, owner],
        ).fetchall():
            alias_map.setdefault(int(a["entity_id"]), []).append(str(a["alias"]))
    hidden = max(0, total - len(rows))
    hidden_note = f"（另有 {hidden} 条未列出）" if hidden else ""
    head = (
        f"🧠 fact_store · action=entities · caller={owner} · 命中 {len(rows)} 条"
        f"{hidden_note}（本 profile 共 {total} 个实体）"
    )
    blocks = []
    for i, r in enumerate(rows, start=1):
        eid = int(r["entity_id"])
        aliases = alias_map.get(eid, [])
        blocks.append(
            f"{i}. [entity_id={eid} · kind={r['kind']}] {r['canonical_name']}"
            f" · facts {int(r['fact_count'])} · aliases {len(aliases)}"
            f"（{_fmt_list(aliases)}）"
        )
    if not blocks:
        blocks = ["（本 profile 还没有实体 —— 用 remember(add, entities=[...]) 或 fact_store add 创建）"]
    tail = "↳ 实体按 profile 隔离；按名称用 action=probe 查它的 facts"
    return _compose(head, blocks, tail)


# ── 写动作 · Write actions ───────────────────────────────────────────────


def _own_active_check(backend: Any, owner: str, fact_id: int) -> Optional[str]:
    """只读预检：``fact_id`` 是否本 profile 的 active 事实。

    返回 ``None`` 表示通过，否则返回错误文案（不存在 / 别的 profile / 共享 / 归档 /
    signal 一律同一句话：不泄露别人的行是否存在）。
    """
    db_path = getattr(backend, "db_path", None)
    if not db_path:
        return "[fact_store] ❌ 后端不可用 · backend has no db_path"
    try:
        conn = _connect_ro(str(db_path))
    except sqlite3.Error as exc:
        return f"[fact_store] ❌ 记忆库不可用：{exc}"
    try:
        row = conn.execute(
            "SELECT 1 FROM memories WHERE id = ? AND agent_profile = ?"
            " AND status = 'active' AND category <> 'signal'",
            (fact_id, owner),
        ).fetchone()
    except sqlite3.Error as exc:
        return f"[fact_store] ❌ 记忆库不可用或结构不匹配：{exc}"
    finally:
        conn.close()
    if row is None:
        return (
            f"[fact_store] ❌ fact_id={fact_id} 不在可写范围"
            "（只允许本 profile 的 active 事实；别的 profile / 共享 / 归档 / signal 都拒绝）"
        )
    return None


def _lookup_predicate(backend: Any, owner: str, fact_id: int) -> Optional[str]:
    """``update`` / ``forget`` 用 ``fact_id`` 反查该行 predicate（只读）."""
    db_path = getattr(backend, "db_path", None)
    if not db_path:
        return None
    try:
        conn = _connect_ro(str(db_path))
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT predicate FROM memories WHERE id = ? AND agent_profile = ?"
            " AND status = 'active' AND category <> 'signal'",
            (fact_id, owner),
        ).fetchone()
        return str(row["predicate"]) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


async def _delegate_remember(
    backend_getter: Callable[[], Optional[MemoryBackend]],
    owner: str,
    *,
    remember_action: str,
    predicate: str,
    content: str = "",
    confidence: float = 0.9,
    entities: Optional[list[str]] = None,
    keywords: Optional[list[str]] = None,
    expires_at: Optional[str] = None,
) -> str:
    """把写动作委托给 ``remember`` 的同一个 handler（不复制写入逻辑）."""
    from .remember import create_remember_tool

    handler = create_remember_tool(backend_getter, owner)["handler"]
    if remember_action == "forget":
        result = await handler(action="forget", predicate=predicate)
    else:
        result = await handler(
            action="add",
            predicate=predicate,
            content=content,
            confidence=confidence,
            entities=entities,
            keywords=keywords,
            expires_at=expires_at,
        )
    return str(result).replace("[remember]", "[fact_store→remember]", 1)


# ── handler 工厂 · Handler factory ──────────────────────────────────────


def create_fact_store_tool(
    backend_getter: Callable[[], Optional[MemoryBackend]],
    agent_profile: str,
) -> dict[str, Any]:
    """造一个**绑定调用者**的 ``fact_store`` 工具 · Build a caller-bound tool.

    Args:
        backend_getter: 返回当前 ``MemoryBackend``（或 ``None`` = 未接线）的可调用。
            与 ``remember`` / ``memory_search`` 共用同一份 getter（同一后端缓存）。
        agent_profile: 调用者归属（装配时注入，**不进** ``input_schema``）。
    """
    owner = str(agent_profile or "").strip()

    async def _handler(
        action: str,
        fact_id: Optional[int] = None,
        query: str = "",
        scope: str = "own",
        tier: str = "any",
        limit: Optional[int] = None,
        source: str = "active",
        entity: str = "",
        helpful: Optional[bool] = None,
        reason: str = "",
        add: Optional[list[str]] = None,
        remove: Optional[list[str]] = None,
        predicate: str = "",
        content: str = "",
        confidence: float = 0.9,
        entities: Optional[list[str]] = None,
        keywords: Optional[list[str]] = None,
        expires_at: Optional[str] = None,
    ) -> str:
        """Fact Store 入口：只读检索/探测/关系/历史/实体 + 安全写 feedback/keywords/委托 remember。"""
        act = str(action or "").strip().lower()
        if act not in ACTIONS:
            return (
                f"[fact_store] ❌ 无效 action: '{action}' · 可用：{' / '.join(ACTIONS)}"
            )

        backend = backend_getter()
        if backend is None:
            return "[fact_store] ❌ 后端不可用 · backend not initialized"

        # ── search：复用 memory_search 的同一套 SQL / FTS / 渲染（不写计量）──
        if act == "search":
            db_path = getattr(backend, "db_path", None)
            if not db_path:
                print(
                    "[fact-store] ⚠️ 后端没有 db_path —— 无法执行只读查询",
                    file=sys.stderr, flush=True,
                )
                return "[fact_store] ❌ 后端不可用 · backend has no db_path"
            parsed, error = parse_search_args(
                query, scope=scope, tier=tier,
                limit=limit if limit is not None else SEARCH_DEFAULT_LIMIT,
                source=source, tool="fact_store",
            )
            if error is not None or parsed is None:
                return error or "[fact_store] ❌ 参数校验失败"
            try:
                total, rows = fetch_search_hits(
                    str(db_path), owner, parsed, log_tag="fact-store",
                )
            except sqlite3.Error as exc:
                return (
                    f"[fact_store] ❌ 记忆库不可用或结构不匹配：{exc}"
                    " · memory db unavailable / schema mismatch"
                )
            return format_hits(
                caller=owner, query=parsed["query"], scope=parsed["scope"],
                tier=parsed["tier"], rows=rows, total=total, source=parsed["source"],
                tool_name="fact_store",
                tail="↳ 可按 id 看 related / history / feedback；keywords 为空 = 未确认（action=keywords 可补写）",
            )

        # ── 其余只读动作：``mode=ro`` 连接，零写入 ─────────────────────
        if act in READ_ACTIONS:
            db_path = getattr(backend, "db_path", None)
            if not db_path:
                print(
                    "[fact-store] ⚠️ 后端没有 db_path —— 无法执行只读查询",
                    file=sys.stderr, flush=True,
                )
                return "[fact_store] ❌ 后端不可用 · backend has no db_path"
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = _connect_ro(str(db_path))
                if act == "probe":
                    wanted, err = _resolve_limit(
                        limit, default=PROBE_DEFAULT_LIMIT, maximum=PROBE_MAX_LIMIT,
                    )
                    if err is not None:
                        return err
                    return _run_probe(conn, owner, entity, wanted)
                if act == "related":
                    wanted, err = _resolve_limit(
                        limit, default=RELATED_DEFAULT_LIMIT, maximum=RELATED_MAX_LIMIT,
                    )
                    if err is not None:
                        return err
                    return _run_related(conn, owner, fact_id, wanted)
                if act == "history":
                    return _run_history(conn, owner, fact_id)
                wanted, err = _resolve_limit(
                    limit, default=ENTITIES_DEFAULT_LIMIT, maximum=ENTITIES_MAX_LIMIT,
                )
                if err is not None:
                    return err
                return _run_entities(conn, owner, wanted)
            except sqlite3.Error as exc:
                print(
                    f"[fact-store] ⚠️ 记忆库不可用或结构不匹配: {exc}",
                    file=sys.stderr, flush=True,
                )
                return (
                    f"[fact_store] ❌ 记忆库不可用或结构不匹配：{exc}"
                    " · memory db unavailable / schema mismatch"
                )
            finally:
                if conn is not None:
                    conn.close()

        # ── feedback：追加 memory_feedback + 调 trust_score（±0.1，clamp）──
        if act == "feedback":
            fid, err = _require_fact_id(fact_id)
            if err is not None or fid is None:
                return err or "[fact_store] ❌ fact_id 非法"
            if not isinstance(helpful, bool):
                return (
                    f"[fact_store] ❌ helpful 必须是 true / false（布尔），得到 {helpful!r}"
                )
            reason_text = str(reason or "").strip()
            if len(reason_text) > REASON_MAX_CHARS:
                return (
                    f"[fact_store] ❌ reason 过长（{len(reason_text)} 字符）—— "
                    f"上限 {REASON_MAX_CHARS} 字符，已拒绝 · reason too long"
                )
            recorder = getattr(backend, "record_feedback", None)
            if recorder is None:
                return "[fact_store] ❌ 后端不支持 feedback · backend has no record_feedback"
            try:
                result = await recorder(
                    fid, actor_profile=owner, helpful=helpful, reason=reason_text,
                )
            except NotImplementedError:
                return "[fact_store] ❌ 后端不支持 feedback · backend has no record_feedback"
            if result is None:
                return (
                    f"[fact_store] ❌ fact_id={fid} 不可反馈"
                    "（只允许本 profile 的 active 事实；别的 profile / 共享 / 归档 / signal 都拒绝）"
                )
            return (
                f"[fact_store] ✅ feedback 已记录 · fact_id={fid}"
                f" · helpful={'true' if helpful else 'false'}"
                f" · trust {float(result['trust_before']):.2f} → "
                f"{float(result['trust_after']):.2f}"
                f"（memory_feedback id={result['feedback_id']}）"
            )

        # ── keywords：显式确认 / 删除关键词（立即生效，改 memories.keywords）──
        if act == "keywords":
            fid, err = _require_fact_id(fact_id)
            if err is not None or fid is None:
                return err or "[fact_store] ❌ fact_id 非法"
            add_raw = add if add is not None else []
            remove_raw = remove if remove is not None else []
            if not add_raw and not remove_raw:
                return (
                    "[fact_store] ❌ keywords 需要 add 或 remove 至少一项"
                    "（字符串列表）· at least one keyword"
                )
            cap = _keyword_limit(owner)
            try:
                add_terms = validate_keywords(add_raw, max_keywords=cap) if add_raw else []
                remove_terms = (
                    validate_keywords(remove_raw, max_keywords=cap) if remove_raw else []
                )
            except ValueError as exc:
                return f"[fact_store] ❌ keywords 非法: {exc} · rejected, not written"
            refusal = _own_active_check(backend, owner, fid)
            if refusal is not None:
                return refusal
            confirmer = getattr(backend, "confirm_explicit_keywords", None)
            if confirmer is None:
                return "[fact_store] ❌ 后端不支持 keywords · backend has no confirm_explicit_keywords"
            try:
                result = await confirmer(
                    fid, add=add_terms, remove=remove_terms, max_keywords=cap,
                )
            except NotImplementedError:
                return "[fact_store] ❌ 后端不支持 keywords · backend has no confirm_explicit_keywords"
            return (
                f"[fact_store] ✅ keywords 已更新 · fact_id={fid}"
                f" · 最终: {_fmt_list(result.get('keywords') or [])}"
                f" · added: {_fmt_list(result.get('added') or [])}"
                f" · removed: {_fmt_list(result.get('removed') or [])}"
                f" · rejected: {_fmt_list(result.get('rejected') or [])}"
            )

        # ── add / update / forget：委托 remember（同一写路径，不复制 SQL）──
        predicate_text = str(predicate or "").strip()
        if act != "add" and not predicate_text and fact_id is not None:
            fid, err = _require_fact_id(fact_id)
            if err is not None or fid is None:
                return err or "[fact_store] ❌ fact_id 非法"
            looked_up = _lookup_predicate(backend, owner, fid)
            if not looked_up:
                return (
                    f"[fact_store] ❌ fact_id={fid} 不存在或不可用"
                    "（update/forget 可用 fact_id 反查本 profile active 事实的 predicate）"
                )
            predicate_text = looked_up
        if not predicate_text:
            return (
                "[fact_store] ❌ predicate 不能为空 · predicate is required"
                "（add / update / forget 与 remember 同参）"
            )
        if act == "forget":
            return await _delegate_remember(
                backend_getter, owner, remember_action="forget",
                predicate=predicate_text,
            )
        return await _delegate_remember(
            backend_getter, owner, remember_action="add",
            predicate=predicate_text, content=content, confidence=confidence,
            entities=entities, keywords=keywords, expires_at=expires_at,
        )

    tool = dict(FACT_STORE_TOOL_DEF_TEMPLATE)
    tool["handler"] = _handler
    return tool


def default_backend_getter() -> Callable[[], MemoryBackend | None]:
    """装配处用的后端 getter（与 remember / memory_search 同一份缓存）."""
    return _shared_backend_getter("fact-store")


# ── 工具定义 · Tool definition ──────────────────────────────────────────

FACT_STORE_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "fact_store",
    # ── 动作级策略 · Per-action policy ────────────────────────────────────
    # 只读动作（search/probe/related/history/entities）⇒ read_only · 汇总回合也给；
    # 写动作（feedback/keywords/add/update/forget）⇒ safe_write · 沿用 remember 档
    # （不新增权限档）· 汇总回合不给。
    # 🔴 ``conditional=True``：按 Profile 装配并在装配处绑定调用者归属（同
    #    memory_search / remember）—— 基座注册表里没有它，声明先于注册是设计。
    "policy": declare(
        tool="fact_store",
        actions={
            "search": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "probe": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "related": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "history": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "entities": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "feedback": {
                "risk": RISK_SAFE_WRITE, "summary_turn": False,
                "class": CLASS_EXECUTE, "hint": "write-memory",
            },
            "keywords": {
                "risk": RISK_SAFE_WRITE, "summary_turn": False,
                "class": CLASS_EXECUTE, "hint": "write-memory",
            },
            "add": {
                "risk": RISK_SAFE_WRITE, "summary_turn": False,
                "class": CLASS_EXECUTE, "hint": "write-memory",
            },
            "update": {
                "risk": RISK_SAFE_WRITE, "summary_turn": False,
                "class": CLASS_EXECUTE, "hint": "write-memory",
            },
            "forget": {
                "risk": RISK_SAFE_WRITE, "summary_turn": False,
                "class": CLASS_EXECUTE, "hint": "write-memory",
            },
        },
        conditional=True,
    ),
    "description": (
        "Fact Store：记忆事实的检索 / 实体探测 / 关系 / 历史 / 反馈 / 关键词入口；"
        "写入委托 remember（同一写路径）。\n\n"
        "WHEN TO USE:\n"
        "- 按关键词找事实 → action=search（FTS5；scope=own 缺省 | shared 共享长期；"
        "tier；source=active | archive）\n"
        "- 只知道实体（人 / 项目 / 系统名）想找它相关的事实 → action=probe"
        "（规范名或别名精确匹配；大小写 / 空白变体同一实体）\n"
        "- 已有 fact_id，想看它的关系（memory_links 1 层）与同实体的其他事实 → action=related\n"
        "- 想看一条事实的当前行 + 归档副本 + lineage 边 → action=history（v1 不做字段级 diff）\n"
        "- 列出本 profile 的实体（带 alias 数 / fact 数）→ action=entities\n"
        "- 一条事实有用 / 没用 → action=feedback（只调 trust_score ±0.1，不改正文 / confidence / status）\n"
        "- 结果里 keywords 为空或不准 → action=keywords（add / remove 显式确认 / 删除，立即生效）\n"
        "- 新增 / 替换 / 遗忘事实 → action=add / update / forget（委托 remember；"
        "update 与 add 同义：同 predicate 替换，旧条归档 + supersedes 边；forget 只归档不物理删除）\n\n"
        "VISIBILITY:\n"
        "- 只覆盖本 profile 的 own 与 is_shared=1 且 tier=long_term 的 shared；不返回 "
        "category='signal'；agent_profile 由装配绑定，模型不能指定\n"
        "- feedback / keywords 只接受本 profile 的 active 事实；add / update / forget 只写本 profile\n\n"
        "KEYWORDS:\n"
        "- 输出第二行的 keywords 是**已确认检索词**；空列表 = 缺失 / 未确认 ⇒ 看到后用 "
        "action=keywords(add=[...]) 补写；本工具不改 fact 正文\n\n"
        "ACTIONS:\n"
        "- search：query 必填（≤200 字符、空白切词 ≤8 个且为 AND）；scope=own|shared；"
        "tier=any|short_term|decay|long_term；source=active|archive（archive 仅 own）；"
        "limit 1..20（缺省 5）。返回 id/scope/tier/category/predicate/object 片段/"
        "confidence/trust_score/evidence_count/keywords/entities/updated_at\n"
        "- probe：entity 必填；limit 1..20（缺省 10）；按 trust→confidence→updated_at 排序\n"
        "- related：fact_id 必填；limit 1..20（缺省 5，同实体其他 facts）\n"
        "- history：fact_id 必填\n"
        "- entities：limit 1..50（缺省 20）\n"
        "- feedback：fact_id + helpful(bool) 必填；reason 可选（≤500 字符）\n"
        "- keywords：fact_id + add / remove（字符串列表，至少一项；每词 ≤64 字符、不含空白、"
        "最多 12 个）\n"
        "- add / update / forget：与 remember 同参（predicate 必填；add / update 另需 content，"
        "可选 entities / keywords / expires_at / confidence，非法直接拒绝）；update / forget "
        "在 predicate 缺省时可用 fact_id 反查\n\n"
        "READ-ONLY: search / probe / related / history / entities 零写入（连 last_accessed "
        "也不写 —— 使用计量由 memory_search 负责）\n"
        "NOT FOR: 任意 SQL → db_query；历史对话 → session_search；"
        "写共享信号 → write_signal"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": (
                    "操作类型：search | probe | related | history | entities（只读）"
                    " | feedback | keywords | add | update | forget（安全写）"
                ),
            },
            "fact_id": {
                "type": "integer",
                "description": "事实 id（related / history / feedback / keywords 必填；update / forget 可代替 predicate）",
            },
            "query": {
                "type": "string",
                "description": "search：关键词（必填；空白分隔多词 = AND；≤200 字符、≤8 个词）",
            },
            "scope": {
                "type": "string",
                "enum": ["own", "shared"],
                "default": "own",
                "description": "search 可见范围：own（缺省，只查自己）| shared（共享长期记忆）",
            },
            "tier": {
                "type": "string",
                "enum": ["any", "short_term", "decay", "long_term"],
                "default": "any",
                "description": "search 层级收窄（仅 scope=own）；scope=shared 只接受 any / long_term",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": (
                    "返回条数上限（越界拒绝，不夹取）：search 1..20（缺省 5）· "
                    "probe 1..20（缺省 10）· related 1..20（缺省 5）· entities 1..50（缺省 20）"
                ),
            },
            "source": {
                "type": "string",
                "enum": ["active", "archive"],
                "default": "active",
                "description": (
                    "search 检索来源：active（缺省，现役 memories）| archive"
                    "（已归档副本，仅 scope=own；不重新激活，不写 last_accessed）"
                ),
            },
            "entity": {
                "type": "string",
                "description": "probe：实体规范名或别名（必填）",
            },
            "helpful": {
                "type": "boolean",
                "description": "feedback：这条事实是否有用（true 加 0.1 / false 减 0.1，clamp [0,1]）",
            },
            "reason": {
                "type": "string",
                "description": "feedback：可选反馈理由（≤500 字符）",
            },
            "add": {
                "type": "array",
                "items": {"type": "string"},
                "description": "keywords：要显式确认的关键词列表（1–12 个、单个 ≤64 字符、不含空白）",
            },
            "remove": {
                "type": "array",
                "items": {"type": "string"},
                "description": "keywords：要删除的关键词列表",
            },
            "predicate": {
                "type": "string",
                "description": "add / update / forget：蛇形短标签（去重键 + 注入块标题）",
            },
            "content": {
                "type": "string",
                "description": "add / update：事实正文（≤500 字符，超长截断）",
            },
            "confidence": {
                "type": "number",
                "default": 0.9,
                "description": "add / update：置信度 0~1（缺省 0.9，越界拒绝）",
            },
            "entities": {
                "type": "array",
                "items": {"type": "string"},
                "description": "add / update：可选关联实体（1–12 个、单个 ≤100 字符）",
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "add / update：可选显式关键词（写入即生效）",
            },
            "expires_at": {
                "type": "string",
                "description": "add / update：可选 ISO-8601 过期时间（必须晚于当前时刻）",
            },
        },
        "required": ["action"],
    },
}
