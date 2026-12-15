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

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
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
    key_hash: str = field(default="", repr=False)

    def fresh_token(self) -> str:
        """返回可用凭据；临期（60 秒内）自动续铸。"""
        if self.token and time.time() < self.expires_at - 60:
            return self.token
        self.refresh()
        return self.token

    def refresh(self) -> None:
        """续铸：**只替换本会话上一次铸出的那把凭据**。

        同一 uid 可以有多个并发 MCP session（一个进程一个会话）。续铸不能
        按 ``uid + label`` 全量吊销 —— 那会把别的会话的可用凭据一起踢掉。
        本会话记录自己上一次铸出的 ``key_hash``，同事务里铸新 + 吊销旧；
        首次续铸没有旧行 ⇒ 只铸不吊销。
        """
        from shepherd.flow.credentials import hash_api_key, mint_key
        from shepherd.flow.db import get_flow_db_path

        conn = sqlite3.connect(str(get_flow_db_path()), timeout=10.0)
        previous_hash = self.key_hash
        try:
            token = mint_key(
                conn,
                self.uid,
                label="mcp",
                ttl_seconds=self.token_ttl,
            )
            if previous_hash:
                conn.execute(
                    "UPDATE agent_keys SET status='revoked', revoked_at_ms=?"
                    " WHERE key_hash=? AND uid=? AND revoked_at_ms IS NULL",
                    (int(time.time() * 1000), previous_hash, self.uid),
                )
            conn.commit()
        finally:
            conn.close()
        self.token = token
        self.key_hash = hash_api_key(token)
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


