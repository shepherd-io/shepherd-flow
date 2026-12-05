"""按「名字 / open_id / uid」反查一个人 · Resolve a person across identity keys.

为什么需要它
    会话里落了三列发言人（``sender_name`` / ``sender_id`` / ``sender_uid``）：

    - ``sender_name`` 是**展示层**：可改昵称、可重名，不能当键；
    - ``sender_id`` 是飞书 ``open_id``：**应用级**唯一，跨智能体不通用
      （同一个人在agent-a、牧羊人下各有一个 open_id）；
    - ``sender_uid`` 是统一身份 uid（union_id 铸号）：**跨应用稳定**，是「人」的键。

    模型看到的每条历史都带「名字 · uid」，但只靠名字没法确认「这个张三是不是
    刚才那个张三」。本模块给两个手段：

    1. **ID 精确匹配**：拿 uid / open_id 直接查，命中就是同一个人；
    2. **姓名检索**：拿名字查候选（精确 > 包含），多命中时**如实返回多个**，
       让调用方知道「这个名字有歧义」，而不是随便挑一个。

用法
    >>> resolve_person("张三", chat_id="oc_...")
    [PersonRef(name='张三', open_id='ou_...', uid='3f2a...', matched_by='name_exact')]

    $ python -m shepherd.gateway.people_lookup 张三 --chat-id oc_...
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from dataclasses import asdict, dataclass

from ..paths import get_runtime_db_path

#: 匹配强度：ID 精确 > uid > 姓名精确 > 姓名包含
_SCORE_OPEN_ID = 100
_SCORE_UID = 95
_SCORE_NAME_EXACT = 80
_SCORE_NAME_PARTIAL = 60


@dataclass(frozen=True)
class PersonRef:
    """一个人的最小身份视图 · One person, all known keys."""

    name: str = ""
    open_id: str = ""
    uid: str = ""
    chat_id: str = ""
    matched_by: str = ""

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def _db_path(db_path: str | None) -> str:
    return os.path.expanduser(db_path) if db_path else get_runtime_db_path()


def _score(query: str, row: sqlite3.Row) -> tuple[int, str]:
    q = query.strip()
    ql = q.lower()
    open_id = str(row["open_id"] or "").strip()
    uid = str(row["uid"] or "").strip()
    name = str(row["name"] or "").strip()
    if q and q == open_id:
        return _SCORE_OPEN_ID, "open_id"
    if q and q == uid:
        return _SCORE_UID, "uid"
    if ql and name and ql == name.lower():
        return _SCORE_NAME_EXACT, "name_exact"
    if ql and name and ql in name.lower():
        return _SCORE_NAME_PARTIAL, "name_partial"
    return 0, ""


def resolve_person(
    query: str,
    *,
    chat_id: str = "",
    db_path: str | None = None,
    limit: int = 10,
) -> list[PersonRef]:
    """按名字 / open_id / uid 找人，返回按匹配强度排序的候选.

    ``chat_id`` 为空 ⇒ 跨群查（同一个 uid 可能在多个群出现过）。
    查不到 / 表还没建 ⇒ 返回空列表，不抛异常（调用方按「未知」处理）。
    """
    q = str(query or "").strip()
    if not q:
        return []
    path = _db_path(db_path)
    if not os.path.exists(path):
        return []

    rows: list[sqlite3.Row] = []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        # 成员缓存：有名字 + open_id（uid 可能为空）
        sql = (
            "SELECT chat_id, open_id, '' AS uid, name FROM chat_members_cache "
            "WHERE name != ''"
        )
        params: list[str] = []
        if chat_id:
            sql += " AND chat_id = ?"
            params.append(chat_id)
        try:
            rows.extend(conn.execute(sql, params).fetchall())
        except sqlite3.OperationalError:
            pass

        # 历史消息：有 uid / 发言人（messages 没有 chat_id 列，经 sessions 关联）
        sql = (
            "SELECT s.chat_id AS chat_id, COALESCE(m.sender_id, '') AS open_id, "
            "COALESCE(m.sender_uid, '') AS uid, COALESCE(m.sender_name, '') AS name "
            "FROM messages m JOIN sessions s ON s.id = m.session_id "
            "WHERE COALESCE(m.sender_name, '') != ''"
        )
        params = []
        if chat_id:
            sql += " AND s.chat_id = ?"
            params.append(chat_id)
        try:
            rows.extend(conn.execute(sql, params).fetchall())
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    best: dict[tuple[str, str], tuple[int, str, PersonRef]] = {}
    for row in rows:
        score, how = _score(q, row)
        if not score:
            continue
        open_id = str(row["open_id"] or "").strip()
        uid = str(row["uid"] or "").strip()
        name = str(row["name"] or "").strip()
        # 以 open_id 为合并键：缓存行只有 open_id，消息行两者都有 ⇒ 合并成一条
        key = (open_id or uid, chat_id or str(row["chat_id"] or ""))
        if not key[0]:
            continue
        ref = PersonRef(
            name=name,
            open_id=open_id,
            uid=uid,
            chat_id=str(row["chat_id"] or ""),
            matched_by=how,
        )
        prev = best.get(key)
        if prev is None:
            best[key] = (score, how, ref)
            continue
        prev_score, prev_how, prev_ref = prev
        merged = PersonRef(
            name=prev_ref.name or ref.name,
            open_id=prev_ref.open_id or ref.open_id,
            uid=prev_ref.uid or ref.uid,
            chat_id=prev_ref.chat_id or ref.chat_id,
            matched_by=prev_how if prev_score >= score else how,
        )
        best[key] = (max(prev_score, score), merged.matched_by, merged)

    ordered = sorted(best.values(), key=lambda item: (-item[0], item[2].name))
    return [ref for _score_value, _how, ref in ordered[: max(1, int(limit))]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按名字 / open_id / uid 反查一个人")
    parser.add_argument("query", help="名字、ou_ 开头的 open_id，或 16 位 uid")
    parser.add_argument("--chat-id", default="", help="限定群（默认跨群）")
    parser.add_argument("--db", default="", help="runtime.db 路径（默认实例库）")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)

    refs = resolve_person(
        args.query, chat_id=args.chat_id, db_path=args.db or None, limit=args.limit
    )
    if not refs:
        print("（没有匹配到人）")
        return 1
    for ref in refs:
        print(json.dumps(ref.as_dict(), ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
