"""牧笛目标**规范键** · Canonical target key for Flute state tables.

对端在牧笛里有三种写法，指向**同一个 agent**：

  · ``agent_id``     —— ``<framework>:<profile>``（如 ``shepherd:example-agent``）
  · ``display_name`` —— 目录里的可读名（如 ``牧羊人``）
  · ``channel_id``   —— 私聊频道号 ``dm:<A>:<B>``

宿主侧的**状态表**全部按 **agent_id** 记（适配器入站置位）：story 锚点
（``tools/send_message._pending_story_id``）、会话表（``_conversation_by_target``）、
入站类型（``_inbound_type_by_sender``）、「待答」面（``flute_closure._awaiting``）。
⇒ **出站侧也必须用同一把键进表**，否则「登记键 ≠ 解铃键」：

  · 会话复用失准（出站按 ``display_name`` 建会话，入站按 ``agent_id`` 读 ⇒ 读不到）
  · ``feedback`` 留下的「待答」**永不清除**（解铃腿按入站 ``sender`` 解，
    那是 agent_id）—— 可见面变噪声，且 `finalize_round` 会把同一目标的
    真实欠账**减掉**（未闭合 = 本轮对端欠回话 − 已写出 − 待答）

本模块是**唯一实现**：适配器（``plugins/platforms/flute/adapter``）与工具腿
（``tools/send_message._send_flute``）同调 :func:`canonical_target` ——
不各写一份（两份必然发散：一份折叠、一份不折叠，故障只在其中一条路上显形）。

## 第二个维度：**会话**（F7 · 照 Hermes v4.7 已修形态）

同一个对端**可以同时跑多路会话**。只按 `agent_id` 记的状态表在第二路进来时必然
覆盖第一路 ⇒ 「收尾 / 回投落到**最后写入**的那个会话」（错配）。修法与 Hermes v4.7
同形：**会话已知 ⇒ 按会话查**；会话未知 ⇒ 只有旧的按对端兜底表可依。

  · :func:`conversation_key` —— ``(agent_id, conversation_id)``（形状不认 ⇒ ``None``）
  · :func:`state_key`        —— ``(agent_id, conversation_id | "")``（未知 ⇒ 兜底槽）
  · :func:`looks_like_conversation_id` —— 认不认得那个会话号（``conv-…``）

⚠️ 会话号**只认形状**：认不出**不发明会话**（那是「把不相干的线程标识并成同一会话」，
比覆盖更难查）。历史遗留的按对端表**保留为兜底**，不再作首选。

⚠️ 只用于**状态键**：寻址（URL / 信封里的 ``to`` / 飞书桥接的名字）仍用**原始 target**，
那是对端的真实收件地址，不属于本模块的职责。

Design: docs/design/flute-adapter.md（§3.5.1 状态键必须折成 agent_id）
"""

from __future__ import annotations

import sqlite3

from .paths import get_flute_db_path


def canonical_target(target: str, *, self_agent_id: str = "") -> str:
    """把对端标识折叠成**规范键**（= agent_id）· Fold a peer reference to its canonical key.

    三种形态（与适配器入站置位的键空间一致）：

      ① ``dm:<A>:<B>`` —— 频道号 ⇒ 折出**对端**那一侧的 agent_id
         （按 *self_agent_id* 判哪一侧是自己；形态不完整 ⇒ 落到 ③）。
         两种形状都认：存量 ``dm:shepherd:a:shepherd:b``（五段）与
         v5.0 的 ``dm:<uid>:<uid>``（三段 —— uid 不含 ``:``）。
      ② 含 ``:`` 的裸 ``agent_id`` ⇒ **原样**（它已经是规范键）
      ③ 其余（``display_name``）⇒ 查牧笛注册库 ``flute_agents.display_name``；
         **查不到 ⇒ 原样返回**（认不出的形状不发明归属：宁可让「解铃」需要
         原样键，也不把一条消息挂到一个猜出来的对端上）

    幂等：``canonical_target(canonical_target(x)) == canonical_target(x)``
    （②③ 的返回值要么含 ``:`` 要么查不到，再折叠一次不变）。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:<A>:<B>``）。
        self_agent_id: 本方 agent_id —— 只有 ``dm:`` 形态需要它判「哪侧是对端」。

    Returns:
        规范键（空入参 ⇒ 空串）。
    """
    raw = str(target or "").strip()
    if not raw:
        return ""

    if raw.startswith("dm:"):
        parts = raw.split(":")
        if len(parts) == 3:
            # v5.0 新形态：uid 里**没有** ``:`` ⇒ ``dm:<uid_a>:<uid_b>`` 只有三段。
            # （16 位 uid 是 Crockford Base32，不含分隔符；这不是「猜结构」，是
            #  频道 id 的两种合法形状之一 —— 长度不同即形状不同。）
            agent_a, agent_b = parts[1], parts[2]
            return agent_b if self_agent_id == agent_a else agent_a
        if len(parts) >= 5:
            agent_a = f"{parts[1]}:{parts[2]}"
            agent_b = f"{parts[3]}:{parts[4]}"
            return agent_b if self_agent_id == agent_a else agent_a
    elif ":" in raw:
        # 裸 agent_id：已经是规范键（不再查库 —— 键空间本来就是这个）
        return raw

    # v5.0：uid 不含 ``:``，但它**本身就是规范键**（不是 display_name）
    # ⇒ 直接原样返回，不进目录查询（否则每条消息多一次 sqlite 查询，且
    #   万一某台机器把 display_name 设成同形状的串就会误判归属）。
    from . import identity as _identity

    if _identity.is_uid(raw):
        return raw.upper()

    resolved = _agent_id_for_display_name(raw)
    return resolved or raw


