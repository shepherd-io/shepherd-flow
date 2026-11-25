"""牧笛（Flute）身份对账 · Identity federation with the Flute account ledger.

## 为什么需要这个模块

设计要求「每个智能体必须关联一个人类账号，且不能信任请求体 / 普通 Header 里自报的
UID」。内核的答案分两段：

1. **签发时验一次**（本模块）：铸凭据那一刻，拿 uid 去牧笛账本核对 —— 存在、
   ``kind='agent'``、``status='active'``。通过才铸。
2. **运行时不再问牧笛**（``api/auth.py``）：令牌 → ``agent_keys`` 行 → uid/owner_uid。
   牧笛挂了不影响内核派活；每个请求都去查牧笛既慢又把可用性绑在一起。

于是「信任」被收敛到一个点：**凭据是谁铸的**。铸凭据是写侧动作，接口进程做不到
（identity.db 只读 + 凭据模块在 flow/ 侧），这条边界见 ``docs/api-deploy.md`` §1。

## 撤权怎么生效

牧笛把账号停用（``status != 'active'``）或删号之后，内核里的旧凭据不会自己失效 ——
所以有 :func:`sync_revocations`：遍历内核里仍有效的凭据，凡是对应牧笛账号已不可用的，
一律吊销，并返回一份对账报告。运维侧用
``python -m shepherd.flow.credentials sync-flute`` 跑（建议每日 cron）。

Design: docs/design/identity-federation.md

## 边界（写清楚，避免被当成 SSO）

- 本模块**只读**牧笛库（``mode=ro&immutable=1`` 打不开就用 ``mode=ro``）：绝不写牧笛账本
- 不校验「owner 是不是真的人类」——牧笛 ``accounts.owner_uid`` 目前多数为空；
  owner 由铸造者显式给出并落库，属于**声明**而非证明。要做成证明，得牧笛先把
  owner 关系填实（这是牧笛侧的活）
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass

def _default_flute_db() -> str:
    """牧笛账本默认位置。

    不能用 ``os.path.expanduser("~")``：多智能体框架常把 ``HOME`` 指到
    **profile 私有目录**，于是「默认路径」变成那个空目录，症状是
    **在场账号被判成不在账本里**。这里按 /etc/passwd 的真实家目录解析，
    并允许 ``SHEPHERD_FLUTE_DB`` 覆盖。
    """
    override = os.environ.get("SHEPHERD_FLUTE_DB", "").strip()
    if override:
        return os.path.expanduser(override)
    try:
        import pwd

        home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # pragma: no cover - 极端环境兜底
        home = os.path.expanduser("~")
    return os.path.join(home, ".shepherd-flute", "data", "flute.db")


#: 牧笛账本默认位置（与 shepherd-flute 的部署一致）
DEFAULT_FLUTE_DB = _default_flute_db()


@dataclass(frozen=True)
class FluteAccount:
    uid: str
    handle: str
    kind: str
    status: str
    owner_uid: str

    @property
    def usable(self) -> bool:
        """能不能拿它铸内核凭据。"""
        return self.kind == "agent" and self.status == "active"


def _connect_ro(path: str) -> sqlite3.Connection | None:
    if not os.path.isfile(path):
        return None
    # 先试普通只读：牧笛是 WAL 库，未 checkpoint 的行只存在于 -wal 里，
    # ``immutable=1`` 会**忽略 -wal** ⇒ 读到旧快照、把在场账号判成「不在账本里」。
    # 只有普通只读打不开（例如牧笛进程不在、缺 -shm）时才退到 immutable。
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=2.0)
        except sqlite3.Error:
            return None
    conn.row_factory = sqlite3.Row
    return conn


def lookup(uid: str, flute_db: str = "") -> FluteAccount | None:
    """在牧笛账本里查一个 uid（查不到 / 库读不动 ⇒ ``None``）。"""
    target = flute_db or DEFAULT_FLUTE_DB
    conn = _connect_ro(target)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT uid, handle, kind, status, COALESCE(owner_uid, '') AS owner_uid"
            " FROM accounts WHERE uid = ?",
            (str(uid),),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return FluteAccount(
        uid=str(row["uid"]),
        handle=str(row["handle"]),
        kind=str(row["kind"]),
        status=str(row["status"]),
        owner_uid=str(row["owner_uid"]),
    )


class FluteRejected(ValueError):
    """牧笛账本不允许这个 uid —— 消息里写清是哪一级不过。"""


def require_usable(uid: str, flute_db: str = "") -> FluteAccount:
    """铸造前的硬闸门：库读不动、uid 查不到、非 agent、非 active 一律拒绝。"""
    target = flute_db or DEFAULT_FLUTE_DB
    if not os.path.isfile(target):
        raise FluteRejected(
            f"牧笛账本不可见（{target}）：要么装牧笛，要么显式 --allow-unregistered 放行"
        )
    account = lookup(uid, target)
    if account is None:
        raise FluteRejected(f"uid {uid} 不在牧笛账本里（未注册 ≠ 伪造，但都不是可信任主体）")
    if account.kind != "agent":
        raise FluteRejected(f"uid {uid} 的 kind={account.kind}，内核只给 agent 发凭据")
    if account.status != "active":
        raise FluteRejected(f"uid {uid} 在牧笛侧 status={account.status}（停用 / 注销）")
    return account


def sync_bindings(
    flow_conn: sqlite3.Connection,
    identity_db: str,
    flute_db: str = "",
    *,
    revoke_keys: bool = True,
    apply: bool = True,
) -> dict:
    """牧笛侧不可用 ⇒ 解除映射（并默认同时吊销该内核 uid 的凭据）。

    口径（产品决定）：**严格联动** —— 牧笛停用/注销即视为内核侧停用，映射与凭据一起收。
    理由：牧笛侧已经不承认这个主体，内核还认它 = 两个系统说两套话。

    两条安全阀：
    - 牧笛库读不动 ⇒ **一条都不动**，报告 ``flute_db_unavailable``
      （宁可漏一轮，也不能因为对不上账就把全员踢下线）
    - ``apply=False`` ⇒ 只报告 ``revoke`` / ``unbind`` 计划，不写库

    映射只认 ``account_bindings`` 里 ``channel='flute'`` 的活行；内核 uid 本身不动
    （身份不可变），只是这条映射失效、凭据作废。
    """
    target = flute_db or DEFAULT_FLUTE_DB
    report: dict = {"unbound": [], "revoked": [], "kept": 0, "flute_db": target}
    if not os.path.isfile(target):
        report["error"] = "flute_db_unavailable"
        return report

    conn = sqlite3.connect(f"file:{identity_db}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT uid, channel, claim, external_id FROM account_bindings"
            " WHERE channel = 'flute' AND (revoked_at IS NULL OR revoked_at = '')"
        ).fetchall()
    except sqlite3.Error as exc:
        report["error"] = f"identity_db_unreadable: {exc}"
        return report
    finally:
        conn.close()

    from shepherd.identity_store import IdentityStore

    store = IdentityStore(identity_db)
    for row in rows:
        uid = str(row["uid"])
        external = str(row["external_id"])
        claim = str(row["claim"])
        account = lookup(external, target)
        if account is not None and account.usable:
            report["kept"] += 1
            continue
        report["revoked"].append(uid)
        report["unbound"].append({"uid": uid, "claim": claim, "external_id": external})
        if not apply:
            continue
        try:
            store.unbind("flute", claim, external)
        except Exception as exc:  # noqa: BLE001 - 单条失败不打断整轮
            report.setdefault("errors", []).append(f"unbind {uid}: {exc}")
        if revoke_keys:
            flow_conn.execute(
                "UPDATE agent_keys SET revoked_at_ms ="
                " CAST(strftime('%s','now') AS INTEGER) * 1000"
                " WHERE uid = ? AND revoked_at_ms IS NULL",
                (uid,),
            )
    return report
