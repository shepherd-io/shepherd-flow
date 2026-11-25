"""MCP 侧的智能体身份解析 · Agent identity at the MCP edge.

智能体不持有内核令牌。它向 MCP 出示**牧笛身份**（agent_id + 牧笛 token），
MCP 按内核账本把这个身份解析成**内核 uid**，再为它铸一把短 TTL 凭据代其调用。

解析顺序（内核为权威，牧笛只提供映射）：

1. ``SHEPHERD_MCP_AGENT`` 直接就是内核 uid（``identities`` 里有这条）→ 用
2. 否则当作牧笛 uid，查 ``account_bindings(channel='flute')`` 拿到内核 uid
3. 再否则当作牧笛 handle（``flute_agents.display_name``）反查 agent_id 再映射

第 2/3 步就是「启用牧笛时做的一次性映射」在运行时被用上的地方。
"""

from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, field

DEFAULT_TOKEN_TTL = 3600
DEFAULT_API_URL = "http://127.0.0.1:8767"


class IdentityError(RuntimeError):
    """身份解析失败（缺配置 / 未注册 / 未映射 / 已停用）。"""


@dataclass
class Session:
    """一次 MCP 会话对应的内核身份。"""

    uid: str
    handle: str
    api_url: str
    token_ttl: int = DEFAULT_TOKEN_TTL
    flute_uid: str = ""
    token: str = field(default="", repr=False)
    expires_at: float = 0.0

    def fresh_token(self) -> str:
        """返回可用凭据；临期（60 秒内）自动续铸。"""
        if self.token and time.time() < self.expires_at - 60:
            return self.token
        self.refresh()
        return self.token

    def refresh(self) -> None:
        from shepherd.flow.credentials import mint_key
        from shepherd.flow.db import get_flow_db_path

        conn = sqlite3.connect(str(get_flow_db_path()), timeout=10.0)
        try:
            self.token = mint_key(
                conn,
                self.uid,
                label="mcp",
                ttl_seconds=self.token_ttl,
            )
            conn.commit()
        finally:
            conn.close()
        self.expires_at = time.time() + self.token_ttl


def _identity_db() -> str:
    from shepherd.identity_store import get_identity_db_path

    return str(get_identity_db_path())


def _flute_db() -> str:
    raw = os.environ.get("SHEPHERD_MCP_FLUTE_DB", "").strip()
    if raw:
        return raw
    from shepherd.flow.flute_identity import _default_flute_db  # noqa: PLC0415

    return _default_flute_db()


def _ro(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    return conn


def _kernel_uid_for(external_id: str, claim: str = "default") -> str:
    """牧笛 uid → 内核 uid（只读 account_bindings）。"""
    conn = _ro(_identity_db())
    try:
        row = conn.execute(
            "SELECT uid FROM account_bindings WHERE channel='flute'"
            " AND external_id=? AND claim=? AND (revoked_at IS NULL OR revoked_at='')",
            (external_id, claim),
        ).fetchone()
    finally:
        conn.close()
    return str(row["uid"]) if row else ""


def _is_kernel_uid(candidate: str) -> bool:
    conn = _ro(_identity_db())
    try:
        row = conn.execute(
            "SELECT uid, status FROM identities WHERE uid=?", (candidate,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return False
    if str(row["status"] or "").lower() == "suspended":
        raise IdentityError(f"内核账号 {candidate} 已停用")
    return True


def _verify_flute_agent(agent: str, token: str) -> tuple[str, str]:
    """校验牧笛 token，返回 (agent_id, display_name)。

    只读牧笛账本；账本读不动时**拒绝**而不是放行 —— 身份校验不能靠猜。
    """
    path = _flute_db()
    if not os.path.isfile(path):
        raise IdentityError(f"牧笛账本不存在：{path}")
    try:
        conn = _ro(path)
    except sqlite3.Error as exc:  # pragma: no cover - 环境相关
        raise IdentityError(f"牧笛账本打不开：{exc}") from exc
    try:
        row = conn.execute(
            "SELECT agent_id, display_name, flute_token FROM flute_agents"
            " WHERE agent_id=? OR display_name=?",
            (agent, agent),
        ).fetchone()
        if not row:
            raise IdentityError(f"牧笛账本里没有智能体 {agent!r}（未注册）")
        if token and str(row["flute_token"]) != token:
            raise IdentityError("牧笛令牌不匹配")
        agent_id = str(row["agent_id"])
        handle = str(row["display_name"] or agent_id)
        account = conn.execute(
            "SELECT status FROM accounts WHERE uid=?", (agent_id,)
        ).fetchone()
        if account and str(account["status"]).lower() != "active":
            raise IdentityError(f"牧笛账号 {agent_id} 状态为 {account['status']}")
        return agent_id, handle
    finally:
        conn.close()


def resolve_session(
    agent: str = "",
    *,
    flute_token: str = "",
    api_url: str = "",
    token_ttl: int = DEFAULT_TOKEN_TTL,
) -> Session:
    """把「谁在调用」解析成一个可用的内核会话。"""
    agent = (agent or os.environ.get("SHEPHERD_MCP_AGENT", "")).strip()
    flute_token = flute_token or os.environ.get("SHEPHERD_MCP_FLUTE_TOKEN", "")
    api_url = (api_url or os.environ.get("SHEPHERD_API_URL", "") or DEFAULT_API_URL).rstrip("/")

    if not agent:
        raise IdentityError(
            "缺少 SHEPHERD_MCP_AGENT：内核 uid 或牧笛 uid 二者之一"
        )

    # 1) 已经是内核 uid
    if _is_kernel_uid(agent):
        return Session(uid=agent, handle=agent, api_url=api_url, token_ttl=token_ttl)

    # 2) 牧笛 uid → 映射
    uid = _kernel_uid_for(agent)
    if uid:
        return Session(
            uid=uid, handle=agent, api_url=api_url, token_ttl=token_ttl, flute_uid=agent
        )

    # 3) 牧笛 handle → agent_id → 映射
    if os.path.isfile(_flute_db()):
        agent_id, handle = _verify_flute_agent(agent, flute_token)
        uid = _kernel_uid_for(agent_id)
        if uid:
            return Session(
                uid=uid,
                handle=handle,
                api_url=api_url,
                token_ttl=token_ttl,
                flute_uid=agent_id,
            )
        raise IdentityError(
            f"牧笛账号 {agent_id} 已注册，但没有映射到任何内核 uid；"
            f"先运行 credentials bind-flute --uid <内核 uid> --flute-uid {agent_id}"
        )

    raise IdentityError(
        f"{agent!r} 既不是内核 uid，也不在牧笛账本里；先注册再建映射"
    )