def _agent_id_for_display_name(display_name: str) -> str:
    """``display_name`` ⇒ ``agent_id``（查不到 / 读库失败 ⇒ 空串）· Registry lookup.

    读库失败**不抛**：键归一化不该把一次发送拖垮（失败 ⇒ 空串 ⇒ 调用方原样用
    原始串；「查不到」与「没查成」在**本函数**里同解 —— 不发明归属是同一件事）。
    """
    try:
        db = sqlite3.connect(get_flute_db_path())
        try:
            row = db.execute(
                "SELECT agent_id FROM flute_agents WHERE display_name = ?",
                (str(display_name or ""),),
            ).fetchone()
        finally:
            db.close()
        if row:
            return str(row[0] or "")
    except Exception:  # noqa: BLE001 - 注册库读不到 ⇒ 退化成「认不出」
        pass
    return ""


# ══════════════════════════════════════════════════════════════════════
# 会话维度 · The conversation dimension（F7 · 照 Hermes v4.7 已修形态）
# ══════════════════════════════════════════════════════════════════════

#: 服务端会话号前缀（**发起方生成**时用这个形状）。别的语境里的 ``thread_id``
#: （网关给其他平台塞进 metadata 的线程标识）不能被当成会话号，否则会把不相干的
#: 东西并进同一个「会话」（比覆盖更难查的错法）。
CONVERSATION_ID_PREFIX = "conv-"

#: 服务端会话号**可识别的形状**。服务端统一模型（``app/unified_model.py``）的会话号
#: 是 ``cv_`` + ULID（另有归集会话 ``cv_legacy``），历史形状 ``conv-…`` 仍要认 ——
#: 线上真实会话号就在入站的 ``conversation_id`` / ``unified_conv_id`` 里，只认一种
#: 形状会让会话维度**整条失效**（进度归属、按会话的状态表全靠它认得出）。
#: 照 Hermes 侧 ``_CONV_ID_PREFIXES`` 同形：两边都认，认不出照旧不发明会话。
CONVERSATION_ID_PREFIXES: tuple[str, ...] = ("cv_", CONVERSATION_ID_PREFIX)


def new_conversation_id() -> str:
    """生成一个新会话号（**发起方生成**，形状与真源同前缀）· Mint a conversation id.

    🔴 会话号的**形状**也只有这一处实现（``CONVERSATION_ID_PREFIX``）：发起方在
    ``task`` / ``request`` / ``query`` 上生成新会话时用它 —— 别处再写一遍
    ``f"conv-…"`` 就是第二套键空间（``looks_like_conversation_id`` 立刻会对它
    失效，而且失效是静默的）。

    Returns:
        形如 ``conv-<16 hex>`` 的新会话号。
    """
    import uuid

    return f"{CONVERSATION_ID_PREFIX}{uuid.uuid4().hex[:16]}"


