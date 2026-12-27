"""FluteAdapter — 牧笛平台适配器 · Flute Post Platform Adapter  v3.1

Implements ``PlatformAdapter`` for Flute Post (牧笛):
- WebSocket v3.0 via /ws?token=xxx (receives DM + channel messages)
- HTTP POST for outbound messages (channel + point-to-point)
- Self-message filtering (skip messages sent by this agent)
- Token-based authentication (auto-generate)
- v3.1: Built-in Feishu bridge (fire-and-forget lark-cli)
- v3.0: SSE → WebSocket migration, SSE code removed

Design: docs/contracts/a2a-contract.md
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from .... import flute_target
from ....paths import get_flute_db_path, get_profiles_dir

logger = logging.getLogger(__name__)

try:
    import websockets as _ws_lib
except ImportError:
    _ws_lib = None

# ── v4.6 F4 · 连接层健康检查（客户端自知失联）────────────────────────
# 接线前：连接的生死完全托付给底层库与对端 —— 对端静默消失（keepalive 判死、
# 链路半开、服务端重启但客户端未重连）时，`async for raw in ws` 会一直挂着，
# **客户端既不知道自己已失联，也不会重连**（实测某入站通道静默失效 1.5 小时，
# 双方都不知情）。设计依据：docs/design/message-reliability.md 附录 F4。
#   开关：FLUTE_WS_HEALTH_CHECK=0 摘除（回到接线前行为）
#   FLUTE_WS_HEALTH_INTERVAL  检查间隔（秒，默认 20）
#   FLUTE_WS_HEALTH_TIMEOUT   等 pong 超时（秒，默认 25）⇒ 超时即判失联
#   FLUTE_WS_HEALTH_STALE     收帧静默多久算「可疑」（秒，默认 90；只告警不断连，
#                             同一段静默**只报一次**，收到入站帧后复位）
_WS_HEALTH_CHECK = os.environ.get("FLUTE_WS_HEALTH_CHECK", "1") != "0"
_WS_HEALTH_INTERVAL = float(os.environ.get("FLUTE_WS_HEALTH_INTERVAL", "20"))
_WS_HEALTH_TIMEOUT = float(os.environ.get("FLUTE_WS_HEALTH_TIMEOUT", "25"))
_WS_HEALTH_STALE = float(os.environ.get("FLUTE_WS_HEALTH_STALE", "90"))

# ── v4.6 F3 · 双侧心跳参数对齐（连接不该无故被判死）──────────────────
# 接线前：客户端 `_ws_lib.connect(ping_interval=20, ping_timeout=20)`，服务端不传参
# 吃库默认 20/20 —— 双侧都是「20 秒不回就判死」。只要任一侧事件循环被一次长回调
# 占住 >20s，对端就会**单方面**把一条其实还活着的连接判死（实测事故的起点）。
# 现在的分工：
#   服务端 30 / 90（宽）—— 不轻易判死客户端；
#   客户端 20 / 60 —— 客户端**主动**探测，且比服务端更早发现自己失联（60 < 90），
#                     这样「谁先发现断链」总是客户端（F4 客户端自知）。
# 摘除：FLUTE_WS_PING_INTERVAL=20 FLUTE_WS_PING_TIMEOUT=20 回到接线前取值。
_WS_PING_INTERVAL = float(os.environ.get("FLUTE_WS_PING_INTERVAL", "20"))
_WS_PING_TIMEOUT = float(os.environ.get("FLUTE_WS_PING_TIMEOUT", "60"))

# ── 凭据登记 · Credential registration ──────────────────────────────────────
# 判据（`docs/design/configuration.md` §7.3）：**配置类错误不按瞬时故障重试**。
# 凭据**不进配置文件**：配置只声明"要不要用这个通道"，登记出来的凭据是运行期资产，
# 落盘在实例目录下的独立文件（0600），不写回实例配置 —— 避免把凭据写进人编辑的文件。
_TOKEN_CACHE_FILENAME = "flute-token"
#: 私有用途关闭码（4xxx）= 对端明确拒绝本次会话（缺凭据/未授权）。
#: 这类拒绝重连无意义 —— 现象是"连接失败"，根因在凭据，无限重连只会把根因藏起来。
_FATAL_CLOSE_CODES = range(4000, 5000)


def token_cache_path(profile_id: str) -> str:
    """运行期登记凭据的落盘位置（实例目录下的独立文件）。"""
    return os.path.join(get_profiles_dir(), profile_id, _TOKEN_CACHE_FILENAME)


def read_cached_token(profile_id: str) -> str:
    """读已登记的凭据；不存在或不可读 → 空串。"""
    try:
        with open(token_cache_path(profile_id), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def write_cached_token(profile_id: str, token: str) -> bool:
    """落盘已登记的凭据（0600）。写失败只返回 False —— 登记是旁路，不弄死通道。"""
    path = token_cache_path(profile_id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handle = os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        )
        with handle:
            handle.write(token)
        return True
    except OSError as exc:
        print(f"[flute] 凭据落盘失败（不影响本次会话）: {exc}", flush=True)
        return False


# ── 设备标识 · Device id ────────────────────────────────────────────────────
# 作用域是**账号内**：uid 回答「你是谁」，device_id 回答「你的哪一台客户端」。
# 服务端按 (uid, device_id) 分桶维护投递队列与已读游标，所以同一账号的多台设备
# 各收一份、各自记进度。它没有语义、不跨账号唯一、也不需要注册 —— 客户端生成
# 一次、长期复用；换设备/重装就是新 id（旧设备的队列会自然过期）。
_DEVICE_ID_FILENAME = "device_id"
_SYNC_CURSORS_FILENAME = "flute-sync.json"
_DEVICE_ID_MAX = 64


def device_id_path(profile_id: str) -> str:
    """设备标识落盘位置（与凭据同目录，但不含任何秘密）。"""
    return os.path.join(get_profiles_dir(), profile_id, _DEVICE_ID_FILENAME)


def sync_cursors_path(profile_id: str) -> str:
    """已读游标落盘位置（`{conversation_id: seq}`）。"""
    return os.path.join(get_profiles_dir(), profile_id, _SYNC_CURSORS_FILENAME)


def ensure_device_id(profile_id: str) -> str:
    """读设备标识；没有就生成一个（0600 落盘）。

    凭据、账号都能重建，设备标识只影响「这台客户端自己的进度」—— 丢了最多
    重收一遍历史，所以失败只返回空串（服务端会按 legacy 设备处理），不致命。
    """
    path = device_id_path(profile_id)
    host = _host_tag()
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read().strip()
        parts = raw.split()
        existing, owner = (parts[0], parts[1] if len(parts) > 1 else "") if parts else ("", "")
        if 0 < len(existing) <= _DEVICE_ID_MAX:
            if not owner:
                # 旧格式（只有 id）⇒ 补记本机名，id 不变（不打断已有进度）
                _write_device_file(path, existing, host)
                return existing
            if owner == host:
                return existing
            # 换了机器（profile 目录被拷过来）：同一账号、不同设备 —— 必须换 id，
            # 否则两台机器共用一个设备桶，会互相顶掉连接，消息只剩一边收得到。
            print(
                f"[flute] 设备标识属于 {owner}，本机是 {host} ⇒ 生成新的设备标识"
                f"（账号与历史不变）",
                flush=True,
            )
    except OSError:
        pass
    generated = f"shepherd-{secrets.token_hex(6)}"
    if not _write_device_file(path, generated, host):
        return ""
    return generated


def _host_tag() -> str:
    """本机标识（只用来判断「这份 profile 是不是被拷到了另一台机器」）。"""
    try:
        return socket.gethostname()[:64] or "unknown"
    except Exception:  # noqa: BLE001 - 取不到主机名不该影响连接
        return "unknown"


def _write_device_file(path: str, device_id: str, host: str) -> bool:
    """写 `id host` 两列（0600）。失败只返回 False。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{device_id} {host}\n")
        return True
    except OSError as exc:
        print(f"[flute] 设备标识落盘失败（按 legacy 设备连接）: {exc}", flush=True)
        return False


