"""UIDRes · 统一身份解析 — 渠道事件 ⇒ uid，**只有这一条解析链**。

真源：``docs/design/unified-uid.md`` §五（解析流程）/ §六（渠道接入契约）

为什么要一个统一解析模块
------------------------
「怎么找到这个人」此前散在各个入口：飞书适配器拿 ``open_id``、Web 拿用户名、
牧笛拿账号 id，各自查各自的旧键。同一个自然人于是有了多个身份。本模块把解析
收成**一条链**，入口只申报 claims：

    渠道事件
      → 适配器按稳定范围（强 → 弱）报 claims
      → UIDRes.resolve() 逐级匹配，命中即停
      → 未命中：allow_create=True 才铸号；否则记 identity_unresolved 并返回 None

解析顺序（固定，命中即停）
--------------------------
1. ``uid`` —— 输入本身就是 16 位 Crockford Base32（形状校验，直通）
2. ``handle`` —— ``identities.handle``
3. ``binding`` —— 按**传入顺序**逐个 ``(channel, claim, external_id)`` 查绑定
4. ``legacy_alias`` —— ``<framework>:<profile>`` 存量别名
5. ``None`` —— 未识别（写 ``identity_unresolved``，同键累加 ``hits``）

纪律 · Discipline
-----------------
- **未识别不丢消息**：返回 ``None`` 而不是抛错，调用方按匿名来源继续处理。
- **弱标识不自动合并**：两个 ``local`` claim 各自建号（两个 uid），要并号必须人工确认。
- **单铸币权 + 并发安全**：``allow_create`` 的「查绑定 → 铸号 → 写绑定」在
  ``BEGIN IMMEDIATE`` 里完成；同一 claim 的并发入站只有一个 uid。

Design: ``docs/design/unified-uid.md`` §五
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Self

from . import identity
from .identity_store import (
    BindingConflict,
    IdentityStore,
    IdentityStoreError,
    _clean,
    split_claims,
)

logger = logging.getLogger(__name__)

#: 匹配来源的取值 · ``matched_by`` values.
MATCHED_BY = ("uid", "handle", "binding", "legacy_alias", "created")


@dataclass(frozen=True)
class ResolveResult:
    """一次解析的结果（原样带 channel / claim / external_id，便于审计）."""

    uid: str | None
    matched_by: str | None
    created: bool
    channel: str
    claim: str
    external_id: str

    @property
    def resolved(self) -> bool:
        return bool(self.uid)

    @property
    def anonymous(self) -> bool:
        """未识别 ⇒ 调用方按匿名来源处理（消息**不丢**）。"""
        return not self.uid


class UIDRes:
    """身份解析器 · Identity resolver.

    Usage::

        res = UIDRes()
        hit = res.resolve("feishu", [("union_id", "on_1"), ("open_id", "ou_1")])
        if hit.anonymous:
            ...  # 按匿名来源处理（消息不丢）
        res.close()

    ``store`` 可注入（测试 / 批量脚本复用同一连接）；不注入则本实例**拥有**一个
    :class:`IdentityStore`，:meth:`close` 时一并关闭。
    """

    def __init__(
        self,
        store: IdentityStore | None = None,
        *,
        db_path: str | None = None,
        busy_timeout_ms: int | None = None,
    ) -> None:
        if store is not None:
            self._store = store
            self._owns_store = False
        else:
            kwargs: dict[str, Any] = {}
            if busy_timeout_ms is not None:
                kwargs["busy_timeout_ms"] = busy_timeout_ms
            self._store = IdentityStore(db_path, **kwargs)
            self._owns_store = True

    # ── 生命周期 ──────────────────────────────────────────────────

    @property
    def store(self) -> IdentityStore:
        return self._store

    def close(self) -> None:
        if self._owns_store:
            self._store.close()

    def __enter__(self) -> Self:
        _ = self._store.connection  # 触发建表（首次启动自动建库）
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ── 解析 ──────────────────────────────────────────────────────

    def resolve(
        self,
        channel: str,
        claims: Sequence[Any],
        *,
        allow_create: bool = False,
        kind: str = "human",
        display_name: str = "",
        handle: str | None = None,
        created_by: str = "",
        binding_only: bool = False,
        scope: str | None = None,
    ) -> ResolveResult:
        """解析一条入站事件的归属 · Resolve an inbound event to a uid.

        Args:
            channel: 渠道名（``feishu`` / ``web`` / ``telegram`` …）。
            claims: ``[(claim, value), ...]``，**按稳定范围从强到弱**传（``union_id``
                在 ``open_id`` 之前）。空值会被跳过。
            allow_create: 未命中时是否铸新号（默认 ``False`` = 只认已有身份）。
            kind: 新建身份的种类（``human`` / ``agent``）。
            display_name: 新建身份的展示名（允许重名，不参与寻址）。
            handle: 新建身份的人类可读地址（撞了不抢，降级为无 handle）。
            created_by: 记进绑定行的创建者（运维线索）。
            binding_only: 跳过「uid 直通」与「handle 匹配」两级，**只认绑定**。
                ``local`` 级 claim（如 Web 用户名）必须开它：uid 与 handle 是全局
                命名空间，一个恰好长得像 uid 的用户名不该被当成某个人的全局地址。
            scope: 铸号时写进绑定行的稳定范围（缺省按 :func:`claim_scope` 推导）。
                ``email`` 这类**跨租户会被混为一谈**的标识必须显式传 ``tenant``
                —— 同一邮箱在租户 A / B 是两个 uid。

        Returns:
            :class:`ResolveResult` —— ``uid is None`` 表示未识别（已记审计行）。

        未识别**不抛错**：设计要求「入站解析失败不丢消息」（§十.4）。
        """
        channel_value = _clean(channel, field="channel")
        pairs = split_claims(claims)
        store = self._store

        # 1. uid 直通：形状合格即认（账本可能还没有行 —— 远端智能体的 uid
        #    在本实例账本里不存在，但它是合法地址，不该被当成「未识别」）。
        # 2. handle（人类可读地址；大小写不敏感）
        #    两级都是**全局命名空间**的匹配；``binding_only`` 时整体跳过
        #    （local claim 不是全局地址：一个长得像 uid 的用户名不许直通）。
        if not binding_only:
            for claim, value in pairs:
                if identity.is_uid(value):
                    return ResolveResult(
                        uid=identity.normalize_uid(value),
                        matched_by="uid",
                        created=False,
                        channel=channel_value,
                        claim=claim,
                        external_id=value,
                    )

            for claim, value in pairs:
                found = store.find_by_handle(value)
                if found is not None:
                    return ResolveResult(
                        uid=found.uid,
                        matched_by="handle",
                        created=False,
                        channel=channel_value,
                        claim=claim,
                        external_id=value,
                    )

        # 3. 绑定（按传入顺序 = 强 → 弱，命中即停；弱 claim 永远不会盖掉强 claim）
        for claim, value in pairs:
            binding = store.lookup_binding(channel_value, claim, value)
            if binding is not None:
                return ResolveResult(
                    uid=binding.uid,
                    matched_by="binding",
                    created=False,
                    channel=channel_value,
                    claim=claim,
                    external_id=value,
                )

        # 4. legacy 别名（``<framework>:<profile>``）
        for claim, value in pairs:
            framework, sep, profile = value.partition(":")
            if not sep or not framework or not profile:
                continue
            alias_uid = store.lookup_legacy_alias(framework, profile)
            if alias_uid:
                return ResolveResult(
                    uid=alias_uid,
                    matched_by="legacy_alias",
                    created=False,
                    channel=channel_value,
                    claim=claim,
                    external_id=value,
                )

        # 5. 未命中 —— 只有显式 allow_create 才铸号
        primary_claim, primary_value = pairs[0]
        if allow_create:
            created = self._create(
                channel=channel_value,
                pairs=pairs,
                kind=kind,
                display_name=display_name,
                handle=handle,
                created_by=created_by,
                scope=scope,
            )
            if created is not None:
                return created

        # 未识别：记审计行（同键累加 hits），**不抛给调用方**
        try:
            hits = store.record_unresolved(channel_value, primary_claim, primary_value)
            logger.debug(
                "[uid_res] 未识别 channel=%s claim=%s hits=%s",
                channel_value,
                primary_claim,
                hits,
            )
        except Exception as exc:  # noqa: BLE001 - 审计失败也不能挡住入站消息
            logger.warning("[uid_res][WARN] ⚠️ 写 identity_unresolved 失败：%s", exc)
        return ResolveResult(
            uid=None,
            matched_by=None,
            created=False,
            channel=channel_value,
            claim=primary_claim,
            external_id=primary_value,
        )

    # ── 铸号 ──────────────────────────────────────────────────────

    def _create(
        self,
        *,
        channel: str,
        pairs: list[tuple[str, str]],
        kind: str,
        display_name: str,
        handle: str | None,
        created_by: str,
        scope: str | None = None,
    ) -> ResolveResult | None:
        """未命中 + ``allow_create`` ⇒ 铸 uid + 写 identities + 写绑定.

        并发：整段在 ``BEGIN IMMEDIATE`` 里；同一 ``(channel, claim, value)`` 的
        第二个入站会在锁释放后重新看到绑定，于是拿**同一个** uid（不双铸）。

        Returns:
            成功 ⇒ :class:`ResolveResult`（``created=True``）；DB 故障 ⇒ ``None``
            （由调用方走「未识别」分支，消息仍然不丢）。
        """
        claim, value = pairs[0]
        store = self._store
        try:
            with store.transaction():
                existing = store.lookup_binding(channel, claim, value)
                if existing is not None:  # 并发赢家已经建好了
                    return ResolveResult(
                        uid=existing.uid,
                        matched_by="binding",
                        created=False,
                        channel=channel,
                        claim=claim,
                        external_id=value,
                    )
                archived = store.lookup_binding(channel, claim, value, include_revoked=True)
                if archived is not None:
                    # 这条标识**已被解绑**（软删）。自动建号 = 替人重新认领一个
                    # 已作废的标识（弱标识之间不许自动合并）⇒ 交给人工确认。
                    logger.info(
                        "[uid_res] %s/%s/%s 的绑定已解绑（原 uid=%s），"
                        "本次不自动重建 —— 需显式 bind(allow_move=True) 确认",
                        channel,
                        claim,
                        value,
                        archived.uid,
                    )
                    return None
                record = self._mint_identity(kind, display_name=display_name, handle=handle)
                store.bind(
                    channel, claim, value, record.uid, scope=scope, created_by=created_by
                )
                # 同一次事件里的其余 claim：**只补新键**，已指向别人的一律跳过
                # （弱标识不自动合并 —— 抢别人的绑定等于偷偷并号）。
                for extra_claim, extra_value in pairs[1:]:
                    if (
                        store.lookup_binding(
                            channel, extra_claim, extra_value, include_revoked=True
                        )
                        is not None
                    ):
                        continue
                    try:
                        store.bind(
                            channel,
                            extra_claim,
                            extra_value,
                            record.uid,
                            scope=scope,
                            created_by=created_by,
                        )
                    except BindingConflict:
                        logger.debug(
                            "[uid_res] 跳过已被占用的次级绑定 %s/%s", extra_claim, extra_value
                        )
        except (sqlite3.IntegrityError, BindingConflict) as exc:
            # 唯一约束兜底（理论上被 BEGIN IMMEDIATE 挡住，这里只做最后一道保险）
            winner = store.lookup_binding(channel, claim, value)
            if winner is not None:
                return ResolveResult(
                    uid=winner.uid,
                    matched_by="binding",
                    created=False,
                    channel=channel,
                    claim=claim,
                    external_id=value,
                )
            logger.warning("[uid_res][WARN] ⚠️ 铸号冲突且查不到绑定：%s", exc)
            return None
        except (sqlite3.Error, IdentityStoreError) as exc:
            logger.warning("[uid_res][WARN] ⚠️ 铸号失败（本次按未识别处理）：%s", exc)
            return None

        logger.info(
            "[uid_res] 已铸号 uid=%s channel=%s claim=%s kind=%s",
            record.uid,
            channel,
            claim,
            kind,
        )
        return ResolveResult(
            uid=record.uid,
            matched_by="created",
            created=True,
            channel=channel,
            claim=claim,
            external_id=value,
        )

    def _mint_identity(self, kind: str, *, display_name: str, handle: str | None):
        """铸一条身份；handle 撞了就降级为无 handle（地址被占 ≠ 不能建号）。"""
        try:
            return self._store.create_identity(kind, handle=handle, display_name=display_name)
        except IdentityStoreError as exc:
            if "handle 已被占用" not in str(exc):
                raise
            logger.info("[uid_res] handle %r 已被占用，本次建号不带 handle", handle)
            return self._store.create_identity(kind, display_name=display_name)


def resolve(
    channel: str,
    claims: Sequence[Any],
    *,
    allow_create: bool = False,
    kind: str = "human",
    display_name: str = "",
    handle: str | None = None,
    created_by: str = "",
    binding_only: bool = False,
    scope: str | None = None,
    store: IdentityStore | None = None,
    db_path: str | None = None,
) -> ResolveResult:
    """一次性解析（自建连接，用完即关）· One-shot resolve.

    渠道适配器的默认入口；批量场景请复用 :class:`UIDRes`（省一次建连）。
    """
    with UIDRes(store, db_path=db_path) as resolver:
        return resolver.resolve(
            channel,
            claims,
            allow_create=allow_create,
            kind=kind,
            display_name=display_name,
            handle=handle,
            created_by=created_by,
            binding_only=binding_only,
            scope=scope,
        )


__all__ = ["MATCHED_BY", "ResolveResult", "UIDRes", "resolve"]