def looks_like_conversation_id(value: object) -> bool:
    """这是不是**服务端会话号**（``cv_…`` / ``conv-…``）· Is this a Flute conversation id?

    照 Hermes v4.7 的 ``FluteAdapter._looks_like_conversation_id`` 同形：
    **认形状，不认「谁给的」**。认不出 ⇒ ``False`` ⇒ 调用方**不发明会话**
    （退回按对端记的兜底表），而不是拿一个来历不明的串当会话键。

    🔴 **两种形状都认**（Hermes 侧已按此修）：服务端统一模型的会话号是 ``cv_`` + ULID，
    历史形状是 ``conv-…``。只认后者 ⇒ 线上会话号判不出来 ⇒ 会话维度静默失效。

    Args:
        value: 待判的值（可能是 ``None`` / 非字符串 —— 一律 ``False``）。

    Returns:
        是会话号形状 ⇒ ``True``。
    """
    return isinstance(value, str) and value.startswith(CONVERSATION_ID_PREFIXES)


def state_conversation_id(frame: object) -> str:
    """Frame 的**状态机会话号**（legacy 字段优先）· State-machine id from a Flute frame.

    Flute 统一 WS 帧（`9cdb747` 起）把入站帧的 ``conversation_id`` 换成了**统一会话号**
    （``cv_…``），状态机会话号（``conv-…``，Flute 状态机 / ``flute_conversations`` 的
    主键）只出现在明确命名的 ``legacy_conversation_id`` 里：

      · ``conversation_id`` / ``unified_conv_id`` —— 只给进度、已读回执、统一视图用
      · ``legacy_conversation_id`` —— 状态机 / 协议 closure 的会话键（外发必须带它，
        否则 Flute 409 ``conversation_limit``：它把回包当成「用非 opener 类型开了新会话」）

    旧帧只有 ``conversation_id``（那时它就是状态机号）⇒ 原样退回，行为不变。

    Args:
        frame: 入站 WS 帧（或带同名字段的 dict；非 dict ⇒ 空串）。

    Returns:
        状态机会话号；两种字段都没有 ⇒ 空串。
    """
    if not isinstance(frame, dict):
        return ""
    return str(frame.get("legacy_conversation_id") or frame.get("conversation_id") or "")


def state_key(peer: str, conversation_id: str = "", *, self_agent_id: str = "") -> tuple[str, str]:
    """状态表键 ``(规范对端键, 会话号 | "")`` · Key for the host-side state tables.

    第二维 = 会话号；**认不出 / 没给** ⇒ 空串 = 旧的「按对端」兜底槽
    （``flute_target`` 文档头「第二个维度」段）。这就是本仓**唯一**的一处键空间
    实现：适配器与工具腿都从这里取键，不各写一份。

    ⚠️ 只是**状态键**：寻址仍用原始 target（见本模块文档头）。

    Args:
        peer: 对端标识（``agent_id`` / ``display_name`` / ``dm:<A>:<B>``）。
        conversation_id: 服务端会话号（非 ``conv-…`` 形状 ⇒ 视作未知）。
        self_agent_id: 本方 agent_id（只有 ``dm:`` 形态需要它判哪侧是对端）。

    Returns:
        ``(规范对端键, 会话号)``；对端认不出 ⇒ ``("", ...)``（调用方据此不写表）。
    """
    return (
        canonical_target(peer, self_agent_id=self_agent_id),
        str(conversation_id or "").strip() if looks_like_conversation_id(conversation_id) else "",
    )


def conversation_key(
    peer: str, conversation_id: str, *, self_agent_id: str = ""
) -> tuple[str, str] | None:
    """会话索引键 ``(规范对端键, 会话号)``；**会话未知 ⇒ ``None``** · Conversation index key.

    与 :func:`state_key` 的差别只有一个：**会话未知时不给兜底槽，给 ``None``**。
    按会话建的**索引表**（入站类型 / story 锚点 / 会话号）用它 —— 会话未知就
    **不写索引**（写了会往兜底槽里灌一条「其实不知道属于哪个会话」的记录，
    读侧再分不清它是哪一路）。

    Args:
        peer: 对端标识。
        conversation_id: 服务端会话号。
        self_agent_id: 本方 agent_id。

    Returns:
        ``(规范对端键, 会话号)``；对端或会话认不出 ⇒ ``None``。
    """
    peer_key, conv = state_key(peer, conversation_id, self_agent_id=self_agent_id)
    if not peer_key or not conv:
        return None
    return (peer_key, conv)