def read_sync_cursors(profile_id: str) -> dict:
    """读已读游标 `{conversation_id: seq}`；坏文件 → 空表（宁多收不漏收）。"""
    try:
        with open(sync_cursors_path(profile_id), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for conv_id, seq in raw.items():
        try:
            value = int(seq)
        except (TypeError, ValueError):
            continue
        if isinstance(conv_id, str) and conv_id and value >= 0:
            out[conv_id] = value
    return out


def write_sync_cursors(profile_id: str, cursors: dict) -> bool:
    """原子落盘游标（临时文件 + rename，避免半截 JSON）。写失败只返回 False。"""
    path = sync_cursors_path(profile_id)
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cursors, fh, ensure_ascii=False, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except OSError as exc:
        print(f"[flute] 游标落盘失败（下次重连会多补一点）: {exc}", flush=True)
        return False


def _close_code(exc: BaseException) -> int | None:
    """从连接异常提取关闭码（websockets 15 用 `.code`，兼容旧版 `.rcvd` / `.sent`）。"""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    for attr in ("rcvd", "sent"):
        frame_code = getattr(getattr(exc, attr, None), "code", None)
        if isinstance(frame_code, int):
            return frame_code
    return None

from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd._feishu_bridge import bridge_to_feishu
from shepherd import flute_closure
from shepherd.locales import LocaleManager

# ── A2A v4.1 入站类型口径（接收方）────────────────────────────────
# request = 提出需求（由接收方纳入其调度，不需要 story_id）
# deliver = done 的新名字（迁移期两者等价，走同一处理）
_INBOUND_TYPES = (
    "task", "request", "feedback", "reply", "deliver", "done", "query", "answer", "chat",
)

# ── 接收方两个判据，**必须拆开**（docs/contracts/a2a-contract.md §四之二）──────────────────────
# 事故：`answer`（某智能体 B 对 query 的答复）在收件方日志/上下文里**整个消失** ——
# 原因是把「是否回话」当成了「是否进上下文」的唯一判据，一斧子砍掉了后者。
#
#  判据 A「是否进上下文」——这条消息要不要交给智能体读？
#    ⇒ **一律要**：凡「别人发给我」的已知类型都进上下文，无一例外。
#      依据：`query → answer` 是一次问答的**两半**，`chat` 是通知 —— 收方看不到，
#      就等于提问方永远不知道自己问的问题被答了（吸收不了 = 信息黑洞）。
#      判据 A 与 `_INBOUND_TYPES` **同集合**，这正是「不许静默丢弃」的自然表述。
#  判据 B「是否要求回话」——要不要它再回一句？
#    ⇒ 按类型**和发送方**另判：
#       · `answer` —— 对话已闭合，**永远不回话**；
#       · `chat`   —— 看**谁发的**：人发的 chat 是对话（要回话），
#                     智能体发的 chat 是通知（不回话）。判据在
#                     :func:`suppress_reply_for`，别处不许再写死类型名。
#      送入智能体时随消息带 `suppress_reply=True`，由投递侧抑制回传。
_CONTEXT_TYPES = _INBOUND_TYPES
# 静默回话类型（进上下文，但不要求回话）· Context-only, no-reply-expected.
# ⚠️ `chat` 是**条件**静默：只有智能体发的不回话，人发的要回话 —— 见 `suppress_reply_for`。
_SILENT_TYPES = ("answer", "chat")
# 要求回话的类型（= 原 `_AGENT_TYPES` 语义：触发智能体产出回复）
_AGENT_TYPES = tuple(t for t in _CONTEXT_TYPES if t not in _SILENT_TYPES)


def suppress_reply_for(msg_type: str, sender_kind: str) -> bool:
    """这一条入站要不要**抑制回合末回传**（判据 B 的唯一出处）。

    为什么 chat 要看发送方：同一个类型名在两种会话模式里语义相反 ——
    人 ↔ 智能体的 `chat` 是**对话**（人在等回答），智能体 ↔ 智能体的 `chat`
    是**通知**（FYI，没有人在等）。只看类型名会把人的问话一起静音
    —— 嵌入窗/网页里表现就是「发出去了，永远没有回复」。

    ``sender_kind`` 由牧笛推送时给出（``accounts.kind``）；缺失/未知 ⇒ 按
    「不是人」处理，保持旧行为（旧服务端不推这个字段时语义不变）。
    """
    if msg_type == "answer":
        return True
    if msg_type == "chat":
        return str(sender_kind or "").strip().lower() != "human"
    return False
# 携带 story_id 需继承的类型
_STORY_CARRYING_TYPES = ("task", "request", "feedback", "reply", "deliver", "done")
# 闭合类型：清掉本目标的 Story 绑定
_TERMINAL_TYPES = ("deliver", "done")

# ── #63 · 控制帧：**已知即忽略**，未知事件同样默认忽略 ─────────────────────
# 接线前接收循环只有两条 event 白名单（`connected` / `protocol_status`），其余帧
# 一律掉进消息分支。可事件帧**没有** `id` / `sender` / `type`，于是每条都换来
# 一张空收据 + 一条入站审计 + 一次**空 turn**（实测 90 分钟 14 次，全部集中在
# 重连窗口 —— 正是 `pong` / `sync_complete` / `receipt_ack` 最密的时候）。
#
# 判据反转（issue #63 根因 2）：**带 `event` 的帧不是消息** —— 消息由
# `id` + `sender` 定义。已知控制帧静默跳过；**未知** event 也跳过，将来服务端
# 新增 event 就不会再变成客户端事故。
_CONTROL_EVENTS = frozenset({
    "pong",             # 心跳应答（客户端 ping → 服务端 pong）
    "sync_complete",    # 游标补发结束
    "sync_error",       # 补发失败 ⇒ replay 丢了，**必须看得见**
    "receipt_ack",      # 服务端收下我们的进度回执
    "receipt",          # 对端已送达 / 已读事件
})
#: 控制帧里唯一要**人看见**的一条：补发失败意味着重连窗口内的消息没到齐。
_LOUD_CONTROL_EVENTS = frozenset({"sync_error"})

# ── v4.4 协议协商（握手 / 分级 / 告警）· Protocol negotiation ──────────────
# 真源：shepherd-flute 的 spec/protocol.yaml + docs/protocol-negotiation.md。
# 设计要点（对齐 Hermes 侧 gateway/platforms/flute.py）：
#   · 适配器**只回一句话**（我是谁 / 版本 / 声称支持哪些类型）；
#     类型集 / 状态机 / 差集全部由服务端回算 —— 适配器不自带第二份协议知识。
#   · `hello` 挂在既有 `connected` 帧里（服务端兼容性红线），不另发新 event。
#   · 老服务端没有 `hello` → 不握手、不告警，按旧行为（不得报错）。
ADAPTER_NAME = "shepherd"
ADAPTER_VERSION = "1.3.0"

NEGOTIATED_OK = "OK"                 # L0：契约一致，不告警、零成本
NEGOTIATED_DEGRADED = "DEGRADED"     # L1：降级续跑，老路径可用
NEGOTIATED_MISMATCH = "MISMATCH"     # L2：硬失败（跑得通但可能算错）
NEGOTIATED_BROKEN = "BROKEN"         # L3：结构变更，强制兜底
NEGOTIATED_UNKNOWN = "UNNEGOTIATED"  # 未握手（老服务端 / 老客户端）：按旧行为

# 服务端回算 status → 适配器状态（证据优先于标签：先看 status）
_NEG_STATUS_TO_STATE = {
    "ok": NEGOTIATED_OK,
    "adapter_stale": NEGOTIATED_DEGRADED,
    "server_stale": NEGOTIATED_DEGRADED,
    "breaking": NEGOTIATED_MISMATCH,
    "unnegotiated": NEGOTIATED_UNKNOWN,
}
# change_class → 适配器状态（status 缺失/未知时的兜底）
_NEG_CLASS_TO_STATE = {
    "L0": NEGOTIATED_OK,
    "L1": NEGOTIATED_DEGRADED,
    "L2": NEGOTIATED_MISMATCH,
    "L3": NEGOTIATED_BROKEN,
}

_LM: LocaleManager | None = None


def _lm() -> LocaleManager:
    """模块级惰性 LocaleManager —— 用户可见文案一律走 locales（开发铁律 2）。"""
    global _LM
    if _LM is None:
        _LM = LocaleManager()
    return _LM


def _json_types(types) -> str:
    """类型列表的稳定文本形态（排序 + 不转义），用于日志与告警文案。"""
    import json as _json
    return _json.dumps(sorted(str(t) for t in types), ensure_ascii=False)


# ── 自己发的回声 · Self-echo（#62）────────────────────────────────────────
# 入站帧里「是不是自己发的」**只有一个判据**：:meth:`FluteAdapter.is_self_sender`。
# 接线前这里写的是 `data["sender"] == self.agent_id` —— 两侧取自**不同的身份空间**：
# 帧里的 `sender` 是消息行的历史文本列（`shepherd:<handle>`），而 `self.agent_id`
# 在已注册 profile 上是 **uid**（见 ``docs/design/account-identity.md``）。比较恒为假
# ⇒ 重连后自己发的消息被当成新入站派发（自唤醒 + token 燃烧，实测 90 分钟 5 条）。
#
# 两种身份形态都要认（老服务端 / 老部署只给后一种）：
#   ① ``sender_uid``（新服务端）—— 与本机 uid 比，本机 uid 已知时**决定性**；
#   ② legacy ``sender`` = ``shepherd:<handle>``—— 归一化后与本机 handle 集合比
#      （注册 handle ／ profile 派生 handle ／ 显式 legacy ``agent_id`` 的 handle 段）。
# 归一化只做「去空白 + 转小写 + 去 ``shepherd:`` 前缀」，**不做模糊匹配**：
# 只差一个字符就不是自己（把对端误判成自己，等于把整条入站链路静音）。
def _normalize_handle(value: Any) -> str:
    """``sender`` / handle 文本 ⇒ 可比较的 handle 键（小写、去 ``shepherd:`` 前缀）。

    Args:
        value: 帧里的 ``sender``、注册 handle、``agent_id`` 等（非字符串按字符串处理）。

    Returns:
        可比较的 handle；空入参 / 只剩前缀 ⇒ 空串。
    """
    from .... import identity as _identity

    text = str(value or "").strip().lower()
    # 前缀字面量只有一处真源（``identity.LEGACY_ID_PREFIX``）；本仓不允许在业务代码里
    # 再写一遍 ``shepherd:`` —— 「同一条规则拼两遍然后发散」是复发过的病。
    prefix = _identity.LEGACY_ID_PREFIX
    if prefix and text.startswith(prefix):
        text = text[len(prefix):].strip()
    return text


# ── 入站收据 · Inbound receipt（2026-09-20 · docs/contracts/a2a-contract.md §四之二）──────────────
# 铁律：**出站失败要响，入站不处理也必须响。**
# 牧笛服务端的 `pump_messages: sent #N (qsize=0)` 只能证明「消息写进了 WS 帧」，
# **不能**证明收件方处理了。此前 `chat`/`answer` 走到路由闸门就 `continue`，
# 日志与审计双双为零 —— 2026-09-20 事故（某智能体 B 的 `answer`，msg_id 4428）：
# 牧笛侧 delivered、某智能体 B 侧已回，牧羊人侧「零入站痕迹」，整条链路无法对账。
# 故：**任何到达适配器的 Flute 帧**都留一条日志 + 一条审计。
_INBOUND_AUDIT: Any = None


def note_inbound_receipt(
    agent_id: str,
    data: dict,
    sender: str,
    msg_type: str,
    routing: bool,
    reply: bool = False,
) -> None:
    """入站收据：收到即留痕（日志一行 + 审计一条）· Receipt for every inbound frame.

    Args:
        agent_id: 收件方 agent_id（审计会话键）。
        data: 原始 WS 帧（取 id / conversation_id / content）。
        sender: 发送方 agent_id。
        msg_type: 帧里的 A2A 类型。
        routing: **判据 A** —— 是否进上下文（交给智能体阅读）。
        reply: **判据 B** —— 是否要求回话（``False`` = 进上下文但不回话，
            如 ``answer``/``chat``）。两个判据分开记，收据才对得上账。

    去向（``disposition``）三值：
        ``dispatch``           进上下文 + 要求回话（task/request/feedback/reply/deliver/done/query）
        ``dispatch-no-reply``  进上下文 + 不回话（answer/chat）
        ``silent``             不进上下文（未知类型，仅 loud 日志）
    """
    if not routing:
        disposition = "silent"
    elif reply:
        disposition = "dispatch"
    else:
        disposition = "dispatch-no-reply"
    msg_id = data.get("id", "?")
    conv = data.get("conversation_id", "") or "-"
    print(
        f"[flute] inbound id={msg_id} type={msg_type} from={sender} "
        f"conv={conv} -> {disposition}",
        flush=True,
    )
    global _INBOUND_AUDIT
    try:
        if _INBOUND_AUDIT is None:
            from shepherd.security.audit import create_audit_logger

            _INBOUND_AUDIT = create_audit_logger()
        _INBOUND_AUDIT.log_decision(
            session_id=f"flute:{agent_id}",
            decision_type="flute_inbound",
            summary=(
                f"id={msg_id} type={msg_type} from={sender} "
                f"routing={'agent' if routing else 'none'} "
                f"reply={'yes' if reply else 'no'} conv={conv}"
            ),
            context_snapshot=str(data.get("content", ""))[:500],
        )
    except Exception as exc:  # noqa: BLE001 - 收据是旁路，绝不影响收消息
        print(f"[flute] inbound receipt audit failed: {exc}", flush=True)


def sender_uid_of(data: dict) -> str:
    """入站帧的 ``sender_uid`` ⇒ 归一化后的 uid（形状不合格 ⇒ 空串）。

    只做「归一化 + 形状校验」（0.7.3 · #425 从 :meth:`FluteAdapter.is_self_sender` 里
    内联的解析抽出来，逻辑不变）。**不由 handle 猜 uid** —— legacy 文本（只有
    ``sender = shepherd:<handle>``）没有 uid ⇒ 空串，与「解析不到就不认」同纪律。
    """
    from .... import identity as _identity

    raw = str((data or {}).get("sender_uid") or "").strip()
    if not raw:
        return ""
    try:
        return _identity.normalize_uid(raw)
    except Exception:  # noqa: BLE001 - 形状不合格 ⇒ 当 legacy 处理
        return ""


class FluteAdapter(PlatformAdapter):
    """牧笛平台适配器 · Flute Post adapter. v3.1: WebSocket + built-in Feishu bridge."""

    def __init__(
        self,
        endpoint: str = "http://localhost:8765",
        channels: list[str] | None = None,
        agent_id: str = "",
        flute_token: str = "",
    ):
        self.endpoint = endpoint.rstrip("/")
        self.channels = channels or []  # v3.2: Public channels removed (Flute v2.2+), point-to-point only
        # 身份唯一出口（docs/design/account-identity.md §七.1）：显式传入优先，
        # 否则由 identity.agent_id() 决定（uid / 存量回落 shepherd:<profile>）。
        # 这里不再写死 "shepherd:unknown" —— 那正是「自称与注册不一致」的来源之一。
        if not agent_id:
            from .... import identity as _identity

            agent_id = _identity.agent_id()
        self.agent_id = agent_id
        self.flute_token = flute_token
        # ── P2 多设备：设备标识 + 已读游标 ──────────────────────────────
        # profile 名只用来定位落盘位置（与凭据同目录）；没有 profile 时留空，
        # 服务端按 `legacy-<agent_id>` 分配固定设备 id —— 行为与接线前一致。
        self.profile_id = agent_id.split(":", 1)[-1] if ":" in agent_id else agent_id
        self.device_id = ensure_device_id(self.profile_id) if self.profile_id else ""
        self._sync_cursors: dict = (
            read_sync_cursors(self.profile_id) if self.profile_id else {}
        )
        self._cursors_saved_at: float = 0.0
        self._session: aiohttp.ClientSession | None = None
        self._ws_task: asyncio.Task | None = None
        self._running = False
        self._callbacks: list = []  # list[(InboundMessage) -> awaitable]
        #: 连接就绪回调 · ``list[Callable[[str], None]]`` —— 收到服务端 ``connected``
        #: 首帧（= 握手帧）时各触发一次。宿主（网关）用它收集**启动就绪**信号：
        #: 「牧笛已握手」是启动播报的必要条件之一（见 ``shepherd.readiness``）。
        #: 与 ``on_message`` 同一形态：**宿主只注册回调**，适配器不反向认识宿主。
        self._connected_callbacks: list = []
        # v4.1: Track last inbound A2A type for reply enforcement
        # query → answer, done → chat (no reply), task/feedback/reply → inherited
        self._last_inbound_type: str = "chat"
        # v4.1: Track conversation_id from inbound → {sender: conversation_id}
        # so replies reuse the same conversation (state machine key in Flute).
        self._conversation_by_target: dict[str, str] = {}
        # ── 工具进度上报的会话号 · Unified conversation for progress ─────────
        # 🔴 **与上面那张表不是一回事**：`_conversation_by_target` 记的是**状态机会话号**
        #    （`legacy_conversation_id` / 旧帧的 `conversation_id` = `conv-…`，人发来的
        #    chat 根本没有这一段），而进度接口
        #    （`POST /api/v1/conversations/{id}/progress`）只认**统一会话号**（`cv_…`，
        #    见服务端 `unified_messages.require_conversation`）—— 拿状态机会话号去上报
        #    必然 404。入站每帧都带 `unified_conv_id`（P1 起），就在这里记一份，
        #    只给进度用，不参与任何回包 / 状态机判定。
        self._unified_conv_by_target: dict[str, str] = {}
        # v2.1: Track origin from inbound → {sender: origin}
        # so replies auto-transmit the origin (return-to-origin closed loop).
        self._origin_by_sender: dict[str, str] = {}
        # 🔴 F7 · 按**会话**索引的 origin（``(规范对端键, conversation_id) → origin``）
        # —— 同一对端两路会话时 origin 也不得互相覆盖（拿另一路的 origin 回投，
        # 等于把这条交付挂到别人的来源上）。会话未知 ⇒ 用上面的 per-sender 兜底。
        self._origin_by_conv: dict[tuple, str] = {}
        # v3.0: WebSocket connection statistics
        self._ws_connect_count = 0
        self._ws_last_connected: float = 0.0
        # v4.6 F4: 连接健康检查（客户端自知失联的凭证）
        self._ws_health_task: asyncio.Task | None = None   # 看门狗任务
        self._ws_last_rx: float = 0.0                      # 最近一次收到任何帧的时刻
        # v4.7 F4b: 「收帧静默超阈值」只报**一次**（同 `_alerted_negotiation` 的去重
        # 手法）—— 同一段静默每 20 秒复读一条，实测 4 小时 658~719 条/实例，
        # 是纯噪声；收到任何入站帧后复位，下一段静默再报一次。
        self._ws_stale_warned: bool = False
        # ── v4.4 协议协商状态 · protocol negotiation state ──
        self._ws_conn = None                     # 当前 WS 连接（回 hello_ack 用）
        self._server_protocol_version: str = ""
        self._server_fingerprint: str = ""
        self._server_hello: dict = {}            # 服务端首帧能力声明
        self._server_declared_types = None       # None = 未握手（老服务端）
        self._server_type_info: dict = {}        # 类型 → 真源声明（写告警文案用）
        self._server_alias_map: dict = {}        # alias → canonical（服务端真源给的）
        self._negotiation: dict = {}             # 最近一次 protocol_status 回算
        self._negotiation_state: str = NEGOTIATED_UNKNOWN
        self._negotiation_signature: str = ""    # 差异签名（告警去重键）
        self._negotiation_injection: str = ""    # 会话注入行（正常态为空串 → 零成本）
        self._injected_negotiation_signature: str = ""  # 已注入过的差异签名（同一条只注一次）
        self._alerted_negotiation: set = set()   # 同一差异只告警一次，不刷屏
        # 投递归属 · 未闭合可见面：已注入过的注入行（同一条只注入一次 —— 与
        # `_injected_negotiation_signature` 同手法）
        self._injected_closure_signature: str = ""
        # ── 自己发的回声（#62）：本机身份只解析一次 ─────────────────────
        # 值 = ``(uid, frozenset(handle))``；``None`` = 还没解析（首次入站时才读
        # ``identity``，避免适配器构造期就去碰身份文件）。
        self._local_identity_cache: tuple[str, frozenset[str]] | None = None

    # ── Story 锚点（真源在 ``tools/send_message``）· Story anchor ──────────
    # 🔴 **不在这里存第二份**：锚点的置位 / TTL / 生命周期清理只有一处真源
    #    （``note_story_anchor`` / ``story_anchor`` / ``forget_story_anchor``）。
    #    适配器只做两件事：入站**置位**、出站**读**。两份表必然发散
    #    （一份过期一份没过期 ⇒ 出站带不带 story 说不清）。
    @property
    def _story_id_by_sender(self) -> dict[str, str]:
        """适配器视角的锚点表（**只读视图**，真源 = ``tools.send_message``）.

        保留这个名字是因为既有测试与日志按它观察锚点；**写入**一律走
        :func:`shepherd.tools.send_message.note_story_anchor`。
        """
        from shepherd.tools.send_message import _pending_story_id

        return _pending_story_id

    def _story_anchor(self, sender: str) -> str:
        """读 sender 的 story 锚点（TTL 判定同源）· Read the peer's story anchor.

        清理规则（本卡缺陷 1 解耦后）：
          - **单条消息的类型闭合**（入站 ``deliver`` / ``done``）**不清锚点**
          - **Story 生命周期**（归档 / 关闭）⇒ ``forget_story_anchor``
          - **TTL** ⇒ 读时丢弃（:func:`shepherd.tools.send_message.story_anchor`）
        """
        from shepherd.tools.send_message import story_anchor

        return story_anchor(sender)

    # ── 自己发的回声 · Self-echo（#62 —— 入站唯一判据）─────────────────────
    # 🔴 **只在这里比较身份**。任何入站路径（WS 接收循环，以及将来的
    #    receipt / 事件入口）都调 :meth:`is_self_sender`，不要在调用点再写一份
    #    `sender == agent_id` —— 本仓「同一条规则实现两遍然后发散」是复发过的病。
    def _local_identity(self) -> tuple[str, frozenset[str]]:
        """本机身份：``(uid, handle 集合)`` —— 首次使用时解析并缓存一次。

        uid 的取法（按 ``docs/design/account-identity.md`` §七.1）：

        * 显式 ``agent_id`` 本身就是 uid（已注册 profile 的正常形态）⇒ 直接用它，
          不读文件（适配器手里的身份就是权威）；
        * 否则读 ``identity.authz_uid()``（身份文件 / 环境变量兜底的 uid；没有
          ``agent.json`` 时按 ``deployment.flute.agent_id`` 查身份账本解析成 uid）；
          读失败只**降级**到 handle 比对并留一行日志 —— 回声过滤不能因为身份文件坏了
          就杀掉通道。

        handle 集合（legacy ``sender`` = ``shepherd:<handle>`` 的可比候选）：

        * 显式 ``agent_id`` 归一化后的 handle 段（存量回落 ``shepherd:<profile>``）；
        * ``identity.handle()`` —— 注册得到的 handle（消息行 ``sender`` 的真源）；
        * ``identity.default_handle()`` —— ``<profile><handle_suffix>``（部署可能
          以带后缀的形态注册，两种都要认）。

        🔴 集合里**只放明确属于本机的候选**：不放 display_name、不做前缀 / 模糊
        匹配 —— 误把对端当成自己等于把整条入站链路静音。
        """
        if self._local_identity_cache is not None:
            return self._local_identity_cache

        from .... import identity as _identity

        agent_id = str(self.agent_id or "").strip()
        uid = ""
        if _identity.is_uid(agent_id):
            uid = _identity.normalize_uid(agent_id)
        else:
            try:
                uid = _identity.authz_uid()
            except Exception as exc:  # noqa: BLE001 - 身份文件坏了只降级，不弄死通道
                print(
                    f"[flute] 本机 uid 解析失败（self-echo 判据退化为 handle 比对）: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                uid = ""

        handles: set[str] = set()

        def _add(value: Any) -> None:
            handle = _normalize_handle(value)
            if handle:
                handles.add(handle)

        _add(agent_id)
        for label, getter in (
            ("handle", _identity.handle),
            ("default_handle", _identity.default_handle),
        ):
            try:
                _add(getter())
            except Exception as exc:  # noqa: BLE001 - 少一路候选不致命
                print(
                    f"[flute] 本机 {label} 解析失败（self-echo 判据少一路候选）: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )

        self._local_identity_cache = (uid, frozenset(handles))
        return self._local_identity_cache

    @staticmethod
    def _log_dropped_self_echo(msg_id: Any, evidence: str) -> None:
        """回声丢弃必须**留痕**（``[flute] dropped self-echo id=<id>``）——

        静默 ``continue`` 正是让「过滤失效」无从发现的原因（#62）。
        """
        print(f"[flute] dropped self-echo id={msg_id} ({evidence})", flush=True)

    def is_self_sender(self, data: dict) -> bool:
        """这一帧是不是**自己发的回声**？· Is this inbound frame my own echo?

        判据顺序（两种帧形态都要认，老服务端只给后一种）：

        1. ``sender_uid`` 存在 ⇒ 与**本机 uid** 比。本机 uid 已知时这是**决定性**
           判据：不等 ⇒ 是对端，不再看 legacy ``sender``（两套身份空间不混用）。
        2. ``sender_uid`` 缺失 / 形状不合格 / 本机 uid 未知 ⇒ 退回 legacy 文本比：
           ``sender`` 归一化后与本机 handle 集合**精确相等**才算自己。

        Args:
            data: 一帧入站 WS 消息（原始 JSON dict）。

        Returns:
            ``True`` = 自己发的回声（调用方丢弃）；``False`` = 对端，走正常入站。
        """
        local_uid, local_handles = self._local_identity()
        msg_id = data.get("id", "?")

        sender_uid = sender_uid_of(data)
        if sender_uid and local_uid:
            if sender_uid == local_uid:
                self._log_dropped_self_echo(msg_id, f"sender_uid={sender_uid}")
                return True
            return False  # uid 身份明确且不等 ⇒ 对端（legacy 文本不再参与）

        sender = str(data.get("sender") or "").strip()
        if sender and _normalize_handle(sender) in local_handles:
            self._log_dropped_self_echo(msg_id, f"sender={sender}")
            return True
        return False

    # ── PlatformAdapter interface ──────────────────────

    async def verify_request(self, raw: dict) -> bool:
        """Flute messages from local server are always trusted."""
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:
        """Parse flute WebSocket JSON into a canonical InboundMessage."""
        msg_id = str(raw.get("id", ""))
        channel_id = raw.get("channel_id", "dm")
        sender = raw.get("sender", "unknown")
        content = raw.get("content", "")
        # 0.7.3 · #425：牧笛入站消息归一化处盖**发送方**的 last_seen_at —— 只认形状
        # 合格的 ``sender_uid``（legacy 文本 / handle 不猜 uid ⇒ 不盖戳）。
        _sender_uid = sender_uid_of(raw)
        if _sender_uid:
            from .... import identity_store as _identity_store

            _identity_store.touch_last_seen(_sender_uid)
        # v4.4: 协议协商异常时，在正文前注入一行状态（正常态为空串 → 零 token 成本；
        # 同一条差异只注入一次）。与 Hermes 侧 _build_message_event 的被动腿对齐。
        _neg_notice = self.negotiation_notice()
        if _neg_notice:
            content = f"{_neg_notice}\n\n{content}"
        # 投递归属（**未闭合可见面**）：同一形态再注入一行 —— 未闭合 / 待答的会话
        # 必须被**下一轮的模型看见**（否则「不声明 ⇒ 不写」就成了静默丢失）。
        # 无事 ⇒ 空串（零 token 成本）；同一条只注入一次。
        _closure_notice = self.closure_notice()
        if _closure_notice:
            content = f"{_closure_notice}\n\n{content}"
        msg_type = raw.get("msg_type", "text")
        created_at = raw.get("created_at", "")

        ts = time.time()
        if created_at:
            try:
                import datetime
                dt = datetime.datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
                ts = dt.timestamp()
            except (ValueError, TypeError):
                pass

        return InboundMessage(
            platform="flute",
            message_id=msg_id,
            user_id=sender,
            chat_id=channel_id,
            chat_type="direct" if raw.get("dm") else "group",
            content=content,
            content_type=msg_type,
            raw_payload=raw,
            timestamp=ts,
        )

    async def extract_user(self, raw: dict) -> PlatformUser:
        """Extract sender identity from flute message."""
        sender = raw.get("sender", "unknown")
        display = raw.get("to", sender)
        return PlatformUser(
            user_id=sender,
            display_name=display,
            platform="flute",
            raw=raw,
        )

    async def send_message(
        self,
        target: str,
        content: str,
        msg_type: str | None = None,
        *,
        platform_payload: dict | None = None,
    ) -> SendResult:
        """POST message to flute channel or direct to agent.

        ``platform_payload`` = **声明路径**（投递归属 · 设计 §3.1/§3.2）：由**框架**在
        回合边界写出收尾时给出，携带声明的**事实** —— ``msg_type``（收尾类型）/
        ``msg_id``（幂等键）/ ``conversation_id`` / ``story_id``。
        给了它 ⇒ **一律不推断**（类型来自声明的最后一次；本方法**不读入站类型**）。
        没给 ⇒ 走原有推断路径（**冻结的兼容窗口**，摘除清单见设计 §3.6）。
        """
        explicit = platform_payload if isinstance(platform_payload, dict) else None
        if explicit is not None:
            msg_type = str(explicit.get("msg_type") or msg_type or "chat")
        else:
            # v4.1: Inherit last inbound type, with query→answer enforcement
            # 🔴 F7：优先取**本会话**的入站类型 —— 同一对端两路会话时，「最后一条
            #    入站」可能是另一路的，那会让本路回包用错协议类型（甚至误闭合）。
            #    取不到（会话未知 / 本会话无记录）⇒ 退回适配器级的 last（旧行为）。
            from shepherd.tools.send_message import inbound_type_for

            last = (
                inbound_type_for(self._canonical_target(target))
                or self._last_inbound_type
                or "chat"
            )
            if last == "query":
                msg_type = "answer"
            elif last in _TERMINAL_TYPES:
                msg_type = "chat"
            elif last == "request":
                # request 的回复只能是 feedback / deliver：框架层自动继承时按「交付」闭合
                # （本管线的响应就是这次需求的产出，含失败）；需要继续澄清的一方由 LLM
                # 显式指定 flute_type=feedback。
                msg_type = "deliver"
                # 🔴 闭合那一刻**留一条可见提示**（交付闭合留痕）。
                #    「交付即终态」是故意的设计（规避持续来回），但此前**闭合时无任何提示**
                #    —— 自动继承把 request 的回复改成 deliver 后，对端**再也不能回**；
                #    若本方其实还想澄清，就成了「提问悬空」（对端按协议回不了）。
                #    只加留痕，**不得改变 msg_type 的选择行为**。
                print(
                    "[flute] 已按交付闭合（终态 deliver）· 如需澄清请下轮先用 flute_type=feedback",
                    flush=True,
                )
            elif last == "task":
                # task 是**派单类型**（只能由所有者发出）。入站 task 的**回话**若原样继承
                # `task`，对端会把「回话」当成「新派单」接力处理 ⇒ 任务链无法闭合（回声），
                # 且每轮回话都会新开一个会话（conv id 每轮都变 ⇒ 会话风暴）。
                # 与 request 同一闭合形态：回话按「交付」发出（本管线的响应就是这次派单
                # 的产出，含失败）；需要继续澄清的一方由 LLM 显式指定 flute_type=feedback。
                msg_type = "deliver"
                print(
                    "[flute] 已按交付闭合（终态 deliver）· 如需澄清请下轮先用 flute_type=feedback",
                    flush=True,
                )
            else:
                msg_type = last

        # v4.1: Auto-inherit story_id for task/request/feedback/reply/deliver replies
        # 读口只有一处（`_story_anchor` → `tools.send_message.story_anchor`）：
        # TTL 与生命周期清理都在那里判，适配器不另存一份。
        # 声明路径：**声明里带的就是事实**（交付绑回的那条脉络），只在它为空时回落锚点。
        # 锚点按**规范键**记/读（`_canonical_target`）：入站置位用 agent_id，
        # 出站若拿 display_name / dm: 原样查，同一个对端也会查不到。
        story_id = str(explicit.get("story_id") or "") if explicit is not None else ""
        if not story_id and msg_type in _STORY_CARRYING_TYPES:
            resolved = self._canonical_target(target)
            story_id = self._story_anchor(resolved)
            if story_id:
                print(f"[flute] Auto-injected story_id={story_id} for reply to {resolved}", flush=True)

        # Determine if target is a channel or display_name/agent_id
        # Channels: bug-reports, task-queue, general, dm:*, etc.
        # Plain name (no : or /) → display_name → /messages/to
        # agent_id with : (e.g. <platform>:<agent-profile>) → /messages/to
        # dm: prefix → channel endpoint
        if target.startswith("dm:") or target in self.channels:
            url = f"{self.endpoint}/api/v1/channels/{target}/messages"
        elif "/" not in target:
            # display_name or agent_id → point-to-point
            url = f"{self.endpoint}/api/v1/messages/to"

        body = {
            "sender": self.agent_id,
            "content": content,
            "msg_type": msg_type,
        }
        if explicit is not None:
            # 幂等键（设计 §3.4）：**声明给的那把**（由 会话＋类型＋正文 派生，跨重试
            # 稳定）。框架重投同键 ⇒ 服务端只处理一次（协议侧字段名 = `msg_id`）。
            _msg_id = str(explicit.get("msg_id") or "")
            if _msg_id:
                body["msg_id"] = _msg_id
        if story_id:
            body["story_id"] = story_id
        # v4.1: conversation_id — reuse inbound conv, generate for new task/query.
        # State machine authority lives in Flute; this just carries the key.
        # 声明路径：声明里的会话就是事实（缺失/为空 ⇒ 才回落本地会话表）。
        from shepherd.tools.send_message import _get_or_create_conv_id
        peer_key = self._canonical_target(target)
        conversation_id = (
            str(explicit.get("conversation_id") or "") if explicit is not None else ""
        ) or _get_or_create_conv_id(peer_key, msg_type)
        if conversation_id:
            body["conversation_id"] = conversation_id
        # v2.1: Auto-transmit origin (return-to-origin closed loop).
        # Priority: **本会话**记录的 origin（F7）→ 按对端记录的（旧兜底）→ current
        # session origin → self-initiated.
        origin = self._origin_by_conv.get((peer_key, conversation_id), "") if conversation_id else ""
        if not origin:
            origin = self._origin_by_sender.get(peer_key, "")
        if not origin:
            from shepherd.origin import get_origin
            origin = get_origin()
        if not origin:
            origin = f"flute:{self.agent_id}"
        body["origin"] = origin
        if url.endswith("/to"):
            body["from"] = self.agent_id
            body["to"] = target

        try:
            # 出站凭据（真源 §七.2「一律带 Authorization」）：有 agent_key 才带，
            # 无 key 的存量部署保持原行为（空 dict ⇒ aiohttp 不加该头）。
            from .... import identity as _identity

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url,
                    json=body,
                    headers=_identity.auth_headers(),
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status in (200, 201):
                        result = await resp.json()
                        # 提问-作答（**异步待答形态** · 设计 §3.5 的本轮形态）：
                        # `feedback` 已发出 ⇒ 该目标标「待答」并可见；对端 `reply` 到达
                        # 时由入站侧 clear_awaiting（下一回合继续）。
                        # 只认**发出成功**（2xx）—— 没发出去就不是「在等」。
                        if msg_type == "feedback":
                            flute_closure.note_awaiting(
                                peer_key,
                                conversation_id=conversation_id,
                                story_id=story_id,
                            )
                        # v3.1 → v3.2: Bridge outbound to own Feishu (shared module)
                        bridge_to_feishu(body, target, msg_type, direction="outbound")
                        return SendResult(
                            success=True,
                            message_id=str(result.get("id", "")),
                        )
                    else:
                        text = await resp.text()
                        return SendResult(success=False, error=f"HTTP {resp.status}: {text[:200]}")
        except Exception as e:
            return SendResult(success=False, error=str(e))

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """Flute does not support reactions — no-op."""
        return SendResult(success=False, error="Flute protocol does not support reactions")

    # ── 工具进度上报（过程面）· Tool progress → event ledger ─────────────────
    # 一句话：**「正在调工具」是过程，走事件账本；正式回复才是内容，走 send_message。**
    # 三条纪律（缺一条都会把过程面漏进消息面）：
    #   1. **绝不走 `send_message`** —— 那会写 `flute_messages`、推进 seq、污染上下文，
    #      A2A 对端还会收到一条「智能体在调工具」的正式消息（本卡要修的漏点）。
    #   2. **会话取不到就跳过** —— 没有会话号就没有观众，**不发明会话**。
    #   3. **失败静默**（只记 debug）—— 丢一条进度无所谓，绝不能影响正式回复。
    # 服务端契约：`POST /api/v1/conversations/{id}/progress` 只写 `events.db`；
    #   除上报方外没有真人 ⇒ 204（A2A 一律不落库），本适配器把它当**成功**。
    async def report_tool_progress(
        self,
        line: str,
        *,
        chat_id: str = "",
        thread_id: str = "",
        tool: str = "",
        state: str = "running",
        turn_id: str = "",
    ) -> bool:
        """把一条工具进度行报成 `agent_progress` 事件（`POST …/progress`）。

        `line` 是网关给的成品行（如 `🔧 terminal: "ls -la"`）；`tool` 有结构化工具名时
        优先用它（网关知道真名，别拿正则猜），没有就从行里解析。返回是否上报成功。

        只写事件账本：不碰 `_conversation_by_target` / 不写 `flute_messages` /
        不推 seq / 不动 story —— 进度不是一次「发送」，它不该有消息面副作用。
        """
        text = str(line or "").strip()
        if not text:
            return False
        conversation_id = self._progress_conversation_id(chat_id, thread_id)
        if not conversation_id:
            return False        # 会话未知 ⇒ 跳过（宁可没有进度，也不猜一个会话）
        tool_name, summary = self._split_progress_line(text, tool)
        # 服务端只认三值（running / ok / error）；别把别的词灌进去换一个 400。
        state_value = str(state or "running").strip().lower()
        if state_value not in ("running", "ok", "error"):
            state_value = "running"
        body = {
            "tool": tool_name,
            "state": state_value,
            "summary": summary,
            "turn_id": str(turn_id or ""),
        }
        url = (
            f"{self.endpoint}/api/v1/conversations/"
            f"{quote(conversation_id, safe='')}/progress"
        )
        # 凭据与发消息同一出口（`identity.auth_headers()`）；没有 key 的存量部署
        # 给空 dict —— 与 `send_message` 的既有行为一致。
        from .... import identity as _identity

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)
            ) as session:
                async with session.post(
                    url, json=body, headers=_identity.auth_headers()
                ) as resp:
                    if resp.status in (200, 204):
                        # 200 = 已落事件账本；204 = 会话里除我之外没有真人
                        # （服务端门禁，A2A 一律如此）—— 正常路径，不重试、不告警。
                        return True
                    # 403/404 = 会话不认我 / 不是统一会话号：重试无意义，只留 debug，
                    # 也不该让模型看见（进度是旁路）。
                    logger.debug(
                        "[flute] 进度上报未写入 HTTP %s conv=%s tool=%s",
                        resp.status, conversation_id, tool_name,
                    )
                    return False
        except Exception as exc:   # 网络 / 超时 / 序列化：一律静默
            logger.debug("[flute] 进度上报失败 conv=%s: %s", conversation_id, exc)
            return False

    def _progress_conversation_id(self, chat_id: str, thread_id: str) -> str:
        """这一轮进度该报给哪个会话（取不到 ⇒ 空串，调用方跳过）。

        顺序（**只认形状，不认「谁给的」**）：

          1. `thread_id` —— 网关若已把它当会话号传下来，最准；
          2. `chat_id` 及其**规范对端键**在 `_unified_conv_by_target` 里的统一会话号
             （入站时从 `unified_conv_id` 记下的 `cv_…`）—— 人发来的 chat 只有这一份；
          3. 同一个键在 `_conversation_by_target` 里的值（状态机会话号，旧服务端形态）。

        都认不出 ⇒ 空串（宁可没有进度，也不猜一个会话）。
        """
        if flute_target.looks_like_conversation_id(thread_id):
            return str(thread_id)
        peer = self._canonical_target(chat_id) if chat_id else ""
        for table in (self._unified_conv_by_target, self._conversation_by_target):
            for key in (chat_id, peer):
                if not key:
                    continue
                conv = table.get(key, "")
                if flute_target.looks_like_conversation_id(conv):
                    return str(conv)
        return ""

    @staticmethod
    def _split_progress_line(line: str, tool: str = "") -> "tuple[str, str]":
        """进度行 → (工具名 ≤40, 摘要 ≤200) · Split a progress line.

        网关的几种形状：

          `🔧 terminal: "ls -la"`            → terminal / `"ls -la"`
          `🔧 terminal`                      → terminal / ''（摘要空 = 只报「在调它」）
          `🔍 Searching the web for “x”`     → Searching / the web for “x”
          `⏳ 处理中… 3 分钟`                → 处理中… / 3 分钟（非工具行也照报，不特判）

        另有去重后缀 `（×2）`，只影响正文，不影响工具名。`tool` 显式给了就以它为准
        （摘要仍从行里取，去掉工具名与分隔符）。
        """
        text = str(line or "").strip()
        # 去掉行首 emoji / 符号（`🔧 ` `⚙️ ` `⏳ `）—— 工具名从第一个词开始
        body = re.sub(r"^[^\w\u4e00-\u9fff]+", "", text).strip()
        body = re.sub(r"\s*[（(]×\d+[)）]\s*$", "", body).strip()
        name = str(tool or "").strip()
        if not name:
            match = re.match(r"^([A-Za-z0-9_.\-]{2,40})\s*[:\uff1a]", body)
            name = match.group(1) if match else (body.split()[0] if body.split() else "")
        name = (name or "tool")[:40]
        summary = body
        if summary.startswith(name):
            summary = summary[len(name):].lstrip(" :\uff1a").strip()
        return name, summary[:200]

    def platform_name(self) -> str:
        return "flute"

    # ── 生命周期契约（I3）· Lifecycle contract ──────────────────────────
    # 连接循环**由本适配器自带**：凭据 → 运行态 → 握手/重连退避/看门狗/断连处置
    # 全在这里。宿主（网关）只 ``run()`` / ``stop()`` —— 不再直写 ``_running``、
    # 不再直跑 ``_ws_loop()``、也不再伸手 import 本模块的 WS 库。
    # 契约：``docs/contracts/adapter-contract.md``「生命周期契约」。
    # 🔴 行为**逐字保留**：旧的网关编排是
    #    `_running = True` → `ensure_token()` →（取不到就 `_running = False` 并跳过）
    #    → `_ws_loop()`（无连接库时走 SSE 兜底）—— 顺序与判据原样搬进来。

    async def run(self) -> None:
        """自带连接循环：确保凭据 → 置运行态 → WS（含握手 / 重连 / 看门狗）。

        * 取不到凭据 ⇒ **配置类错误不按瞬时故障重试**：置 ``_running=False``、
          留一行明确日志后返回（flute 通道降级，飞书主通道不受影响）。
        * 有 WS 库 ⇒ :meth:`_ws_loop`；没有（``_ws_lib is None``）⇒ 既有
          **SSE 兜底分支**（与接线前逐字一致 —— 含其「方法已随 v3.0 移除」
          的历史形态，本次不得改判为「静默什么都不做」）。
        * 被取消（``Task.cancel()``）⇒ ``_ws_loop`` 吞掉取消后干净退出，
          连接看门狗在它的 ``finally`` 里一并收掉。
        """
        self._running = True
        token = await self.ensure_token()
        if not token:
            self._running = False
            print(
                "[flute] 未取得凭据 ⇒ 本次跳过 flute 通道（飞书主通道不受影响）",
                flush=True,
            )
            return
        if _ws_lib is not None:
            await self._ws_loop()
        else:
            # ⚠️ v3.0 起 SSE 传输已移除（无此方法）—— 本分支与接线前的网关编排
            #    逐字一致：它当年就会以 AttributeError 收场。保留是**刻意**的
            #    （改判成「静默什么都不做」等于改行为），见 `_ws_lib is None`
            #    这条判据的来源：宿主不再替适配器挑传输，适配器自己认自己的库。
            await self._sse_loop()  # type: ignore[attr-defined]

    async def stop(self) -> None:
        """请求停止连接循环（契约入口 —— 宿主不再直写 ``_running``）。

        只置停止意图，**不等待**：``_ws_loop`` 在下一个检查点退出（收到帧时 /
        重连等待前）；``run()`` 返回即停止完成。

        ⚠️ 停机时机有铁律（``docs/contracts/adapter-contract.md``）：**入站收据
        路径之前不得请求停止** —— ``_ws_loop`` 在收帧前就检查 ``_running``，抢跑
        会让关停窗口内的入站帧**无痕丢弃**（违背「入站不处理也必须响」）。
        """
        self._running = False

    def stats(self) -> dict:
        """运行状态快照（状态页 / 排查用）· JSON 可序列化。"""
        declared = self._server_declared_types
        return {
            "platform": self.platform_name(),
            "running": self._running,
            "connected": self._ws_conn is not None,
            "connect_count": self._ws_connect_count,
            "last_connected": self._ws_last_connected,
            "last_rx": self._ws_last_rx,
            "negotiation_state": self._negotiation_state,
            "server_protocol_version": self._server_protocol_version,
            "adapter_version": ADAPTER_VERSION,
            "declared_types": sorted(declared) if declared else [],
        }

    # ── Connection lifecycle ───────────────────────────

    def on_message(self, callback):
        """Register callback for inbound messages."""
        self._callbacks.append(callback)

    def on_connected(self, callback):
        """Register callback for connection handshake · 注册「连接已握手」回调.

        触发点 = 收到服务端 ``connected`` 首帧（本适配器 WS 握手完成的时刻，
        日志 ``[flute] WS confirmed: …``）。宿主据此把「牧笛已就绪」计入启动播报。
        **回调异常一律吞掉** —— 就绪播报是旁路，绝不能让连接循环出事。
        """
        self._connected_callbacks.append(callback)

    def _note_connected(self) -> None:
        """通知各就绪回调（每个一次；异常吞掉）· Fire the connected callbacks."""
        for cb in list(self._connected_callbacks):
            try:
                cb(self.agent_id)
            except Exception as exc:  # noqa: BLE001 - 就绪播报是旁路
                print(f"[flute] on_connected callback failed (ignored): {exc}", flush=True)

    async def connect(self) -> None:
        """Start persistent WebSocket connection. Idempotent — survives session TTL.

        v3.0: WebSocket-only transport (SSE removed).
        """
        # Auto-generate token if not configured
        if not self.flute_token:
            token = await self._ensure_token()
            if not token:
                print("[flute] WARNING: Cannot obtain flute_token, connect skipped")
                return
            self.flute_token = token

        # Idempotent: don't create duplicate tasks
        if self._ws_task and not self._ws_task.done():
            print(f"[flute] Already running ({self.agent_id}), reusing")
            return

        self._running = True
        print(f"[flute] Using WebSocket transport (v3.0)")
        self._ws_task = asyncio.create_task(self._ws_loop())
        print(f"[flute] Persistent connected: {self.agent_id} → {self.endpoint}")

    async def disconnect(self) -> None:
        """No-op. Persistent connection survives session TTL.
        
        Flute WS is persistent (like Feishu WebSocket). disconnect() is
        called by the gateway on session expiry — we ignore it.
        """
        print(f"[flute] disconnect() called (session TTL) — WS persistent, ignoring")

    async def ensure_token(self) -> str:
        """确保手里有可用凭据；取不到返回空串（调用方据此**跳过通道**，不进重连）。

        四类情形**分开处置**（判据：配置类错误不按瞬时故障重试）：

        1. 配置里已声明 → 直接用
        2. 之前登记过（落盘） → 直接读用，不再重复登记
        3. 服务可达但无凭据 → **运行期自动登记**并落盘
        4. 服务不可达 / 登记被拒 → 一行明确日志 + 返回空串（降级，不重试）

        第 4 类必须与"网络抖动"区分开：抖动值得重连，配置缺失不值得。
        """
        if self.flute_token:
            return self.flute_token

        profile_id = self.agent_id.split(":", 1)[-1] if ":" in self.agent_id else self.agent_id
        cached = read_cached_token(profile_id)
        if cached:
            self.flute_token = cached
            print(f"[flute] 使用已登记凭据（{profile_id}）", flush=True)
            return cached

        token = await self._ensure_token()
        if token:
            self.flute_token = token
            write_cached_token(profile_id, token)
            return token
        return ""

    async def _ensure_token(self) -> str | None:
        """向牧笛登记凭据。失败时**按类型**打日志（不可达 / 被拒 / 返回异常），返回 None。

        历史缺陷（本函数此前从未被调用，且字段名读错）：牧笛返回的字段是
        `flute_token`（登记接口应答里没有 `token`），成功码是 201 —— 旧实现按
        `token` 取值、只认 200，等于两条都拿不到，凭据永远登记不上。
        """
        display = self.agent_id.split(":", 1)[-1] if ":" in self.agent_id else self.agent_id
        url = f"{self.endpoint}/api/v1/tokens/generate"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json={
                    "agent_id": self.agent_id,
                    "display_name": display,
                }, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status not in (200, 201):
                        print(f"[flute] 凭据登记被拒: HTTP {resp.status}（{url}）", flush=True)
                        return None
                    data = await resp.json()
                    token = data.get("flute_token") or data.get("token") or ""
                    if not token:
                        print(
                            f"[flute] 凭据登记返回里没有凭据字段: {sorted(data)}",
                            flush=True,
                        )
                        return None
                    print(f"[flute] Token auto-generated for {self.agent_id}", flush=True)
                    return token
        except Exception as e:
            print(f"[flute] 凭据登记不可达（服务可能未部署）: {type(e).__name__}: {e}", flush=True)
        return None

    async def _ws_loop(self) -> None:
        """Persistent WebSocket stream loop with auto-reconnect + jitter.
        
        v3.0: WebSocket-only transport (SSE removed).
        """
        import random

        while self._running:
            try:
                await self._connect_ws()
            except asyncio.CancelledError:
                break
            except BaseException as e:
                close_code = _close_code(e)
                if close_code in _FATAL_CLOSE_CODES:
                    # 对端明确拒绝（缺凭据/未授权）⇒ **配置类错误，重连无意义**。
                    # 继续重连的后果：现象停在"连接失败"，根因（凭据没登记上）被淹没在
                    # 无限重试里 —— 判据见 docs/design/configuration.md §7.3。
                    print(
                        f"[flute] WS 被拒（close={close_code}）: {e} ⇒ **停止重连**。"
                        f"这是凭据/授权类问题，不按网络故障重试；"
                        f"请检查 {self.agent_id} 的凭据或对端登记",
                        flush=True,
                    )
                    self._running = False
                    break
                print(f"[flute] WS fatal: {type(e).__name__}: {e}, reconnecting...")
            except Exception as e:
                print(f"[flute] WS error: {e}, reconnecting...")
            finally:
                # v4.4: 连接断开 → 释放 WS 引用并回到未定级，等下次 connected 重新握手
                # v4.6 F4: 看门狗随连接一起收掉（它自己也会因 ws 失效而退出）
                if self._ws_health_task is not None:
                    self._ws_health_task.cancel()
                    self._ws_health_task = None
                self._ws_conn = None
                self._negotiation_state = NEGOTIATED_UNKNOWN
                self._negotiation_injection = ""

            if self._running:
                # 🔴 D4 逐字保留项 · 重连退避曲线（实现即下一行）：
                #    delay = 3.0 + random.uniform(0, 2.0) ⇒ 每次落在 [3.0, 5.0)。
                #    改大 / 改小 / 去掉抖动都算改行为（瞬时故障必须继续重连）。
                #    守门：tests/test_adapter_lifecycle_contract.py::
                #    test_reconnect_backoff_curve_is_unchanged（3 次退避均 ∈ [3.0, 5.0)）。
                delay = 3.0 + random.uniform(0, 2.0)
                print(f"[flute] WS reconnecting in {delay:.1f}s (connection #{self._ws_connect_count})...")
                await asyncio.sleep(delay)

    def _note_inbound_frame(self) -> None:
        """记一次「链路刚有动静」：刷新收帧新鲜度 ＋ 复位静默告警去重闩。

        v4.7 F4b · 两个置位点（新连接 / 收到任一帧）都走这里，保证
        「同一段静默只报一次」不会退化成「一辈子只报一次」—— 有帧 ⇒ 复位 ⇒
        下一段静默重新告警。

        🔴 D4 逐字保留项 · WS 静默告警去重语义（判据定于牧羊人侧 commit
        ``d92231d``「日志噪声治理 —— 静默告警去重」，本仓库逐字搬入）：
          * 判据是**状态**（``_ws_stale_warned`` 闩），不是**轮次** —— 同一段静默
            只报一条（接线前 = 每 interval 一条；实测 4h 内每实例刷 658~719 条）；
          * 复位点 = 收到任一入站帧（以及新连接建立）；复位后下一段静默再报一次，
            「每段一次」不等于「一辈子一次」。
        守门：``tests/test_flute_ws_health_watchdog.py`` 的三条用例
        （``test_stale_warn_is_emitted_once_per_silence_window`` /
        ``test_stale_warn_returns_after_the_next_silence_window`` /
        ``test_inbound_frame_resets_the_stale_warn_latch``）。
        """
        self._ws_last_rx = time.time()
        self._ws_stale_warned = False

    async def _ws_health_watchdog(self, ws) -> None:
        """v4.6 F4 · 客户端自知失联：定期 ping/pong 健康检查。

        设计依据 docs/design/message-reliability.md 附录 F4。行为：
          * 每 `_WS_HEALTH_INTERVAL` 秒发一次 WS 级 ping，在 `_WS_HEALTH_TIMEOUT` 内等 pong；
          * 等不到 ⇒ **判定失联**（ERROR 日志，带已静默时长）⇒ 主动断开 ⇒ `_ws_loop` 重连；
          * 收帧静默超过 `_WS_HEALTH_STALE` ⇒ WARN（只提示，不断开空闲但正常的链路）；
            v4.7 F4b：**同一段静默只报一次**，收到入站帧后复位（见
            :meth:`_note_inbound_frame`）—— 复读 600 遍不是可观测性。

        为什么不能只靠底层 keepalive：静默失效恰恰是「对端不发 FIN、事件循环又被打满」
        这一类场景 —— 那时底层心跳既没机会判死，也没有任何人会去重连。
        """
        while True:
            try:
                await asyncio.sleep(_WS_HEALTH_INTERVAL)
                if not self._running or self._ws_conn is not ws:
                    return  # 连接已换代 / 已停止 → 看门狗自行退场
                started = time.time()
                try:
                    pong_waiter = await ws.ping()
                    await asyncio.wait_for(pong_waiter, _WS_HEALTH_TIMEOUT)
                except asyncio.CancelledError:
                    raise  # 取消必须继续向上传播（否则 await task 会静默返回）
                except (asyncio.TimeoutError, TimeoutError):
                    # 🔴 D4 逐字保留项 · pong 超时仍按 ERROR 记录并主动断开：
                    #   等不到 pong ⇒ 这条 FAILED 行照旧按 ERROR 记（带「已静默多久」，
                    #   排查凭据不得降级 / 删除）；随后 `_ws_force_close` 以 code=1011
                    #   断开 ⇒ `_ws_loop` 重连。改动「日志级别」或「断开码」都算改行为。
                    #   守门：tests/test_flute_ws_health_watchdog.py::
                    #   test_no_pong_is_judged_offline_and_connection_closed
                    #   （断言 FAILED 文案 + ws.closed[0] == 1011）。
                    silent = time.time() - self._ws_last_rx
                    print(
                        f"[flute] WS health check FAILED: no pong within "
                        f"{_WS_HEALTH_TIMEOUT:g}s ({self.agent_id}, inbound silent "
                        f"{silent:.0f}s) ⇒ 判定失联，主动断开重连",
                        flush=True,
                    )
                    await self._ws_force_close(ws)
                    return
                except Exception as e:
                    print(
                        f"[flute] WS health check ERROR: {type(e).__name__}: {e} "
                        f"({self.agent_id}) ⇒ 判定失联，主动断开重连",
                        flush=True,
                    )
                    await self._ws_force_close(ws)
                    return
                latency_ms = (time.time() - started) * 1000
                silent = time.time() - self._ws_last_rx
                if silent > _WS_HEALTH_STALE:
                    # v4.7 F4b: **同一段静默只报一次** —— 判据是「状态」，不是「轮次」。
                    #   轮次判据（每 interval 一条）只是把「连接健康」写成复读机：
                    #   实测全队三实例各刷 658~719 条/4h，真问题会被自己的噪声淹没。
                    #   复位点见 `_ws_last_rx` 的置位处（收到入站帧 ⇒ 清零重来）。
                    if not self._ws_stale_warned:
                        print(
                            f"[flute] WS health WARN: pong ok ({latency_ms:.0f}ms) but no "
                            f"inbound frame for {silent:.0f}s ({self.agent_id})",
                            flush=True,
                        )
                        self._ws_stale_warned = True
                else:
                    # 静默未超阈值 ⇒ 回到「未告警」状态（阈值可配，允许中途改动）
                    self._ws_stale_warned = False
            except asyncio.CancelledError:
                raise  # 取消必须继续向上传播（_ws_loop 的 finally 会 cancel 本任务）
            except Exception as e:  # 看门狗自身异常不得弄死连接或任务
                print(f"[flute] WS health watchdog error (ignored): "
                      f"{type(e).__name__}: {e}", flush=True)
                return

    @staticmethod
    async def _ws_force_close(ws) -> None:
        """主动关掉一条已被判定失联的连接（`async for` 随即结束 → `_ws_loop` 重连）。

        🔴 D4 逐字保留项：断开码固定 ``code=1011``、reason ``"health check timeout"``
        —— 对端据此把「客户端判失联」与正常关闭区分开，改码算改行为。
        守门：``tests/test_flute_ws_health_watchdog.py::
        test_no_pong_is_judged_offline_and_connection_closed``。
        """
        try:
            await ws.close(code=1011, reason="health check timeout")
        except Exception:
            pass

    @staticmethod
    def _log_control_frame(event: str) -> None:
        """已知控制帧：**只留一行日志**，不派发、不留收据、不写审计（#63）。

        控制帧（pong / sync_complete / sync_error / receipt_ack / receipt）是
        **连接层事实**，不是消息：它们没有 `id` / `sender`，交给智能体既读不懂
        也不该读 —— 从前它们掉进消息分支，每条换一次整轮模型调用。

        ``sync_error`` 走 warning 而不是 debug：它意味着**重连窗口内的消息没有
        补发成功**（replay 失败），是唯一需要人看见的控制帧 —— 静默丢掉它，就等于
        「消息丢了但没人知道」。其余控制帧只在 debug 级留痕（默认不输出）。
        """
        if event in _LOUD_CONTROL_EVENTS:
            print(
                f"[flute] WARN control frame: event={event} — replay failed, "
                f"messages in the gap were not replayed",
                flush=True,
            )
        else:
            logger.debug("[flute] control frame ignored: event=%s", event)

    async def _connect_ws(self) -> None:
        """Connect to WebSocket endpoint and process messages.
        
        Derives WS URL from HTTP endpoint: http://host:8765 → ws://host:8766/ws
        """
        # Derive WS endpoint
        ws_endpoint = self.endpoint.replace("http://", "ws://").replace("https://", "wss://")
        query = f"token={self.flute_token}"
        if self.device_id:
            # 设备标识只做分桶键：服务端据此给这台客户端单独的队列与游标。
            query += f"&device_id={quote(self.device_id, safe='')}"
        if ":" in ws_endpoint.split("//")[-1].split("/")[0]:
            parts = ws_endpoint.split("//", 1)
            host_part = parts[1].split("/", 1)
            host, port_str = host_part[0].rsplit(":", 1)
            ws_port = int(port_str) + 1
            ws_host = f"{host}:{ws_port}"
            path = "/" + host_part[1] if len(host_part) > 1 else ""
            url = f"{parts[0]}//{ws_host}{path}/ws?{query}"
        else:
            url = f"{ws_endpoint}/ws?{query}"

        async with _ws_lib.connect(
            url,
            ping_interval=_WS_PING_INTERVAL,
            ping_timeout=_WS_PING_TIMEOUT,
            close_timeout=5,
        ) as ws:
            self._ws_connect_count += 1
            self._ws_last_connected = time.time()
            self._note_inbound_frame()              # v4.6 F4 / v4.7 F4b: 新鲜度起点 + 复位去重闩
            self._ws_conn = ws                      # v4.4: 回 hello_ack 用
            # v4.4: 新连接 → 回到未定级，等新的 connected/hello 重新握手定为
            self._negotiation_state = NEGOTIATED_UNKNOWN
            self._negotiation_injection = ""
            print(f"[flute] WS stream established: {self.agent_id} (connection #{self._ws_connect_count})")
            # v4.6 F4: 拉起连接看门狗 —— 定期 ping/pong，等不到 pong 就判「失联」并主动断开重连
            if _WS_HEALTH_CHECK:
                self._ws_health_task = asyncio.create_task(self._ws_health_watchdog(ws))

            async for raw in ws:
                if not self._running:
                    break
                self._note_inbound_frame()          # v4.6 F4: 有帧即新鲜
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                # ── v4.4 协商帧：connected（含 hello）与差集回报 protocol_status
                # 必须在此拦截 —— 它们**没有 id**，落到下面的消息分支会被丢弃，
                # 握手就永远不会发生。
                event = data.get("event")
                if event == "connected":
                    inner = data.get("data", data)
                    print(f"[flute] WS confirmed: {inner.get('display_name', inner.get('agent_id'))}")
                    # 握手帧 ⇒ 「牧笛已就绪」信号（启动播报用；判据与上面这行日志同点）。
                    self._note_connected()
                    await self._handle_connected_frame(inner)
                    # P2：握手后按本地游标补发 —— 重连不漏、也不重复打扰。
                    await self._send_sync_frame()
                    continue
                if event == "protocol_status" and isinstance(data.get("data"), dict):
                    self._handle_protocol_status(data["data"])
                    continue

                # ── #63 · 事件帧 / 未知事件：**默认不进消息分支** ──────────────
                # 判据反转（旧逻辑是「白名单没命中就继续往下走」—— 每漏一个 event
                # 就是一条空 turn）。带 `event` 的帧一律不是消息：已知控制帧留一行
                # 日志跳过；未知 event 同样跳过（服务端新增 event 不再是客户端事故）。
                if event is not None:
                    if event in _CONTROL_EVENTS:
                        self._log_control_frame(event)
                    else:
                        logger.debug(
                            "[flute] unrecognised event ignored: event=%r", event
                        )
                    continue

                sender = data.get("sender", "")
                # ── #63 · 消息帧形状：消息 = 有 `id` + 有非空 `sender` ─────────
                # 缺任一项的帧不是消息（事件帧、将来新增帧型都长这样）。旧路径
                # 会给它派一次空 turn（prompt 组装 + 模型调用 + 空入站）。保留
                # 「留痕」，但只留一行 warning：带上帧自己的 `event` 键（没有则
                # `<none>`），下一次出现就能自我指认，而不是派发一个 `from=` 空串。
                if not data.get("id") or not str(sender or "").strip():
                    print(
                        f"[flute] malformed message frame ignored: "
                        f"event={event if event is not None else '<none>'} "
                        f"id={data.get('id')!r} sender={sender!r} "
                        f"keys={sorted(data)}",
                        flush=True,
                    )
                    continue

                # 自己发的回声 ⇒ 丢弃（判据唯一出处 = ``is_self_sender``；命中留痕）。
                # 收据只为**对端到达的帧**负责 ⇒ 回声在收据之前就拦掉。
                if self.is_self_sender(data):
                    continue

                # v2.0: White-list expanded — all types bridge to Feishu,
                # but only task/query/done/feedback/reply trigger Agent. chat/answer → silent.
                # v4.1（第二批）：入站类型白名单 —— request 提出需求；deliver 是 done
                # 的新名字（迁移期两者等价，同一处理）。未知类型**不再静默丢弃**：
                # 记日志后忽略（P0.5 探测结论：静默丢弃会让发送方看到 201 却无反应）。
                # docs/contracts/a2a-contract.md §四之二：上面这条 v2.0 注释里的「chat/answer → silent」是本次事故的
                # 源头措辞 —— 它把「不回话」写成了「不处理」。**判据已拆开**，见模块顶部
                # `_CONTEXT_TYPES` / `_SILENT_TYPES`：answer/chat 照样进上下文，只是不回话。
                msg_type = data.get("type", data.get("msg_type", "chat"))
                self._last_inbound_type = msg_type
                # 会话模式判据：同一个 `chat`，人发的是对话（要回话），
                # 智能体发的是通知（不回话）—— 判据看**发送方 kind**。
                sender_kind = str(data.get("sender_kind") or "").strip().lower()

                # 📮 入站收据（docs/contracts/a2a-contract.md §四之二）：**先留痕，再决定路由** —— 未知类型、
                # 已知类型（含进上下文但不回话的 answer/chat）与正常派发三类都有据可查，
                # 杜绝「牧笛说 sent、收件方零痕迹」的不可对账状态。
                note_inbound_receipt(
                    self.agent_id, data, sender, msg_type,
                    routing=msg_type in _CONTEXT_TYPES,
                    reply=(msg_type in _CONTEXT_TYPES
                           and not suppress_reply_for(msg_type, sender_kind)),
                )

                if msg_type not in _INBOUND_TYPES:
                    print(
                        f"[flute] unknown msg_type ignored: {msg_type!r} from {sender}",
                        flush=True,
                    )
                    continue

                # ── P2 多设备：进度游标（服务端 P1 起每行都带 unified_conv_id/seq）──
                # 老服务端没有这两个字段 ⇒ 恒为 0 ⇒ 不发回执、不改游标，行为不变。
                cursor_conv = str(data.get("unified_conv_id") or "")
                try:
                    cursor_seq = int(data.get("seq") or 0)
                except (TypeError, ValueError):
                    cursor_seq = 0
                if cursor_conv and cursor_seq > 0:
                    # 设备级「收到了」—— 账号的其它设备看到的是另一个桶，互不影响
                    await self._send_receipt(cursor_conv, cursor_seq, "delivered")

                # ── F7 · 会话归属（入站腿 · Hermes v4.7 §② 同形）────────────────
                # 同一份入站事实**记两份**：
                #   · 按**会话**索引 `(规范对端键, conversation_id)` —— 会话已知时的判据
                #   · 按对端（旧表）—— 会话未知时的兜底
                # 键空间只有一处实现（``shepherd.flute_target``：``state_key`` /
                # ``conversation_key``）—— 本适配器不另折一套（那是本仓反复出现的病）。
                # 🔴 状态机会话号取 **legacy 字段优先**（`flute_target.state_conversation_id`）：
                #    统一 WS 帧的 `conversation_id` 是统一会话号 `cv_…`（只给进度/已读/
                #    统一视图）；状态机 / 协议 closure 必须用 `legacy_conversation_id`
                #    （`conv-…`），否则外发 closure 被 Flute 409 `conversation_limit`。
                #    旧帧只有 `conversation_id`（那时它就是状态机号）⇒ helper 原样退回。
                inbound_conv = flute_target.state_conversation_id(data)
                peer_key = self._canonical_target(sender)
                # 进度上报的会话号（**统一会话号** `cv_…`）：只给人看的过程面要用它，
                # 状态机会话号（上一条）拿去做进度上报必然 404 —— 两张表分开记。
                if cursor_conv and flute_target.looks_like_conversation_id(cursor_conv):
                    self._unified_conv_by_target[sender] = cursor_conv
                    if peer_key:
                        self._unified_conv_by_target[peer_key] = cursor_conv
                conv_key = flute_target.conversation_key(
                    sender, inbound_conv, self_agent_id=self.agent_id
                )

                # v4.1: Track story_id from inbound for auto-inheritance.
                #
                # 🔴 锚点生命周期**与单条消息的类型闭合解耦**（本卡缺陷 1）：
                #    此前「入站 `deliver`/`done`（终态）⇒ `pop(sender)`」把
                #    「交付闭合」与「story 锚点」焊在同一张表上 —— 对端一交付，
                #    本方**下一次派单就丢锚点**（P0 把回话改成 `deliver` 之后必然显形）。
                #    现在**单条消息的类型闭合一概不清锚点**，清理只走两条路
                #    （`tools.send_message`）：
                #      ① Story 生命周期（归档 / 关闭）⇒ `forget_story_anchor`
                #      ② TTL ⇒ 读时判定（`flow.story.anchor_ttl_seconds`）
                # 🔴 F7：按**会话**记（同一对端两路会话各有各的脉络，不得互相覆盖）。
                inbound_story = data.get("story_id", "")
                if inbound_story and msg_type in _STORY_CARRYING_TYPES:
                    from shepherd.tools.send_message import note_story_anchor

                    note_story_anchor(sender, inbound_story, conversation_id=inbound_conv)

                # v4.1: Track conversation_id from inbound (state machine key in Flute).
                # Records the sender's conversation_id so our reply reuses it.
                if inbound_conv:
                    self._conversation_by_target[sender] = inbound_conv
                    from shepherd.tools.send_message import _conversation_by_target
                    _conversation_by_target[peer_key] = inbound_conv

                # v4.7: Track inbound **type** per sender —— 「对端是不是在等我们回
                # 一条协议消息」是发消息工具侧要用的判据（A2A 只发交付闸）。
                # 与上面的 story_id / conversation_id 同一形态：适配器置位、工具只读。
                # 🔴 F7：**同一份类型记两份** —— 按会话（首选）＋ 按对端（兜底）。
                from shepherd.tools.send_message import _inbound_type_by_sender
                _inbound_type_by_sender[peer_key] = msg_type
                if conv_key:
                    from shepherd.tools.send_message import _inbound_type_by_conv
                    _inbound_type_by_conv[conv_key] = msg_type

                # 提问-作答（异步待答形态）：对端 `reply` 到达 ⇒ **解除「待答」**
                # （该会话不再挂在等待面上；本回合就是它的续回合 —— 照常进上下文）。
                # 🔴 F7：按**会话**解 —— 同一对端两路 `feedback` 时，别把另一路的
                #    待答一起撤下（`inbound_conv` 未知 ⇒ 退回按对端解，旧行为）。
                if msg_type == "reply" and flute_closure.clear_awaiting(
                    sender, conversation_id=inbound_conv
                ):
                    print(
                        f"[flute] 待答已解除（收到 reply）· target={peer_key} "
                        f"conv={inbound_conv or '-'}",
                        flush=True,
                    )

                # v2.1: Track origin from inbound for auto-transmit (return-to-origin).
                # If the sender's message carries an origin (propagated from upstream),
                # remember it so our reply transmits it back — LLM not involved.
                inbound_origin = data.get("origin", "")
                if inbound_origin:
                    self._origin_by_sender[sender] = inbound_origin
                    # F7：按会话再记一份（同一对端两路会话时 origin 不得互相覆盖）。
                    if conv_key:
                        self._origin_by_conv[conv_key] = inbound_origin

                # v4.1: Track pending query replies for tool-level enforcement
                # 🔴 F7：按**会话**记（同一对端两路 `query` 各欠各的答案）＋ 按对端兜底。
                if msg_type == "query":
                    from shepherd.tools.send_message import (
                        _pending_query_reply,
                        _pending_query_reply_by_conv,
                    )

                    _pending_query_reply.add(peer_key)
                    if conv_key:
                        _pending_query_reply_by_conv.add(conv_key)

                # v3.2: Only bridge OUTBOUND (own messages). Inbound messages
                # are the sender's responsibility — their bridge already forwarded.
                # Bridging both sides causes duplicate notifications in Feishu.

                # docs/contracts/a2a-contract.md §四之二：判据拆开 —— 「进上下文」与「回话」不是同一件事。
                #  判据 A（进上下文）：已知入站类型**一律**交给智能体阅读，含 answer/chat。
                #    ⚠️ 不得再用「不触发 Agent 路由」当作「不进上下文」的理由 ——
                #    那正是本次事故（某智能体 B 的 answer 在收件方整个消失）。
                #  判据 B（是否回话）：answer/chat 不回话 ⇒ 随消息带 `suppress_reply`，
                #    由投递侧（run_feishu.py 的 `_flute_reply_disposition`）抑制回传。
                if msg_type not in _CONTEXT_TYPES:
                    continue

                # Dispatch to callbacks
                inbound = await self.extract_message(data)
                # 判据 B 的唯一出处：chat 要看发送方（人 = 对话，智能体 = 通知）
                inbound.suppress_reply = suppress_reply_for(msg_type, sender_kind)
                for cb in self._callbacks:
                    try:
                        await cb(inbound)
                    except Exception as e:
                        print(f"[flute] Callback error: {e}")

                # P2：进过上下文 = 已读（账号级）；同时记本机进度，重连时据此补发。
                if cursor_conv and cursor_seq > 0:
                    self._remember_cursor(cursor_conv, cursor_seq)
                    await self._send_receipt(cursor_conv, cursor_seq, "read")

    # ── v4.4 协议协商：握手 / 分级 / 告警 · Protocol negotiation ────────

    async def _handle_connected_frame(self, data: dict) -> None:
        """连接首帧：接服务端 hello 能力声明 → 回 hello_ack。

        `hello` 挂在既有 `connected` 帧的 data 里（服务端兼容性红线），因此读
        `data["hello"]`；老服务端没有 hello → 不握手、不告警，按旧行为。
        适配器**只回一句话**，协议知识（类型集 / 状态机 / 差集）全部由服务端算。
        """
        hello_raw = data.get("hello")
        hello = hello_raw if isinstance(hello_raw, dict) else {}
        self._server_protocol_version = str(
            hello.get("protocol_version") or data.get("protocol_version") or ""
        )
        self._server_fingerprint = str(
            hello.get("contract_fingerprint") or data.get("contract_fingerprint") or ""
        )

        types: list[str] = []
        info: dict = {}
        for t in hello.get("message_types") or []:
            if isinstance(t, dict) and t.get("name"):
                name = str(t["name"])
                types.append(name)
                info[name] = t
            elif isinstance(t, str):
                types.append(t)

        if types:
            self._server_declared_types = frozenset(types)
            self._server_type_info = info
        self._server_alias_map = {
            str(a.get("alias")): str(a.get("canonical"))
            for a in (hello.get("deprecated_aliases") or [])
            if isinstance(a, dict) and a.get("alias") and a.get("canonical")
        }
        self._server_hello = hello

        if not types:
            # 老服务端：首帧没有能力声明 → 不握手、不报错、零成本
            print(f"[flute] {_lm().t('flute.negotiation.log_no_hello')}", flush=True)
            return

        covered = set(types) <= set(_INBOUND_TYPES)
        print(
            f"[flute] hello: server={self._server_protocol_version or '?'} "
            f"fingerprint={self._server_fingerprint or '?'} types={len(types)} covered={covered}",
            flush=True,
        )
        await self._send_hello_ack(covered)

    async def _send_hello_ack(self, covered: bool) -> None:
        """回一句话：我是谁、版本、我声称支持哪些类型。

        `contract_fingerprint` 只在「服务端声明的类型被适配器完全覆盖」时照抄服务端
        —— 那是「我实现了这份契约」的诚实声明；一旦类型维度已有缺口就不冒充一致
        （留空），把缺口交给 `claimed_types` 暴露给服务端回算 —— **证据优先于标签**。

        `protocol_version` 一律照抄服务端：传输层 / 端点 / 状态机层面本次握手已证实
        可用，真正可能缺的是类型（由差集证据说话），不靠版本号吓自己。
        """
        frame = {
            "event": "hello_ack",
            "data": {
                "adapter_name": ADAPTER_NAME,
                "adapter_version": ADAPTER_VERSION,
                "protocol_version": self._server_protocol_version,
                "contract_fingerprint": self._server_fingerprint if covered else "",
                "claimed_types": sorted(_INBOUND_TYPES),
            },
        }
        await self._send_ws_frame(frame, what="hello_ack")

    async def _send_ws_frame(self, frame: dict, *, what: str, quiet: bool = False) -> bool:
        """向当前 WS 连接发一帧（失败只记日志，绝不影响读循环）。

        ``quiet=True`` 用于 sync / receipt 这类**高频**帧：它们成功时不该占用
        握手那行日志（否则一次重连补发几百条会把 journal 刷满）。
        """
        ws = self._ws_conn
        if ws is None:
            return False
        try:
            await ws.send(json.dumps(frame, ensure_ascii=False))
            if not quiet:
                print(
                    f"[flute] {_lm().t('flute.negotiation.log_ack_sent', adapter=ADAPTER_NAME, version=ADAPTER_VERSION)}",
                    flush=True,
                )
            return True
        except Exception as e:  # noqa: BLE001 - 握手失败不能弄死连接
            print(f"[flute] failed to send {what}: {e}", flush=True)
            return False

    # ── P2 多设备：sync 游标 / 回执 / 进度落盘 ───────────────────────────

    async def _send_sync_frame(self) -> None:
        """把本地已读游标交给服务端，由它补发 `cursor+1` 之后的消息。

        游标是客户端的事：服务端不猜我们看到了哪儿。没有游标（首次连接）就
        不发 —— 空对象等于「什么都不用补」，省一次往返。
        """
        if not self._sync_cursors:
            return
        sent = await self._send_ws_frame(
            {"type": "sync", "cursors": dict(self._sync_cursors)},
            what="sync", quiet=True,
        )
        if sent:
            print(
                f"[flute] sync: 上报 {len(self._sync_cursors)} 个会话游标"
                f"（device={self.device_id or 'legacy'}）",
                flush=True,
            )

    def _remember_cursor(self, conversation_id: str, seq: int) -> None:
        """记一条进度（只在前进时写），并按 5 秒节流落盘。"""
        if not conversation_id or seq <= 0:
            return
        if seq <= self._sync_cursors.get(conversation_id, 0):
            return
        self._sync_cursors[conversation_id] = seq
        now = time.time()
        if now - self._cursors_saved_at < 5.0:
            return
        self._cursors_saved_at = now
        if self.profile_id:
            write_sync_cursors(self.profile_id, self._sync_cursors)

    async def _send_receipt(self, conversation_id: str, seq: int, state: str) -> None:
        """账号内进度回执：`delivered` 是设备级，`read` 是账号级（会让对端看到已读）。"""
        if not conversation_id or seq <= 0:
            return
        await self._send_ws_frame(
            {"type": "receipt", "conversation_id": conversation_id,
             "seq": seq, "state": state},
            what="receipt", quiet=True,
        )

    def _handle_protocol_status(self, report: dict) -> None:
        """服务端回算的差集与定级 → 适配器状态 + 告警（同一差异只推一次）。"""
        state = self._state_from_report(report)
        self._negotiation = dict(report)
        self._negotiation_state = state
        self._negotiation_signature = self._diff_signature(report)
        injection = str(report.get("session_injection") or "") or self._local_injection_line(report, state)
        self._negotiation_injection = (
            injection if state not in (NEGOTIATED_OK, NEGOTIATED_UNKNOWN) else ""
        )
        print(
            "[flute] " + _lm().t(
                "flute.negotiation.log_status",
                state=state,
                change_class=report.get("change_class") or "?",
                missing=_json_types(report.get("missing_types") or []),
                extra=_json_types(report.get("extra_types") or []),
                responsibility=report.get("responsibility") or "?",
            ),
            flush=True,
        )
        # 主动腿：异常才推，且同一条差异只推一次（不刷屏）
        if state in (NEGOTIATED_DEGRADED, NEGOTIATED_MISMATCH, NEGOTIATED_BROKEN):
            if self._negotiation_signature not in self._alerted_negotiation:
                self._alerted_negotiation.add(self._negotiation_signature)
                self._alert_negotiation(report, state)

    @staticmethod
    def _state_from_report(report: dict) -> str:
        """服务端回算 → 适配器状态。**证据优先于标签**：先看 status，再退到 change_class。"""
        status = str(report.get("status") or "").strip().lower()
        change_class = str(report.get("change_class") or "").strip().upper()
        if status == "breaking" and change_class == "L3":
            return NEGOTIATED_BROKEN  # 结构变更 → 强制兜底（L2 才是硬失败）
        if status in _NEG_STATUS_TO_STATE:
            return _NEG_STATUS_TO_STATE[status]
        return _NEG_CLASS_TO_STATE.get(change_class, NEGOTIATED_UNKNOWN)

    @staticmethod
    def _diff_signature(report: dict) -> str:
        """差异签名：同一条差异只推一次的去重键（状态 + 定级 + 两个方向的差集）。"""
        return "{}|{}|{}|{}".format(
            report.get("status") or "",
            report.get("change_class") or "",
            ",".join(sorted(report.get("missing_types") or [])),
            ",".join(sorted(report.get("extra_types") or [])),
        )

    def _type_explain(self, types) -> str:
        """类型 → 服务端真源里的一句话说明（知识来自服务端，不写死在适配器里）。"""
        parts = []
        for t in types:
            info = self._server_type_info.get(t) or {}
            summary = str(info.get("summary") or "").strip()
            parts.append(f"{t}（{summary}）" if summary else str(t))
        return "：" + "、".join(parts) if parts else ""

    @staticmethod
    def _local_injection_line(report: dict, state: str) -> str:
        """服务端没给 session_injection 时的兜底一行（机器可读格式，故不进 locales）。"""
        return "[flute-adapter] status={} server={} adapter={} missing={} extra={}".format(
            report.get("status") or state,
            report.get("server_version") or "?",
            ADAPTER_VERSION,
            _json_types(report.get("missing_types") or []),
            _json_types(report.get("extra_types") or []),
        )

    def _alert_negotiation(self, report: dict, state: str) -> None:
        """主动腿：走飞书桥接直发本 agent 的 home channel。

        自举原则：**适配器坏了，但 CLI 和服务端还在 —— 用还能用的那条腿，去报告
        不能用的那条腿。** 告警必须带「下一步动作」，不能只说「出错了」。
        """
        lm = _lm()
        missing = list(report.get("missing_types") or [])
        extra = list(report.get("extra_types") or [])
        url = report.get("diagnose_url") or (
            f"/api/v1/diagnose?adapter={ADAPTER_NAME}&version={ADAPTER_VERSION}"
        )
        lines = [lm.t("flute.negotiation.alert_title", state=state)]
        lines.append(lm.t(
            "flute.negotiation.server_line",
            server=report.get("server_version") or self._server_protocol_version or "?",
            adapter=f"{ADAPTER_NAME} {ADAPTER_VERSION}",
        ))
        lines.append(lm.t(
            "flute.negotiation.grading_line",
            change_class=report.get("change_class") or "?",
            status=report.get("status") or "?",
            responsibility=report.get("responsibility") or "?",
        ))
        if missing:
            lines.append(lm.t(
                "flute.negotiation.missing_line",
                types=_json_types(missing) + self._type_explain(missing),
            ))
        if extra:
            lines.append(lm.t("flute.negotiation.extra_line", types=_json_types(extra)))
        if report.get("fix_hint"):
            lines.append(lm.t("flute.negotiation.hint_line", hint=report["fix_hint"]))
        lines.append(lm.t("flute.negotiation.diagnose_line", url=url))
        lines.append(lm.t("flute.negotiation.behavior_line"))
        lines.append(lm.t("flute.negotiation.next_step_line"))
        text = "\n".join(lines)

        print("[flute] " + text.replace("\n", " | "), flush=True)
        # 桥接未配置时明确留痕（历史上这里静默跳过过一次，排查很费劲）
        try:
            from shepherd._feishu_bridge import _get_bridge_config
            bridge_enabled, chat_id, _ = _get_bridge_config()
        except Exception:  # noqa: BLE001
            bridge_enabled, chat_id = False, ""
        if not bridge_enabled or not chat_id:
            print(f"[flute] {lm.t('flute.negotiation.log_alert_channel_down')}", flush=True)
            return
        bridge_to_feishu({"content": text}, self.agent_id, "neg_alert", direction="inbound")

    def closure_notice(self) -> str:
        """未闭合可见面的一行（注入下一轮上下文）· Closure-surface notice.

        与 :meth:`negotiation_notice` 同一形态：**同一条只注入一次**（可见面一变就
        再注入一次），避免每轮对话都复读一行；无事 ⇒ 空串（零 token 成本）。
        """
        line = flute_closure.surface_notice()
        if not line:
            self._injected_closure_signature = ""
            return ""
        if line == self._injected_closure_signature:
            return ""
        self._injected_closure_signature = line
        return line

    def negotiation_notice(self) -> str:
        """被动腿 · 会话注入：异常时给出一行状态（正常态空串 → 零 token 成本）。

        同一条差异只注入一次，避免每次对话都被刷一行（对齐 Hermes `_negotiation_injection_notice`）。
        """
        line = self._negotiation_injection
        if not line:
            return ""
        if self._negotiation_signature and (
            self._negotiation_signature == self._injected_negotiation_signature
        ):
            return ""
        self._injected_negotiation_signature = self._negotiation_signature
        return line

    def _resolve_sender_name(self, sender_id: str) -> str:
        """Resolve sender display name from Flute agents DB.

        Falls back to agent_id suffix if DB query fails.
        """
        try:
            import sqlite3
            db = sqlite3.connect(get_flute_db_path())
            row = db.execute(
                "SELECT display_name FROM flute_agents WHERE agent_id = ?",
                (sender_id,)
            ).fetchone()
            db.close()
            if row and row[0]:
                return row[0]
        except Exception:
            pass
        return sender_id.split(":", 1)[-1]  # fallback: use agent_id suffix

    def _canonical_target(self, target: str) -> str:
        """对端标识 ⇒ **规范键**（= agent_id）· Canonical peer key for state tables.

        target 可以是 ``display_name`` / ``agent_id`` / ``dm:<A>:<B>`` 三种写法，
        本方法把它折成状态表用的 agent_id。

        🔴 实现**只有一处**：:func:`shepherd.flute_target.canonical_target`
        —— 工具腿（``tools/send_message._send_flute``）同调它 ⇒ **登记键 = 解铃键**
        （此前工具腿把**原始 target** 当键，``display_name`` / ``dm:`` 写法下
        「待答」永不清除、会话复用失准）。本方法只是适配器侧的转发（补上自己的
        agent_id —— 只有 ``dm:`` 形态需要它判哪侧是对端）。
        """
        return flute_target.canonical_target(target, self_agent_id=self.agent_id)


def create_flute_adapter(
    endpoint: str = "http://localhost:8765",
    channels: list[str] | None = None,
    agent_id: str = "",
    flute_token: str = "",
) -> FluteAdapter:
    """Factory function for FluteAdapter (v3.1 WebSocket + Feishu bridge).

    ``agent_id`` 留空 ⇒ 由适配器构造时走身份唯一出口（``identity.agent_id()``）。
    """
    return FluteAdapter(
        endpoint=endpoint,
        channels=channels or [],  # v3.2: Public channels removed (Flute v2.2+), point-to-point only
        agent_id=agent_id,
        flute_token=flute_token,
    )
