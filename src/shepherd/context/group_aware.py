"""群聊感知 — GroupAware 注入器。

私聊：原有逻辑（MemoryInjector）
群聊：按 mentions[] 为每个被 @ 的用户注入其画像+记忆
     - 隐私隔离：A 的记忆不暴露给 B
     - 无人 @ → 仅注入 Agent 本体记忆

Usage:
    from shepherd.context.group_aware import GroupAwareInjector

    injector = GroupAwareInjector(backend)
    # 群聊
    block = await injector.inject_for_mentions(["ou_abc", "ou_def"], "<agent-profile>")
    # 私聊/无人@
    block = await injector.inject_shared_only("<agent-profile>")
"""

from __future__ import annotations

from typing import Optional

from ..memory_backend import MemoryBackend, MemoryRecord
from .injection_config import (
    MemoryInjectionLimits,
    require_positive_int,
    resolve_injection_limits,
)


class GroupAwareInjector:
    """群聊中的用户感知记忆注入。

    Usage::

        injector = GroupAwareInjector(backend)
        block = await injector.inject_for_mentions(
            mentioned_user_ids=["ou_abc", "ou_def"],
            agent_profile="<agent-profile>",
        )
    """

    def __init__(
        self,
        backend: MemoryBackend,
        user_memory_limit: int | None = None,
        agent_memory_limit: int | None = None,
        limits: MemoryInjectionLimits | None = None,
    ):
        """数量上限来自配置（``memory.injection.group_user`` / ``group_agent``）。

        显式参数（``user_memory_limit`` / ``agent_memory_limit``）优先；
        都没有时用 ``limits``（已解析的注入配置）；``limits is None`` ⇒ 默认配置。
        """
        resolved = limits if limits is not None else resolve_injection_limits()
        self.backend = backend
        self.user_memory_limit = require_positive_int(
            "group_user",
            user_memory_limit if user_memory_limit is not None else resolved.group_user,
        )
        self.agent_memory_limit = require_positive_int(
            "group_agent",
            agent_memory_limit if agent_memory_limit is not None else resolved.group_agent,
        )

    async def inject_for_mentions(
        self,
        mentioned_user_ids: list[str],
        agent_profile: str,
    ) -> str:
        """为每个被 @ 的用户注入其画像 + 记忆。

        隐私隔离规则：
        - 用户 A 的记忆只注入到 @A 的消息上下文中
        - 绝不将用户 A 的记忆暴露给用户 B
        - Agent 本体记忆总是注入

        Returns 格式化的注入文本。
        """
        parts: list[str] = []

        if not mentioned_user_ids:
            # 无人 @ → 仅 Agent 本体记忆
            return await self.inject_shared_only(agent_profile)

        # 为每个被 @ 的用户注入记忆
        for user_id in mentioned_user_ids:
            user_block = await self._inject_for_user(user_id, agent_profile)
            if user_block:
                parts.append(user_block)

        # Agent 本体记忆
        agent_block = await self._inject_agent_memory(agent_profile)
        if agent_block:
            parts.append(agent_block)

        return "\n\n".join(parts) if parts else ""

    async def inject_shared_only(self, agent_profile: str) -> str:
        """群聊中未 @ 特定用户时，仅注入 Agent 本体记忆。"""
        agent_block = await self._inject_agent_memory(agent_profile)
        return agent_block or ""

    # ── 内部 ──────────────────────────────────────

    async def _inject_for_user(
        self, user_id: str, agent_profile: str
    ) -> str:
        """为单个用户构建记忆注入块。"""
        lines: list[str] = []

        # 用户记忆
        memories = await self.backend.retrieve(
            user_id, scope="user", limit=self.user_memory_limit
        )
        if memories:
            lines.append(f"## 用户 {user_id[-8:]} 的记忆")
            for m in memories:
                lines.append(
                    f"- {m.predicate}: {m.object}"
                    f"{f' (置信度 {m.confidence:.1f})' if m.confidence > 0 else ''}"
                )

        # 共享层画像
        profile_traits = await self._get_shared_profile(user_id)
        if profile_traits:
            lines.append(f"## 用户 {user_id[-8:]} 的画像")
            for t in profile_traits:
                lines.append(f"- {t['trait_key']}: {t['trait_value']}")

        return "\n".join(lines) if len(lines) > 1 else ""

    async def _inject_agent_memory(self, agent_profile: str) -> str:
        """注入 Agent 本体记忆。"""
        memories = await self.backend.retrieve(
            None, scope="agent", agent_profile=agent_profile, limit=self.agent_memory_limit
        )
        if not memories:
            return ""

        lines = ["## Agent 记忆"]
        for m in memories:
            lines.append(f"- {m.predicate}: {m.object}")
        return "\n".join(lines)

    async def _get_shared_profile(self, user_id: str) -> list[dict]:
        """获取用户的共享层画像 traits（只读该 user 的 ``layer='shared'`` 行）。"""
        import sqlite3

        conn = sqlite3.connect(self.backend.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """SELECT trait_key, trait_value FROM user_profiles
                   WHERE user_id = ? AND layer = 'shared'""",
                (user_id,),
            ).fetchall()
            return [{"trait_key": r["trait_key"], "trait_value": r["trait_value"]} for r in rows]
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()