def _kernel_status(uid: str) -> str | None:
    """内核身份状态；账本里没有这条 ⇒ ``None``。"""
    conn = _ro(_identity_db())
    try:
        row = conn.execute(
            "SELECT status FROM identities WHERE uid=?", (uid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return (str(row["status"] or "").strip().lower()) or "active"


def _assert_kernel_active(uid: str) -> None:
    """边界统一判定：目标内核身份必须存在且 ``status == active``。

    账本里合法的状态只有 ``active`` / ``disabled``（历史遗留的 ``suspended``
    同样算非 active）。非 active 一律在建立 session **之前**拒，而不是等业务
    调用时再 403；错误文案必须明确包含「已停用」。
    """
    status = _kernel_status(uid)
    if status is None:
        raise IdentityError(f"目标内核身份 {uid} 不存在")
    if status != "active":
        raise IdentityError(f"内核账号 {uid} 已停用（status={status}）")


def _is_kernel_uid(candidate: str) -> bool:
    return _kernel_status(candidate) is not None


def _flute_uid_for_kernel(uid: str, claim: str = "default") -> str:
    """内核 uid → 牧笛 uid（未解绑的映射）。没有映射说明该账号没接牧笛。"""
    conn = _ro(_identity_db())
    try:
        row = conn.execute(
            "SELECT external_id FROM account_bindings WHERE channel='flute'"
            " AND uid=? AND claim=? AND (revoked_at IS NULL OR revoked_at='')",
            (uid, claim),
        ).fetchone()
    finally:
        conn.close()
    return str(row["external_id"]) if row else ""


def _flute_url() -> str:
    """牧笛上游接口根：**调用时**走唯一 resolver ``identity.flute_api_base()``。

    #85 之前这里直接读旧变量 ``SHEPHERD_FLUTE_URL`` 并回落到本机常量 ——
    远程部署下 MCP 的 ``/api/v1/me`` 校验会打回 localhost（和出站工具不同源）。
    旧名兼容只允许留在 resolver 内部。
    """
    from shepherd import identity as _kernel_identity

    return _kernel_identity.flute_api_base()


def _flute_me(token: str) -> dict:
    """调牧笛 ``GET /api/v1/me`` 验证凭据，返回账号事实（uid / handle / kind / status）。

    不读牧笛内部表：凭据的存储形态（明文 / 哈希）是牧笛的事，验证方式也必须是它
    提供的正式接口 —— 否则牧笛换存储，MCP 就跟着坏。
    """
    if not token:
        raise IdentityError("缺少牧笛令牌：接了牧笛的账号必须验令牌（SHEPHERD_MCP_FLUTE_TOKEN）")
    req = urllib.request.Request(
        f"{_flute_url()}/me",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            payload = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise IdentityError("牧笛令牌无效、已撤销或账号已停用") from exc
        raise IdentityError(f"牧笛校验失败：HTTP {exc.code}") from exc
    except (urllib.error.URLError, ValueError) as exc:
        raise IdentityError(f"牧笛不可达，无法校验身份：{exc}") from exc
    if not isinstance(payload, dict) or not payload.get("uid"):
        raise IdentityError("牧笛 /api/v1/me 返回体里没有 uid")
    return payload


def _verify_flute_agent(agent: str, token: str) -> tuple[str, str]:
    """校验牧笛令牌，并确认它对应的账号就是声明的那一个。"""
    me = _flute_me(token)
    uid = str(me.get("uid") or "")
    handle = str(me.get("handle") or me.get("display_name") or uid)
    status = str(me.get("status") or "active").lower()
    if status != "active":
        raise IdentityError(f"牧笛账号 {uid} 已停用（status={status}）")
    wanted = str(agent or "").strip()
    if wanted and wanted not in (uid, handle, str(me.get("display_name") or "")):
        raise IdentityError(
            f"令牌对应的是 {handle}（{uid}），与声明的 {wanted!r} 不一致"
        )
    return uid, handle


def resolve_session(
    agent: str = "",
    *,
    flute_token: str = "",
    api_url: str = "",
    token_ttl: int = DEFAULT_TOKEN_TTL,
    trust_local: bool | None = None,
) -> Session:
    """把「谁在调用」解析成一个可用的内核会话。

    身份纪律：**只要能验，就必须验**。
    - 账号接了牧笛（有 account_bindings 映射）⇒ 必须给对牧笛令牌
    - 账号没接牧笛（纯内核部署）⇒ 无从校验，需显式信任本机（`trust_local`
      或 `SHEPHERD_MCP_TRUST_LOCAL=1`）；集群里没有牧笛时可默认信任
    """
    agent = (agent or os.environ.get("SHEPHERD_MCP_AGENT", "")).strip()
    flute_token = flute_token or os.environ.get("SHEPHERD_MCP_FLUTE_TOKEN", "")
    api_url = (api_url or os.environ.get("SHEPHERD_API_URL", "") or DEFAULT_API_URL).rstrip("/")
    ledger_exists = os.path.isfile(_flute_db())
    if trust_local is None:
        raw = os.environ.get("SHEPHERD_MCP_TRUST_LOCAL", "").strip().lower()
        trust_local = (raw in ("1", "true", "yes")) or not ledger_exists

    if not agent:
        raise IdentityError(
            "缺少 SHEPHERD_MCP_AGENT：内核 uid 或牧笛 uid 二者之一"
        )

    # 1) 已经是内核 uid
    if _is_kernel_uid(agent):
        _assert_kernel_active(agent)
        bound = _flute_uid_for_kernel(agent)
        if bound:
            _verify_flute_agent(bound, flute_token)  # 令牌必须对得上，否则拒
            return Session(uid=agent, handle=agent, api_url=api_url,
                           token_ttl=token_ttl, flute_uid=bound)
        if not trust_local:
            raise IdentityError(
                f"内核账号 {agent} 没有牧笛映射，且不接受未验证的本机身份；"
                "确属纯内核部署时设 SHEPHERD_MCP_TRUST_LOCAL=1"
            )
        return Session(uid=agent, handle=agent, api_url=api_url, token_ttl=token_ttl)

    # 2) 牧笛 uid → 映射（必须验令牌）
    uid = _kernel_uid_for(agent)
    if uid:
        _verify_flute_agent(agent, flute_token)
        _assert_kernel_active(uid)
        return Session(
            uid=uid, handle=agent, api_url=api_url, token_ttl=token_ttl, flute_uid=agent
        )

    # 3) 牧笛 handle → agent_id → 映射
    if os.path.isfile(_flute_db()):
        agent_id, handle = _verify_flute_agent(agent, flute_token)
        uid = _kernel_uid_for(agent_id)
        if uid:
            _assert_kernel_active(uid)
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
