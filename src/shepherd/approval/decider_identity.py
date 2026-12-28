"""审批人身份解析 · Resolve the decider's canonical human identity (0.8.0 · #405).

真源：``docs/design/approval-identity.md`` §5.1 / §5.2。

职责 · Why
----------
审批卡回调里的原始 ``decided_by`` 是**渠道机器键**（飞书 ``open_id``），不是归属。
本模块把它解析成 :class:`DeciderIdentity` —— outcome + 可用于归属的 uid
（规范人类 uid，或没有链接时保留聊天 uid）+ 证据（写进 ``context.decided_identity``）。

纪律 · Discipline
-----------------
- **只读**：绝不建号（``allow_create=False`` 语义）、不写库、不记 ``identity_unresolved``；
- **精确三元组**：``account_bindings WHERE channel=? AND claim=? AND external_id=?``
  逐条查；**不**跨 channel 按 ``external_id`` 扫（歧义源）；
- **不猜**：多命中 ⇒ ``ambiguous``；证据不足 ⇒ ``invalid`` / ``unresolved``
  （**fail closed**，``uid=''``）；没有 active 链接时保留聊天 uid（= 今天的语义）；
- 平台无关、业务无关。

outcome 闭集（§3.4 / §5.2）：
    resolved | unresolved | ambiguous | invalid | machine_key | unavailable

Design: docs/design/approval-identity.md
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from shepherd import identity
from shepherd.identity_store import (
    CanonicalLookup,
    canonical_human_uid,
    open_ledger_readonly,
)

#: 机器键前缀（不是人类，本来就不铸造归属）· Machine-key prefixes.
MACHINE_KEY_PREFIXES = ("audit:", "system:", "agent:")
#: 兼容旧拼法 ``human:<external_id>`` · Legacy ``human:`` prefix.
HUMAN_KEY_PREFIX = "human:"
#: outcome 闭集 · Closed outcome set.
OUTCOMES = ("resolved", "unresolved", "ambiguous", "invalid", "machine_key", "unavailable")
#: 审批驱动写入的稳定失败码（``create_failed`` 等）· Stable codes for fail-closed writes.
ACTOR_ERROR_CODES = {
    "unresolved": "approver_identity_unresolved",
    "machine_key": "approver_identity_unresolved",
    "ambiguous": "approver_identity_ambiguous",
    "invalid": "approver_identity_invalid",
    "unavailable": "approver_identity_unavailable",
}


def _actor_error_code(outcome: str) -> str:
    return ACTOR_ERROR_CODES.get(outcome, "approver_identity_unresolved")


@dataclass(frozen=True)
class DeciderIdentity:
    """一次审批人身份解析的结果（证据 + 归属 uid）."""

    raw: str                # 原始 decided_by
    channel: str            # 'feishu' | ''（凭据主体 / 机器键）
    uid: str                # 可用于归属的 uid（canonical 或聊天 uid）；'' = 不可用
    chat_uid: str           # 未跟随链接的绑定 uid（'' = 未绑定 / 凭据主体）
    via: str                # 'credential' | 'binding' | 'binding+link' | ''
    outcome: str            # resolved | unresolved | ambiguous | invalid | machine_key | unavailable
    link_id: str = ""
    candidates: tuple[str, ...] = ()
    detail: str = ""
    claims: tuple[tuple[str, str, str], ...] = ()

    def as_evidence(self) -> dict:
        """证据 dict —— 写进 ``approval_requests.context.decided_identity``（§5.4）。"""
        return {
            "raw": self.raw,
            "channel": self.channel,
            "outcome": self.outcome,
            "via": self.via,
            "chat_uid": self.chat_uid,
            "canonical_uid": self.uid,
            "link_id": self.link_id,
            "candidates": list(self.candidates),
            "claims": [list(claim) for claim in self.claims],
            "detail": self.detail,
        }


def _default_claims(channel_key: str, channel: str) -> tuple[tuple[str, str, str], ...]:
    """渠道键的默认精确三元组（只按形态/前缀，不做跨 channel 扫描）."""
    if not channel:
        return ()
    if channel == "feishu":
        if channel_key.startswith("on_"):
            return ((channel, "union_id", channel_key),)
        return ((channel, "open_id", channel_key),)
    return ((channel, "user_id", channel_key),)


def _merge_claims(
    channel_key: str,
    channel: str,
    claims: Sequence[tuple[str, str, str]] | None,
) -> tuple[tuple[str, str, str], ...]:
    """显式 claims + 默认三元组，去重保序."""
    out: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in claims or ():
        try:
            ch, claim, external_id = (str(part).strip() for part in item)
        except (TypeError, ValueError):
            continue
        triple = (ch, claim, external_id)
        if all(triple) and triple not in seen:
            seen.add(triple)
            out.append(triple)
    for triple in _default_claims(channel_key, channel):
        if triple not in seen:
            seen.add(triple)
            out.append(triple)
    return tuple(out)


def _binding_uids(
    conn: sqlite3.Connection, claims: Sequence[tuple[str, str, str]]
) -> set[str]:
    """逐条做**精确三元组**主键查（只读；活绑定）."""
    from shepherd.flow import _sqlite_guard as guard

    if not guard.has_table(conn, "account_bindings"):
        raise sqlite3.OperationalError("no such table: account_bindings")
    uids: set[str] = set()
    for channel, claim, external_id in claims:
        rows = conn.execute(
            "SELECT uid FROM account_bindings "
            "WHERE channel = ? AND claim = ? AND external_id = ? "
            "AND (revoked_at IS NULL OR revoked_at = '')",
            (channel, claim, external_id),
        ).fetchall()
        for row in rows:
            uid = str(row["uid"] or "").strip()
            if uid:
                uids.add(uid)
    return uids


def _from_lookup(
    *,
    raw: str,
    channel: str,
    chat_uid: str,
    self_via: str,
    linked_via: str,
    lookup: CanonicalLookup,
    claims: tuple[tuple[str, str, str], ...] = (),
) -> DeciderIdentity:
    """``canonical_human_uid`` 的 outcome 映射到 :class:`DeciderIdentity`."""
    if lookup.outcome == "self":
        return DeciderIdentity(
            raw=raw, channel=channel, uid=lookup.uid, chat_uid=chat_uid,
            via=self_via, outcome="resolved", claims=claims, detail=lookup.detail,
        )
    if lookup.outcome == "linked":
        return DeciderIdentity(
            raw=raw, channel=channel, uid=lookup.uid, chat_uid=chat_uid,
            via=linked_via, outcome="resolved", link_id=lookup.link_id,
            claims=claims, detail=lookup.detail,
        )
    if lookup.outcome == "unavailable":
        return DeciderIdentity(
            raw=raw, channel=channel, uid="", chat_uid=chat_uid, via="",
            outcome="unavailable", link_id=lookup.link_id, claims=claims,
            detail=lookup.detail,
        )
    return DeciderIdentity(
        raw=raw, channel=channel, uid="", chat_uid=chat_uid, via="",
        outcome="invalid", link_id=lookup.link_id, claims=claims,
        detail=lookup.detail,
    )


def _resolve_credential_uid(raw: str) -> DeciderIdentity:
    """② 16 位 uid（凭据主体 / 已解析 uid）⇒ active human? 跟随链接."""
    conn = open_ledger_readonly()
    if conn is None:
        return DeciderIdentity(
            raw=raw, channel="", uid="", chat_uid="", via="",
            outcome="unavailable", detail="ledger_unavailable",
        )
    try:
        lookup = canonical_human_uid(raw, conn=conn)
    finally:
        conn.close()
    return _from_lookup(
        raw=raw, channel="", chat_uid="",
        self_via="credential", linked_via="credential",
        lookup=lookup,
    )


def _resolve_channel_key(
    raw: str,
    channel_key: str,
    channel: str,
    claims: Sequence[tuple[str, str, str]] | None,
) -> DeciderIdentity:
    """⑤ 渠道键 ⇒ 精确三元组查绑定 ⇒ 跟随链接."""
    merged = _merge_claims(channel_key, channel, claims)
    conn = open_ledger_readonly()
    if conn is None:
        return DeciderIdentity(
            raw=raw, channel=channel, uid="", chat_uid="", via="",
            outcome="unavailable", detail="ledger_unavailable", claims=merged,
        )
    try:
        uids = _binding_uids(conn, merged)
        if not uids:
            return DeciderIdentity(
                raw=raw, channel=channel, uid="", chat_uid="", via="",
                outcome="unresolved", detail="no_binding", claims=merged,
            )
        if len(uids) > 1:
            return DeciderIdentity(
                raw=raw, channel=channel, uid="", chat_uid="", via="",
                outcome="ambiguous", candidates=tuple(sorted(uids)),
                detail="multiple_binding_uids", claims=merged,
            )
        chat_uid = next(iter(uids))
        lookup = canonical_human_uid(chat_uid, conn=conn)
    except sqlite3.Error as exc:
        return DeciderIdentity(
            raw=raw, channel=channel, uid="", chat_uid="", via="",
            outcome="unavailable", detail=str(exc)[:200], claims=merged,
        )
    finally:
        conn.close()
    return _from_lookup(
        raw=raw, channel=channel, chat_uid=chat_uid,
        self_via="binding", linked_via="binding+link",
        lookup=lookup, claims=merged,
    )


def resolve_decider(
    raw: str,
    *,
    channel: str = "feishu",
    claims: Sequence[tuple[str, str, str]] | None = None,
) -> DeciderIdentity:
    """把原始审批人键解析成 :class:`DeciderIdentity`（只读）.

    算法（``docs/design/approval-identity.md`` §5.2）::

        ① raw 为空                                   → machine_key
        ② raw 是 16 位 uid（凭据主体 / 已解析 uid）    → active human? → resolved/credential
                                                        否则 → invalid
        ③ raw 是机器键（audit: / system: / agent:）    → machine_key
        ④ raw 是 human:<external_id>                 → 取 external_id 当渠道键
        ⑤ 渠道键 → 精确三元组查绑定 → 0/多/1 uid → unresolved/ambiguous/跟随链接
        ⑥ 任何异常（账本读不动）→ unavailable

    Args:
        raw: 原始 ``decided_by``（飞书 open_id / 凭据 uid / ``human:<id>`` / 机器键）.
        channel: 渠道名（飞书回调传 ``"feishu"``）.
        claims: 适配器已带的其它 ``(channel, claim, external_id)`` 三元组（可省略）.
    """
    raw_text = str(raw or "").strip()
    channel_text = str(channel or "").strip()
    if not raw_text:
        return DeciderIdentity(
            raw=raw_text, channel="", uid="", chat_uid="", via="",
            outcome="machine_key", detail="empty",
        )
    lowered = raw_text.lower()
    if any(lowered.startswith(prefix) for prefix in MACHINE_KEY_PREFIXES):
        return DeciderIdentity(
            raw=raw_text, channel="", uid="", chat_uid="", via="",
            outcome="machine_key", detail="machine_key",
        )
    try:
        if identity.is_uid(raw_text):
            return _resolve_credential_uid(identity.normalize_uid(raw_text))
        channel_key = raw_text
        if lowered.startswith(HUMAN_KEY_PREFIX):
            channel_key = raw_text[len(HUMAN_KEY_PREFIX):].strip()
            if not channel_key:
                return DeciderIdentity(
                    raw=raw_text, channel="", uid="", chat_uid="", via="",
                    outcome="unresolved", detail="empty_channel_key",
                )
        return _resolve_channel_key(raw_text, channel_key, channel_text, claims)
    except Exception as exc:  # noqa: BLE001 - 账本读不动一律 fail closed
        return DeciderIdentity(
            raw=raw_text, channel=channel_text, uid="", chat_uid="", via="",
            outcome="unavailable", detail=str(exc)[:200],
        )


@dataclass(frozen=True)
class ApprovalActor:
    """审批驱动写入可用的审批人归属（``docs/design/approval-identity.md`` §6.1）."""

    uid: str                # canonical 人类 uid；'' = 不可写归属
    outcome: str            # resolved | unresolved | ambiguous | invalid | machine_key | unavailable
    via: str = ""           # credential | binding | binding+link
    code: str = ""          # 稳定失败码（outcome != resolved 时非空）
    detail: str = ""
    link_id: str = ""
    source: str = ""        # decided_by_uid（复核）| decided_by（现解析）
    identity: DeciderIdentity | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == "resolved" and bool(self.uid)


def _check_uid(uid_text: str, *, source: str) -> ApprovalActor:
    """已解析 uid 的复核：仍须是 active human，并跟随 active 链接."""
    try:
        normalized = identity.normalize_uid(uid_text)
    except identity.IdentityError:
        return ApprovalActor(
            uid="", outcome="invalid", code=_actor_error_code("invalid"),
            detail="decided_by_uid_invalid", source=source,
        )
    try:
        lookup = canonical_human_uid(normalized)
    except Exception as exc:  # noqa: BLE001 - 账本读不动一律 fail closed
        return ApprovalActor(
            uid="", outcome="unavailable", code=_actor_error_code("unavailable"),
            detail=str(exc)[:200], source=source,
        )
    if lookup.outcome in ("self", "linked"):
        return ApprovalActor(
            uid=lookup.uid, outcome="resolved", via="credential",
            link_id=lookup.link_id, detail=lookup.detail, source=source,
        )
    outcome = "unavailable" if lookup.outcome == "unavailable" else "invalid"
    return ApprovalActor(
        uid="", outcome=outcome, code=_actor_error_code(outcome),
        link_id=lookup.link_id, detail=lookup.detail, source=source,
    )


def resolve_approval_actor(req) -> ApprovalActor:
    """把已决审批请求的审批人解析成可写归属的 canonical uid（§6.1，只读）.

    1. ``req.decided_by_uid`` 非空 ⇒ 复核它（仍是 active human；跟随 active 链接）；
    2. 否则（老行 / 直接构造的 req）⇒ :func:`resolve_decider` 按原始 ``decided_by`` 现解析；
    3. 任一失败 ⇒ 返回非 ``resolved`` 的 :class:`ApprovalActor`（带稳定失败码），
       调用方 **fail closed**（不写归属、零半截）。
    """
    decided_uid = str(getattr(req, "decided_by_uid", "") or "").strip()
    if decided_uid:
        return _check_uid(decided_uid, source="decided_by_uid")
    raw = str(getattr(req, "decided_by", "") or "").strip()
    decider = resolve_decider(raw, channel="feishu")
    if decider.outcome == "resolved" and decider.uid:
        return ApprovalActor(
            uid=decider.uid, outcome="resolved", via=decider.via,
            link_id=decider.link_id, detail=decider.detail,
            source="decided_by", identity=decider,
        )
    return ApprovalActor(
        uid="", outcome=decider.outcome, code=_actor_error_code(decider.outcome),
        link_id=decider.link_id, detail=decider.detail,
        source="decided_by", identity=decider,
    )


__all__ = [
    "ACTOR_ERROR_CODES",
    "MACHINE_KEY_PREFIXES",
    "OUTCOMES",
    "ApprovalActor",
    "DeciderIdentity",
    "resolve_approval_actor",
    "resolve_decider",
]
