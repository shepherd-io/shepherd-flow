"""记忆压缩（compaction）— 0.9.0 · #538-a。

把同一 ``(agent_profile, scope, user_id, predicate 根段, category)`` 簇内的短期 / 衰减观测
归纳成**一条** ``tier='long_term'`` · ``category='pattern'`` · ``source='curator'``
· ``predicate='pattern.<category>.<root>'`` 的长期行，并写 ``memory_links`` 的
``derived_from`` 边（pattern → 源观测）。

隔离边界（两条命名空间纪律，缺一条就会串数据）：

- **user 是簇键的一部分**：``scope='user'`` 下每个 ``user_id`` 独立成簇，pattern 的
  ``user_id`` 恒为该簇的真实 ``user_id``（不再出现「多用户混簇 ⇒ NULL」）；``scope='agent'``
  的行强制按空 user 聚类且 pattern ``user_id=NULL``；
- **category 是 predicate 命名空间的一部分**：``pattern.<category>.<root>`` —— 同一
  profile / scope / user 下 ``fact`` 与 ``lesson`` 同根各占一行，不互相覆盖。

v1 **不做 LLM 生成**（设计 §二）：``object`` 是成员 object 按出现频次去重拼接，
长度 ≤ 500 字符，前缀标 ``归纳 · N 条观测``；``confidence`` / ``trust_score`` 取成员
平均，``evidence_count`` = 成员数，``keywords`` = 成员 keywords 去重取前 N（上限
``memory.keywords.max``）。

纪律（docs/design/memory-retrieval-governance.md §3.5 / §7.11）：

- 只由 :meth:`shepherd.memory.curator.MemoryCurator._run_compaction_stage` 在
  ``memory.compaction.enabled=true`` 时调用（默认 false ⇒ 0.8.3 行为逐字不变）；
- **不删源行**、**不覆盖 gate 写入行**：只 upsert ``source='curator'`` +
  ``category='pattern'`` 的 pattern 行，gate（``source='stated'`` 等）写的
  ``category='pattern'`` 行只读不碰；
- pattern 不参与下一轮 compaction（``category='pattern'`` 被排除在候选之外）；
- 幂等：同 ``(agent_profile, scope, user_id, predicate='pattern.<category>.<root>')``
  已有 active curator pattern ⇒ 原地更新（内容与成员集合都没变 ⇒ 跳过、不写库）；不重复堆叠；
- 跨 profile / 跨 user 不聚类（``agent_profile`` 与归一化 ``user_id`` 都在聚类键里）；
  单簇失败只进 ``CompactionResult.errors``，不阻塞其余簇。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional, Sequence

from ..memory_backend import keyword_policy_defaults, norm

logger = logging.getLogger(__name__)

#: pattern 行的 predicate 命名空间（固定前缀 + 归一化根段）
PATTERN_PREDICATE_PREFIX = "pattern."

#: pattern 行的固定身份三件套
PATTERN_TIER = "long_term"
PATTERN_CATEGORY = "pattern"
PATTERN_SOURCE = "curator"

#: ``object`` 总长度上限（字符）与参与拼接的 top-K 条数
OBJECT_MAX_CHARS = 500
TOP_K_OBJECTS = 5

#: pattern → 源观测 的边类型（与 lineage 共用 ``memory_links``）
DERIVED_FROM = "derived_from"

#: 本地时间格式（与 ``ImprintBackend.store`` / ``_days_since`` 同款）
_TIME_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass
class CompactionResult:
    """单次 compaction 的可观测计数。

    - ``created``：新插入的 curator pattern 行数（每簇最多 1）
    - ``updated``：已有 active curator pattern 被原地改写（内容 / 成员集合有变化）
    - ``skipped``：未达阈值（成员数 / 不同 object 数不足）或内容与成员集合未变的簇数
    - ``errors``：单簇失败（该簇事务回滚），不影响其余簇
    """

    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


# ═══════════════════════════════════════════════
# 聚类 / 渲染 辅助（纯函数，便于单测）
# ═══════════════════════════════════════════════


def predicate_root(predicate: str) -> str:
    """``predicate`` 的根段：``.`` 前第一段（无点则全串），按 ``norm`` 归一化。

    归一化只用于**聚类键 / 落库命名空间**（``Deploy.a`` 与 ``deploy.b`` 同簇）；落库的
    ``predicate`` 由 :func:`pattern_predicate` 用归一化后的根段拼
    ``pattern.<category>.<root>`` → 大小写变体不会开出两条 pattern。
    空 predicate / 空根段 ⇒ ``""``（该行不参与聚类）。
    """
    head = (predicate or "").split(".", 1)[0]
    return norm(head)


def pattern_predicate(category: str, root: str) -> str:
    """pattern 行的 ``predicate``：``pattern.<category>.<root>``（两段都按 ``norm`` 归一化）。

    聚类按 ``category`` 分簇，落库 predicate 也必须带 category —— 否则同一
    profile / scope / user 下 ``fact`` 与 ``lesson`` 同根的两簇会命中同一行，后者覆盖前者。
    ``category`` 已排除 ``'pattern'`` / ``'signal'``，不会再嵌一层 ``pattern.``。
    """
    return f"{PATTERN_PREDICATE_PREFIX}{norm(category)}.{root}"


def render_pattern_object(
    objects: Sequence[str],
    total: int,
    *,
    max_chars: int = OBJECT_MAX_CHARS,
    top_k: int = TOP_K_OBJECTS,
) -> str:
    """把成员 object 拼成 pattern 的 ``object``：``归纳 · N 条观测：a；b；c``。

    - ``objects`` 已按「频次降序、首次出现顺序」排好且**已去重**；
    - 最多取 ``top_k`` 条，总长 ≤ ``max_chars`` 字符（超长时截断最后一条并加 ``…``）；
    - 空白折叠（换行 / 连续空白压成单空格）—— ``object`` 是单行文本。
    """
    prefix = f"归纳 · {total} 条观测："
    parts: list[str] = []
    for raw in objects:
        if len(parts) >= max(1, top_k):
            break
        text = " ".join(str(raw or "").split())
        if not text:
            continue
        joiner = "；" if parts else ""
        room = max_chars - len(prefix) - len(joiner.join(parts)) - len(joiner)
        if len(text) <= room:
            parts.append(text)
            continue
        # 放不下整条：截断这一段留个尾巴就停手（不再拼后面的 object）
        if room >= 8 or not parts:
            clipped = text[: max(1, room - 1)].rstrip() + "…"
            if len(prefix) + len(joiner.join(parts)) + len(joiner) + len(clipped) <= max_chars:
                parts.append(clipped)
        break
    if not parts:
        return prefix + "…"
    return prefix + "；".join(parts)


def _ordered_distinct_objects(members: Sequence[dict[str, Any]]) -> list[str]:
    """成员 object 去重排序：频次降序 → 首次出现（按 id 升序）在前。"""
    counts: Counter[str] = Counter()
    first_seen: dict[str, tuple[int, str]] = {}
    for row in sorted(members, key=lambda r: int(r["id"])):
        key = norm(row.get("object"))
        if not key:
            continue
        counts[key] += 1
        if key not in first_seen:
            first_seen[key] = (int(row["id"]), " ".join(str(row.get("object") or "").split()))
    ordered = sorted(counts, key=lambda k: (-counts[k], first_seen[k][0]))
    return [first_seen[k][1] for k in ordered]


def _merge_keywords(members: Sequence[dict[str, Any]], limit: int) -> str:
    """成员 ``keywords``（空格分隔列）去重取前 ``limit`` 条，按成员 id 顺序。"""
    out: list[str] = []
    seen: set[str] = set()
    for row in sorted(members, key=lambda r: int(r["id"])):
        for term in str(row.get("keywords") or "").split():
            key = norm(term)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(term)
            if len(out) >= limit:
                return " ".join(out)
    return " ".join(out)


def _mean(values: Sequence[float]) -> float:
    """成员平均（4 位小数：落库值确定性，重复运行逐字节相等）。"""
    if not values:
        return 0.0
    return round(sum(values) / len(values), 4)


def _user_key(scope: str, user_id: Any) -> str:
    """聚类键里的 user 段：``scope='user'`` 取归一化 ``user_id``（空 ⇒ ``""``），否则强制 ``""``。

    ``scope='agent'`` 的 pattern ``user_id`` 恒为 ``NULL`` ⇒ 它的簇键也必须固定为空，
    否则同一簇会被拆成多行抢同一个 ``user_id=NULL`` 的槽位。
    """
    if scope != "user":
        return ""
    return norm(str(user_id or ""))


def _cluster_user_id(scope: str, members: Sequence[dict[str, Any]]) -> Optional[str]:
    """pattern 的 ``user_id``：同簇成员的真实值（簇键保证同簇同 user），无值 / agent ⇒ ``None``。

    落库保留成员原始形态（只折叠空白，不做 casefold —— 值要和成员行的 ``user_id``
    逐字相等，注入按 ``user_id`` 过滤才不会漏）。
    """
    if scope != "user":
        return None
    for row in members:
        raw = " ".join(str(row.get("user_id") or "").split())
        if raw:
            return raw
    return None


# ═══════════════════════════════════════════════
# 候选读取 / 写入
# ═══════════════════════════════════════════════


def _window_cutoff(window_days: int, now: Optional[datetime]) -> str:
    base = now or datetime.now()  # noqa: DTZ005 — 与 `_days_since` 同为本地 naive
    return (base - timedelta(days=max(1, int(window_days)))).strftime(_TIME_FMT)


def _fetch_candidates(conn: sqlite3.Connection, cutoff: str) -> list[dict[str, Any]]:
    """窗口内的 active 短期 / 衰减观测（排除 signal 与既有 pattern 行）。"""
    rows = conn.execute(
        """SELECT id, scope, user_id, agent_profile, category, predicate, object,
                  confidence, evidence_count, keywords, trust_score,
                  created_at, updated_at
           FROM memories
           WHERE status = 'active'
             AND tier IN ('short_term', 'decay')
             AND category NOT IN ('signal', 'pattern')
             AND MAX(COALESCE(updated_at, ''), COALESCE(created_at, '')) >= ?
           ORDER BY id""",
        (cutoff,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["confidence"] = _as_float(d.get("confidence"), 0.5)
        d["trust_score"] = _as_float(d.get("trust_score"), 0.5)
        out.append(d)
    return out


def _as_float(value: Any, default: float) -> float:
    """``value`` → float（NULL / 非数值 ⇒ ``default``，老库缺值不崩）。"""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _cluster_members(
    rows: Sequence[dict[str, Any]],
) -> dict[tuple[str, str, str, str, str], list[dict[str, Any]]]:
    """按 ``(agent_profile, scope, user_id, predicate 根段, category)`` 聚类。

    ``user_id`` 段经 :func:`_user_key` 归一化（空值归 ``""``，非 user scope 强制 ``""``）；
    ``category`` 段按 ``norm`` 归一化，与 :func:`pattern_predicate` 的命名空间一致。
    空根段 / 空 category 的行不入簇（落不出稳定的 predicate）。
    """
    clusters: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        root = predicate_root(row.get("predicate") or "")
        category = norm(row.get("category"))
        if not root or not category:
            continue
        scope = str(row.get("scope") or "")
        key = (
            str(row.get("agent_profile") or ""),
            scope,
            _user_key(scope, row.get("user_id")),
            root,
            category,
        )
        clusters.setdefault(key, []).append(row)
    return clusters


def _find_existing_pattern(
    conn: sqlite3.Connection,
    agent_profile: str,
    scope: str,
    user_id: Optional[str],
    predicate: str,
) -> Optional[dict[str, Any]]:
    """同 (profile, scope, user, predicate) 的 active curator pattern（多行时取最小 id）。

    ``user_id`` 按 ``COALESCE(user_id, '')`` 比较：``NULL`` 与 ``""`` 同属「无 user」槽，
    不同 user 各自一行、互不命中。category / source 固定为 curator pattern ⇒ 查重等价于
    按 profile + scope + user_id + predicate + category + source 唯一。
    """
    row = conn.execute(
        """SELECT id, user_id, object, confidence, evidence_count, keywords, trust_score
           FROM memories
           WHERE COALESCE(agent_profile, '') = ?
             AND scope = ?
             AND COALESCE(user_id, '') = ?
             AND predicate = ?
             AND category = ?
             AND source = ?
             AND status = 'active'
           ORDER BY id ASC
           LIMIT 1""",
        (
            agent_profile, scope, (user_id or ""), predicate,
            PATTERN_CATEGORY, PATTERN_SOURCE,
        ),
    ).fetchone()
    return dict(row) if row is not None else None


def _derived_from_parents(conn: sqlite3.Connection, pattern_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT parent_id FROM memory_links WHERE child_id = ? AND relation = ?",
        (pattern_id, DERIVED_FROM),
    ).fetchall()
    return {int(r["parent_id"]) for r in rows}


def _sync_derived_from(
    conn: sqlite3.Connection, pattern_id: int, member_ids: Sequence[int],
) -> None:
    """把 pattern 的 ``derived_from`` 边对齐到当前成员集合（幂等，不删源行）。"""
    wanted = sorted({int(i) for i in member_ids})
    if wanted:
        placeholders = ",".join("?" for _ in wanted)
        conn.execute(
            f"DELETE FROM memory_links WHERE child_id = ? AND relation = ? "
            f"AND parent_id NOT IN ({placeholders})",
            (pattern_id, DERIVED_FROM, *wanted),
        )
    else:  # pragma: no cover - 调用方保证成员非空
        conn.execute(
            "DELETE FROM memory_links WHERE child_id = ? AND relation = ?",
            (pattern_id, DERIVED_FROM),
        )
    for pid in wanted:
        conn.execute(
            "INSERT OR IGNORE INTO memory_links (child_id, parent_id, relation) "
            "VALUES (?, ?, ?)",
            (pattern_id, pid, DERIVED_FROM),
        )


def _plan_pattern(
    cluster_key: tuple[str, str, str, str, str], members: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """簇 → pattern 行字段（纯计算，不写库）。"""
    agent_profile, scope, _user_key_seg, root, category = cluster_key
    keyword_limit = max(1, int(keyword_policy_defaults()[1]))
    objects = _ordered_distinct_objects(members)
    return {
        "scope": scope,
        "agent_profile": agent_profile,
        "user_id": _cluster_user_id(scope, members),
        "predicate": pattern_predicate(category, root),
        "object": render_pattern_object(objects, len(members)),
        "confidence": _mean([r["confidence"] for r in members]),
        "trust_score": _mean([r["trust_score"] for r in members]),
        "evidence_count": len(members),
        "keywords": _merge_keywords(members, keyword_limit),
        "member_ids": sorted(int(r["id"]) for r in members),
    }


def _apply_cluster(
    conn: sqlite3.Connection,
    plan: dict[str, Any],
    member_ids: Sequence[int],
    now_str: str,
) -> str:
    """写一簇 pattern（单事务）。返回 ``"created"`` / ``"updated"`` / ``"skipped"``。"""
    with conn:  # 事务：全成或全回滚（单簇失败不影响其余簇）
        existing = _find_existing_pattern(
            conn, plan["agent_profile"], plan["scope"], plan["user_id"], plan["predicate"],
        )
        if existing is None:
            cur = conn.execute(
                """INSERT INTO memories
                   (scope, user_id, agent_profile, category, predicate, object,
                    confidence, source, evidence_count, status, tier,
                    keywords, trust_score, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)""",
                (
                    plan["scope"], plan["user_id"], plan["agent_profile"],
                    PATTERN_CATEGORY, plan["predicate"], plan["object"],
                    plan["confidence"], PATTERN_SOURCE, plan["evidence_count"],
                    PATTERN_TIER, plan["keywords"], plan["trust_score"],
                    now_str, now_str,
                ),
            )
            pattern_id = int(cur.lastrowid or 0)
            _sync_derived_from(conn, pattern_id, member_ids)
            return "created"

        pattern_id = int(existing["id"])
        unchanged = (
            (existing["user_id"] or None) == plan["user_id"]
            and (existing["object"] or "") == plan["object"]
            and float(existing["confidence"] if existing["confidence"] is not None else 0.0)
                == plan["confidence"]
            and int(existing["evidence_count"] if existing["evidence_count"] is not None else 0)
                == plan["evidence_count"]
            and (existing["keywords"] or "") == plan["keywords"]
            and float(existing["trust_score"] if existing["trust_score"] is not None else 0.0)
                == plan["trust_score"]
            and _derived_from_parents(conn, pattern_id) == set(member_ids)
        )
        if unchanged:
            return "skipped"
        conn.execute(
            """UPDATE memories
               SET user_id = ?, object = ?, confidence = ?, evidence_count = ?,
                   keywords = ?, trust_score = ?, updated_at = ?
               WHERE id = ?""",
            (
                plan["user_id"], plan["object"], plan["confidence"],
                plan["evidence_count"], plan["keywords"], plan["trust_score"],
                now_str, pattern_id,
            ),
        )
        # tier / category / source / predicate 是 pattern 行的身份，不随更新变；
        # 旧 pattern 仍是这一行（不新建），成员边对齐到当前成员集合。
        _sync_derived_from(conn, pattern_id, member_ids)
        return "updated"


# ═══════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════


async def compact_patterns(
    db_path: str,
    *,
    min_observations: int = 3,
    window_days: int = 28,
    now: Optional[datetime] = None,
) -> CompactionResult:
    """对 ``db_path`` 跑一轮 compaction（同步 SQLite 操作包成 async 入口）。

    Args:
        db_path: memory.db 路径（``~`` 展开）
        min_observations: 一簇至少几条观测才生成 pattern（且至少 2 个不同 object）
        window_days: 只看最近 N 天内有更新的观测（``MAX(updated_at, created_at)``）
        now: 时间锚点（测试注入；缺省本地当前时间）

    Returns:
        :class:`CompactionResult` —— created / updated / skipped 计数 + 单簇 errors。
    """
    result = CompactionResult()
    path = os.path.expanduser(db_path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        has_links = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_links'"
        ).fetchone()
        if has_links is None:
            raise RuntimeError(
                "memory_links 表缺失（迁移 077 未应用）· memory_links table missing"
            )

        cutoff = _window_cutoff(window_days, now)
        rows = _fetch_candidates(conn, cutoff)
        clusters = _cluster_members(rows)
        min_obs = max(1, int(min_observations))
        now_str = (now or datetime.now()).strftime(_TIME_FMT)  # noqa: DTZ005

        for key in sorted(clusters):
            members = clusters[key]
            label = f"{key[0]}/{key[1]}/{pattern_predicate(key[4], key[3])}"
            try:
                distinct_objects = {
                    norm(r.get("object")) for r in members if norm(r.get("object"))
                }
                if len(members) < min_obs or len(distinct_objects) < 2:
                    result.skipped += 1
                    continue
                plan = _plan_pattern(key, members)
                outcome = _apply_cluster(conn, plan, plan["member_ids"], now_str)
            except sqlite3.Error as exc:
                # 单簇失败：事务已回滚，记错误、继续其余簇
                logger.warning("compaction cluster failed (%s): %s", label, exc)
                result.errors.append(f"{label}: {type(exc).__name__}: {exc}"[:300])
                continue
            if outcome == "created":
                result.created += 1
                logger.info(
                    "compaction created pattern: profile=%s scope=%s predicate=%s evidence=%d",
                    key[0], key[1], plan["predicate"], plan["evidence_count"],
                )
            elif outcome == "updated":
                result.updated += 1
                logger.info(
                    "compaction updated pattern: profile=%s scope=%s predicate=%s evidence=%d",
                    key[0], key[1], plan["predicate"], plan["evidence_count"],
                )
            else:
                result.skipped += 1
        return result
    finally:
        conn.close()
