"""按「名字 / open_id / uid」反查一个人 · Resolve a person across identity keys.

为什么需要它
    会话里落了三列发言人（``sender_name`` / ``sender_id`` / ``sender_uid``）：

    - ``sender_name`` 是**展示层**：可改昵称、可重名，不能当键；
    - ``sender_id`` 是飞书 ``open_id``：**应用级**唯一，跨智能体不通用
      （同一个人在不同智能体下各有一个 open_id）；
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


# ── 显示名 · Display name ──────────────────────────────────────────────────
#
# 审批卡要回答「**是谁**批的」，但它不是审计凭证 —— 审计用库里的机器键
# （``approval_requests.decided_by``：飞书 open_id / 机器键），精确回查。
# 卡片上放名字；拿不到名字就放**掩码**，绝不放完整 36 位 open_id：
# 那串东西对人不携带任何信息，还会把版面撑破。
#
# 解析是**三级链**（:func:`display_name`）：进程缓存 → 人员库 → 掩码。
# 为什么分「深链 / 浅链」：深链要扫 ``messages``（无界增长的表），只能放在
# 后台线程；卡片回调的同步路径必须立刻返回，只能用浅链（进程缓存 +
# ``chat_members_cache`` 主键读，O(1)）。

#: 掩码保留位：前 6 + ``…`` + 后 4（``ou_04b4…d07``）
_MASK_HEAD = 6
_MASK_TAIL = 4


def mask_person_id(raw: str) -> str:
    """机器键 ⇒ 人可看的掩码 · Mask a machine key (``ou_04b4…d07``).

    短键（≤ 12 字符，如 ``u_1`` / ``audit:P2``）**原样返回** —— 它们本来就
    一眼能读，打码只会让人猜不出是谁。
    """
    s = str(raw or "").strip()
    if not s or len(s) <= _MASK_HEAD + _MASK_TAIL + 2:
        return s
    return f"{s[:_MASK_HEAD]}…{s[-_MASK_TAIL:]}"


def _ro_connect(path: str) -> sqlite3.Connection | None:
    """只读打开（不建库、不建副文件）· Open read-only, never create."""
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    return conn


def _member_cache_name(
    open_id: str, chat_id: str, *, db_path: str | None = None
) -> str:
    """``chat_members_cache`` 主键读（chat_id + open_id）—— **只查主键**.

    这是浅链能做的唯一一次库访问：``(chat_id, open_id)`` 是主键，代价与表大小
    无关。**不**扫 ``messages`` —— 那是深链的事，只在后台线程做。
    """
    if not open_id or not chat_id:
        return ""
    conn = _ro_connect(_db_path(db_path))
    if conn is None:
        return ""
    try:
        row = conn.execute(
            "SELECT name FROM chat_members_cache WHERE chat_id = ? AND open_id = ? LIMIT 1",
            (chat_id, open_id),
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    return str(row["name"] or "").strip() if row else ""


def _person_name(open_id: str, chat_id: str, *, db_path: str | None = None) -> str:
    """深链：``resolve_person`` 里 ``matched_by == "open_id"`` 的那条名字.

    只认**按 open_id 精确命中**的条目：名字检索（``name_exact`` 等）出来的
    候选是「重名可能有歧义」的东西，不能拿来当某个具体决策人的名字。
    """
    for ref in resolve_person(open_id, chat_id=chat_id, db_path=db_path, limit=5):
        if ref.matched_by == "open_id":
            name = str(ref.name or "").strip()
            if name:
                return name
    return ""


def _ledger_name(
    open_id: str, *, channel: str = "feishu", claim: str = "open_id"
) -> str:
    """身份账本里的显示名 · Display name from the kernel identity ledger.

    ``account_bindings(channel='feishu', claim='open_id', external_id=<open_id>)``
    → ``identities.display_name``（只读 + 活绑定 + 主键查，O(1)）。
    账本不存在 / 未绑 / 表缺失 ⇒ 空串（调用方继续走下一条 Feishu 名称来源）。
    """
    key = str(open_id or "").strip()
    if not key:
        return ""
    try:
        from ..identity_store import open_ledger_readonly
    except Exception:  # noqa: BLE001 - 账本模块不可得 ⇒ 视作未绑
        return ""
    conn = open_ledger_readonly()
    if conn is None:
        return ""
    try:
        row = conn.execute(
            "SELECT b.uid AS uid, i.display_name AS display_name "
            "FROM account_bindings b JOIN identities i ON i.uid = b.uid "
            "WHERE b.channel = ? AND b.claim = ? AND b.external_id = ? "
            "AND (b.revoked_at IS NULL OR b.revoked_at = '') "
            "LIMIT 1",
            (channel, claim, key),
        ).fetchone()
        if row is None:
            return ""
        name = str(row["display_name"] or "").strip()
        if name:
            return name
        # 0.8.0 · #405：展示名跟随显式身份链接 —— 聊天侧 uid 没有 display_name 时，
        # 看它 active 链接指向的 canonical uid 的 display_name（老卡也能读出名字）。
        # 缺表（老库）⇒ 视为无链接；任何异常都回落到既有解析链（不阻断展示）。
        uid = str(row["uid"] or "").strip()
        if not uid:
            return ""
        try:
            from ..identity_store import active_link_of

            link = active_link_of(uid, conn=conn)
            if link is not None:
                canon = conn.execute(
                    "SELECT display_name FROM identities WHERE uid = ? LIMIT 1",
                    (link.canonical_uid,),
                ).fetchone()
                if canon is not None:
                    return str(canon["display_name"] or "").strip()
        except Exception:  # noqa: BLE001 - 展示增强失败不阻断既有解析链
            return ""
        return ""
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


def display_name(
    open_id: str,
    *,
    chat_id: str = "",
    cache: dict[str, str] | None = None,
    deep: bool = True,
    db_path: str | None = None,
) -> str:
    """open_id / 机器键 ⇒ 显示名 · Machine key → human-readable name.

    解析顺序（命中即返回）:

    1. **身份账本**（``account_bindings`` → ``identities.display_name``，O(1)）；
    2. ``cache``（进程内的 ``open_id → name``，消息事件 / 回调 operator 收集）；
    3. ``chat_members_cache`` 主键读（``chat_id`` + ``open_id``，O(1)）；
    4. ``deep=True`` 时再走 :func:`resolve_person`（会扫 ``messages``）；
    5. 掩码 :func:`mask_person_id`（``ou_04b4…d07``）。

    **绝不回退完整机器键**：第 5 步是终点，不是「回退 open_id」。
    解析到的名字会回填 ``cache``（下次直接命中）。

    Args:
        chat_id: 限定群（成员缓存按群存）；空 ⇒ 跳过第 3 步
        cache: 进程内缓存 dict（可写，命中/解析成功会回填）
        deep: 是否允许扫 ``messages``。**卡片回调的同步路径传 False**，
            后台线程传 True
    """
    key = str(open_id or "").strip()
    if not key:
        return ""
    ledger = _ledger_name(key)
    if ledger:
        if cache is not None:
            cache[key] = ledger
        return ledger
    if cache is not None:
        hit = str(cache.get(key) or "").strip()
        if hit:
            return hit
    cid = str(chat_id or "").strip()
    name = _member_cache_name(key, cid, db_path=db_path)
    if not name and deep:
        name = _person_name(key, cid, db_path=db_path)
    if name:
        if cache is not None:
            cache[key] = name
        return name
    return mask_person_id(key)


def decided_by_display(
    decided_by: str,
    decided_by_name: str = "",
    *,
    chat_id: str = "",
    cache: dict[str, str] | None = None,
    deep: bool = True,
    db_path: str | None = None,
    mask_fallback: bool = True,
) -> str:
    """审批人显示名 · Name of the person who decided.

    **快照优先**：``decided_by_name`` 是决策当时落库的名字，重启后仍然有效，
    也尊重「当时那个人叫什么」（改名后旧卡不回改）。
    空快照 = 本列存在之前的老行 ⇒ **实时解析**，不显示空串。

    ``mask_fallback=False``：解析不到名字时返回空串（**落快照专用**）。
    快照里只存真名字；存掩码会让以后永远不再尝试解析，等于把「不知道」
    固化成「叫 ou_04b4…d07」。
    """
    name = str(decided_by_name or "").strip()
    if name:
        return name
    shown = display_name(
        decided_by, chat_id=chat_id, cache=cache, deep=deep, db_path=db_path
    )
    if (
        not mask_fallback
        and shown != str(decided_by or "").strip()
        and shown == mask_person_id(decided_by)
    ):
        return ""
    return shown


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
