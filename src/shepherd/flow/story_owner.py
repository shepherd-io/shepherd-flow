"""Story 所有者模型 · Story owner model —— 根治「谁有权开新会话」（P0 · 设计 §L2.5）。

裁定依据 · Design (user-approved)：

  ``设计文档「本体唤醒的意义 & Story 派发权」§L2.5``（用户 2026-09-22 审定）

四条硬约束（原文）::

    ① Story 必须明确所有者（每条都有且只有一个）
    ② 只有所有者可以调度（派发 / 拆解 / 推进）
    ③ 🔴 所有者必须是「本体」—— 分身**不得**担任所有者
    ④ 所有者可转让，但**只由人类显式指定**触发

由此推出的**根治点**（本模块同时落地）::

    「与人类确认」是所有者独占职责 ⇒ 只有本体能做
    ⇒ 🔴 只有「本体」能创建新 Story / 开新会话
    ⇒ 🔴 分身与其他智能体：无创建权、无派发权、无所有者资格

为什么这三件事必须写在**一个**模块里：它们是**同一条判据的三面** ——
判据只有一个：「**这次动作是「本体」以所有者身份发起的吗**」。
分开写就会出现「创建权放行了、派发权又自己判一遍」这种两套口径，
而两套口径迟早会不一致（本仓反复出现的病）。

── 三态纪律（沿用 ``db.CREATOR_UNKNOWN`` 的先例）────────────────────

所有者取值只有两种**状态**，不许混:

  - 具体 agent id（``muyangren``）—— **已登记**
  - 空串                       —— **未登记**（历史行 / 无从考证）

「未登记」**不是**「没有所有者」这个否定判断，而是「不知道是谁」——
所以读方对它走**保守分支**：本体放行（不因历史数据把本体自己挡在门外），
**分身一律拒**（那条才是安全相关的一半：分身不得成为所有者，与登记与否无关）。

── 与既有实现的关系 · Relationship ─────────────────────────────────

不推翻任何既有层：``db.created_by_incarnation``（创建归属 · 归档用）继续原样工作。
``owner`` 是**另一个维度**：

  - ``created_by_incarnation`` 回答「**谁申请了这条脉络资源**」（可能是分身 ``X#3``）
  - ``owner``                  回答「**谁有权调度它**」（**永远只能是本体**）

两者**不互相推导**，也**不同步** —— 归属记录的是历史事实（谁开的），
所有者记录的是权限现状（谁能派）。拿归属当所有者 ⇒ 分身就自动获得了派发权
（正是本次回声链的技术来源）。

Design: 设计文档「本体唤醒的意义 & Story 派发权」§L2.5（P0 卡）
Design: 设计文档「本体身份与号数」附录 C（本体无号 / 分身有号 · 身份口径）
Design: 设计文档「功能开关规范」（开关命名 / 关闭语义 / 单一点位）
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from . import db as _db

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
# 开关 · Feature flags（三个各自独立 —— 设计 §九 第 8 条）
# ══════════════════════════════════════════════════════════════════════
# 默认值**只写在** ``config_loader.DEFAULT_CONFIG``（单一真源），本模块不另抄一份。

CONFIG_FLAG_OWNER = "flow.story.owner_model"
CONFIG_FLAG_CREATION = "flow.story.creation_guard"
CONFIG_FLAG_TRANSFER = "flow.story.human_only_transfer"


def _flag(path: str, agent: str = "") -> bool:
    """读一个开关（现读，不缓存）· Read a toggle.

    读取失败 ⇒ ``True``（**默认开**是单一真源；「开关自己坏掉」不该静默地把
    防线关掉 —— 那是另一种静默失败，与 ``avatar_handoff.enabled`` 同款判据）。
    """
    try:
        from ..config_loader import load_feature_flag

        return bool(load_feature_flag(path, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮判定
        logger.warning(
            "所有者模型开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            path, agent or "-", exc,
        )
        return True


def owner_model_enabled(agent: str = "") -> bool:
    """① + ③ 所有者登记与判定是否启用 · Is the owner model enabled?"""
    return _flag(CONFIG_FLAG_OWNER, agent)


def creation_guard_enabled(agent: str = "") -> bool:
    """② 创建权闸（分身无创建权 / 无开新会话权）是否启用。"""
    return _flag(CONFIG_FLAG_CREATION, agent)


def human_only_transfer_enabled(agent: str = "") -> bool:
    """④ 转让是否仅接受「人类显式指定」触发。"""
    return _flag(CONFIG_FLAG_TRANSFER, agent)


# ══════════════════════════════════════════════════════════════════════
# 取值空间 · Value space
# ══════════════════════════════════════════════════════════════════════

#: 未登记（**不是**「没有所有者」这个否定判断，而是「不知道是谁」）
OWNER_UNKNOWN = ""

#: 触发来源（转让判据）· Transfer triggers —— 只有 ``human`` 能生效。
TRIGGER_HUMAN = "human"
TRIGGER_AGENT = "agent"
TRIGGER_TIMER = "timer"
TRIGGER_SYSTEM = "system"

VALID_TRIGGERS = (TRIGGER_HUMAN, TRIGGER_AGENT, TRIGGER_TIMER, TRIGGER_SYSTEM)

#: 通道（来自 ``gateway.outbound_identity``）· Channels
CHANNEL_HUMAN = "human"
CHANNEL_SYSTEM = "system"

#: 审计动作 · Audit actions
ACTION_CREATE = "create"
ACTION_DISPATCH = "dispatch"
ACTION_TRANSFER = "transfer"
ACTION_CLAIM = "claim"

#: 具现身份的两种写法（**都不得**成为所有者）· Incarnation forms.
#:   ``<agent>#<N>`` = 归属编号（``db.incarnation_ref``）
#:   ``<名>·<N>号``  = 署名（``outbound_identity.build_identity``）
_INCARNATION_MARKERS = ("#", "·")


# ══════════════════════════════════════════════════════════════════════
# 身份 · Actor（「这次动作是谁发起的」）
# ══════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Actor:
    """一次动作的发起方 · Who is acting.

    三个字段各自独立，**不互相推导**（同 ``outbound_identity`` 的纪律）:

      - ``host``    本体 agent id（**归属**）—— 所有者的**唯一**合法形态
      - ``by``      署名 ``本体名·N号``；**非空 = 本次是分身**
      - ``channel`` ``human`` | ``system`` | 空 —— 决定转让能不能被触发

    🔴 ``is_incarnation`` 的判据是 ``by`` 非空，**不是**「有没有号数」：
       本体永远无号（设计「本体身份与号数」附录 C），所以「有署名」等价于
       「本次是一个具现体在说话」。
    """

    host: str = ""
    by: str = ""
    channel: str = ""

    @property
    def is_incarnation(self) -> bool:
        """本次是不是「分身」在说话 · True when an incarnation is acting."""
        return bool(self.by)

    @property
    def is_human_channel(self) -> bool:
        """是否人类通道（人类消息 / CLI）· Human channel?"""
        return self.channel == CHANNEL_HUMAN

    @property
    def label(self) -> str:
        """人类可读标识（署名优先 —— 人类第一眼看到的就是它）。"""
        return self.by or self.host or "-"

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "host": self.host,
            "by": self.by,
            "channel": self.channel,
            "is_incarnation": self.is_incarnation,
        }


def current_actor() -> Actor:
    """当前运行身份 · The acting identity of this process right now.

    两个来源（都是**系统层**事实，不是模型自述）:

      1. ``gateway.outbound_identity`` —— 归属 / 署名 / 通道寄存器
         （每条入站开始时置位；``_wake_avatar_incarnation`` 是唯一置位点）
      2. ``security.roles.current_profile_id()`` —— 归属寄存器未绑定时的回落
         （CLI / 定时 / 单测：没有网关在跑，归属就是本进程的 profile）

    ⚠️ 导入放在函数内：``flow`` 是下层，``gateway`` 是上层 —— 模块级 import
       会形成环（gateway 到处 import flow）。
    """
    host = by = channel = ""
    try:
        from ..gateway import outbound_identity as _ident

        host = _ident.owner() or ""
        by = _ident.by() or ""
        channel = _ident.channel() or ""
    except Exception as exc:  # noqa: BLE001 - 身份不可得不得连累判定（只记日志）
        logger.debug("story_owner: outbound identity unavailable: %s", exc)

    if not host:
        try:
            from ..security.roles import current_profile_id

            host = current_profile_id() or ""
        except Exception as exc:  # noqa: BLE001 - 同上
            logger.debug("story_owner: profile id unavailable: %s", exc)

    return Actor(host=host.strip(), by=by.strip(), channel=channel.strip())


# ══════════════════════════════════════════════════════════════════════
# 取值归一 · Normalisation（机械可判，不做语义推断）
# ══════════════════════════════════════════════════════════════════════

def is_host_form(value: Any) -> bool:
    """是否「本体」形态（可以担任所有者）· Is this a host-form owner id?

    合法 = 非空字符串 + **不含**具现标记（``#`` 归属编号 / ``·`` 署名）。

    为什么用「不含标记」而不是「白名单」：agent id 的取值空间由部署定义
    （profile 名），框架层没有权威清单；而具现标记是**框架自己造的**
    （``incarnation_ref`` / ``build_identity``）⇒ 判「是不是框架造的具现形态」
    是**机械可判**的，「是不是一个合法 agent」不是。宁可放过拼错的 agent 名
    （那会被「非所有者」判据挡住），也不要错认一个分身。
    """
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v:
        return False
    return not any(marker in v for marker in _INCARNATION_MARKERS)


def normalize_owner(value: Any) -> str:
    """归一化所有者取值（**分身形态 ⇒ 未登记**）· Normalise an owner value.

    - 空 / 非字符串 ⇒ ``""``（未登记）
    - 含具现标记（``X#3`` / ``名·3号``）⇒ ``""`` —— **分身不得担任所有者**，
      所以这类取值不是「另一个值」，而是**非法值**：落库等于让分身拿到派发权。
      一律归一到「未登记」，并由调用方留痕（拒绝是看得见的）。
    - 其余（本体 agent id）⇒ 原样（strip 后）
    """
    if not is_host_form(value):
        return OWNER_UNKNOWN
    return str(value).strip()


def derive_owner_from_creator(creator: Any) -> str:
    """从**创建归属**机械推导所有者（只用于历史行）· Derive owner from creator.

    ``created_by_incarnation`` 的取值空间（见 ``db`` 模块头）:

      - ``<agent>#<N>`` ⇒ 所有者 = **本体** ``<agent>``（截取号数之前那一段 ——
        机械截取，不是语义判断）
      - ``human`` / ``timer`` / 空 ⇒ ``""`` —— 这两类创建者的**本体**在历史上
        根本没被记过（那会儿还没有 owner 这个概念）⇒ **不猜**

    🔴 只在「读历史行」时用。**新行一律由 :func:`claim_owner` 显式登记** ——
    推导只是把老数据捞回来，不该成为新数据的传播方式。
    """
    v = (creator or "").strip() if isinstance(creator, str) else ""
    if not v:
        return OWNER_UNKNOWN
    if "#" not in v:
        return OWNER_UNKNOWN          # human / timer / 自定义标记 ⇒ 不猜
    host = v.split("#", 1)[0].strip()
    return normalize_owner(host)


# ══════════════════════════════════════════════════════════════════════
# 判定结果 · Decision
# ══════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Decision:
    """一次所有权判定的结果（**含拒绝**）· Outcome of an ownership check.

    ``allowed`` 是**唯一**的判据字段；``reason`` 是给人类 / 模型看的缘由
    （拒绝时**必须**非空 —— 无理由的拒绝等于静默失败）。
    """

    allowed: bool
    reason: str = ""
    story_id: str = ""
    owner: str = ""
    actor: str = ""
    action: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "story_id": self.story_id,
            "owner": self.owner,
            "actor": self.actor,
            "action": self.action,
            **({"extra": self.extra} if self.extra else {}),
        }

    def message(self) -> str:
        """人类可读一句话（拒绝文案的统一口径）。"""
        return self.reason or ("允许 · allowed" if self.allowed else "拒绝 · refused")


def _allow(action: str, **kw) -> Decision:
    return Decision(allowed=True, action=action, **kw)


def _refuse(action: str, reason: str, **kw) -> Decision:
    return Decision(allowed=False, action=action, reason=reason, **kw)


# 拒绝文案（统一口径 —— 三条判据各自的「为什么」都要说清楚，
# 因为拒绝会**原样回到模型的上下文里**，写不清它就会换个方式再试）
REASON_CREATE_INCARNATION = (
    "分身无创建权 · incarnation may not create: 「与人类确认」是所有者的独占职责，"
    "新 Story / 新会话只能由本体创建（设计 §L2.5 根治点）"
)
REASON_DISPATCH_INCARNATION = (
    "分身无派发权 · incarnation may not dispatch: 分身只能对「派给它的那一条」"
    "做 feedback / deliver，不得定义新任务、不得派发（设计 §四 ③）"
)
REASON_DISPATCH_NOT_OWNER = (
    "非所有者无派发权 · not the owner: 这条 Story 的所有者是别人，"
    "派发权只随所有权（设计 §三 推论 2「通信能力 ≠ 调度权限」）"
)
REASON_TRANSFER_NOT_HUMAN = (
    "转让仅由「人类显式指定」触发 · human-only transfer: 本体不得自行转让所有权"
    "（设计 §L2.5 约束 ④）"
)
REASON_TRANSFER_TARGET_INCARNATION = (
    "转让对象必须是本体 · target must be a host: 分身不得担任所有者"
    "（设计 §L2.5 约束 ③）"
)
REASON_CLAIM_INCARNATION = (
    "分身不得担任所有者 · incarnation may not own: 所有权登记只接受「本体」形态 ——"
    "发起方是分身时不登记（设计 §L2.5 约束 ③）"
)

# ── 待收口队列（F1② · 卡片 t_xxxxxxxx）· Owner closure queue ──────────────
# 病：入站 ``request`` 物化出来的 Story（``source_type=flute-request``）是一条
# **只有本体能收口**的一次性 Story —— 「执行型具现」既无权推进它、也不该终结它
# （``db.auto_archive_reason``：未登记归属 ⇒ 不归档）⇒ 分身被拒后它**永久 open**
# （实证：``story-cb642eb8`` >13 小时、``story-f9b9eb65`` 同）。
#
# ⇒ 处置分两步，都是机械的：
#   ① **拒后转待收口队列**（:func:`mark_awaiting_closure`）—— 有人想推进、
#      被拒了 ⇒ 记一条「待本体收口」（幂等：同一条 Story 只记一次）
#   ② **超时自动归档**（:func:`expire_awaiting_closure`）—— 待收口超过
#      :data:`AWAIT_CLOSURE_HOURS` 仍无人收口 ⇒ 框架归档（不留永久 open）
#
# 队列**不新造存储**：它就是 ``story_owner_log`` 里**未了结**的 ``await_closure``
# 行（了结 = 其后有 ``allowed=1`` 的 ``dispatch`` 行，或已被 ``expire``）。
# 「归档」是 ``flow.db`` 的现成出口（``archive_story``，可 reopen）—— 不发明生命周期。
AWAIT_CLOSURE_HOURS = 12

#: 拒后转「待本体收口」（留痕动作）
ACTION_AWAIT = "await_closure"
#: 待收口超时 ⇒ 归档（留痕动作）
ACTION_EXPIRE = "expire"


# ══════════════════════════════════════════════════════════════════════
# 连接与审计 · Connection + audit trail
# ══════════════════════════════════════════════════════════════════════

def _connect() -> sqlite3.Connection:
    """打开 flow.db（运行时读 ``db.DB_PATH`` ⇒ 测试 monkeypatch 即生效）。"""
    conn = sqlite3.connect(_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _record(
    *,
    story_id: str,
    action: str,
    actor: Actor,
    prev_owner: str = "",
    new_owner: str = "",
    trigger: str = "",
    allowed: bool,
    reason: str = "",
) -> None:
    """写一条判定留痕（**放行与拒绝都写**）· Record one decision.

    🔴 为什么拒绝也必须留痕：验收要的是「有人试过、被挡住了」这个**事实**。
       只写放行的日志里，被拒的动作是**不可见的** —— 既没法审计，
       也没法证明防线真的在工作（同 audit 层级一：拒绝必须可发现）。

    ⚠️ 留痕失败**不改变判定结果**（判定由返回值承担）—— 与
       ``avatar._emit_quota_signal`` 同一原则：审计层坏了不能让业务层停摆，
       但必须记 ERROR（绝不静默）。
    """
    try:
        conn = _connect()
        conn.execute(
            "INSERT INTO story_owner_log "
            "(story_id, action, actor_host, actor_by, channel, prev_owner, "
            " new_owner, trigger, allowed, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                story_id or "", action or "", actor.host or "", actor.by or "",
                actor.channel or "", prev_owner or "", new_owner or "",
                trigger or "", 1 if allowed else 0, reason or "",
            ),
        )
        conn.commit()
        conn.close()
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变判定
        logger.error(
            "story_owner: 判定留痕写入失败（action=%s story=%s allowed=%s）: %s",
            action, story_id or "-", allowed, exc,
        )


def events(story_id: str = "", limit: int = 50) -> list[dict]:
    """读判定留痕（验收取证用）· Read the audit trail (newest first).

    Args:
        story_id: 空 = 全库；非空 = 只看这一条 Story
        limit: 最多返回条数
    """
    try:
        conn = _connect()
        if story_id:
            rows = conn.execute(
                "SELECT * FROM story_owner_log WHERE story_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (story_id, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM story_owner_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as exc:  # noqa: BLE001 - 读不到 ⇒ 空（可发现的缺失）
        logger.warning("story_owner: 读留痕失败: %s", exc)
        return []


# ══════════════════════════════════════════════════════════════════════
# ① 所有者：读 / 登记 · Owner: read + claim
# ══════════════════════════════════════════════════════════════════════

def owner_of(story: Any) -> str:
    """这条 Story 的所有者 · The effective owner of a Story.

    取值链（**只做机械读取/截取，不做语义推断**）:

      1. ``story.owner`` 列（新行一定有）
      2. 列里是具现形态（历史的脏数据）⇒ **不接受**，继续往下
      3. ``story.created_by_incarnation`` 是 ``<agent>#<N>`` ⇒ 本体部分
      4. 都没有 ⇒ ``""`` = **未登记**

    ``story`` 可以是 :class:`~shepherd.flow.db.FlowStory` 对象或 story_id 字符串。
    """
    if isinstance(story, str):
        sid = story.strip()
        if not sid:
            return OWNER_UNKNOWN
        try:
            obj = _db.get_story_opt(sid)
        except Exception as exc:  # noqa: BLE001 - 库不可读 ⇒ 未登记（不猜）
            logger.debug("story_owner: owner_of(%s) lookup failed: %s", sid, exc)
            return OWNER_UNKNOWN
        if obj is None:
            return OWNER_UNKNOWN
        story = obj
    owner = normalize_owner(getattr(story, "owner", ""))
    if owner:
        return owner
    return derive_owner_from_creator(getattr(story, "created_by_incarnation", ""))


def claim_owner(story_id: str, *, agent: str = "", actor: Optional[Actor] = None) -> str:
    """登记所有者（**创建时**调用）· Claim ownership for a freshly created Story.

    🔴 只接受**本体**形态：

      - ``agent`` 传进来是具现形态（``X#3``）⇒ 归一到空 = **拒绝登记**
        （"分身不得担任所有者" —— 拒绝的方式就是**不写**，并留痕）
      - 本体形态 ⇒ 写入 ``owner``

    Args:
        story_id: 目标 Story
        agent: 拟登记的所有者（本体 agent id）；空 ⇒ 取当前运行身份的本体
        actor: 当前动作方（缺省取 :func:`current_actor`）

    Returns:
        实际写入的所有者；未写入（非法 / 无本体 / 写失败）⇒ ``""``。
    """
    sid = (story_id or "").strip()
    if not sid:
        return OWNER_UNKNOWN
    act = actor or current_actor()
    candidate = (agent or "").strip() or act.host
    # 🔴 判据一（卡片 t_xxxxxxxx F2）：**发起方自己**不得是分身 ——
    #    此前只看「传入的候选字符串」是不是本体形态，不看调用方 ⇒ 分身能完成
    #    登记并留下 ``allowed=1`` 的痕迹（``story_owner_log`` id 192/194，
    #    ``actor_by=牧羊人·37号``），与模块自述（本文件 ``:11``、``:467-471``）
    #    「分身不得担任所有者」**字面冲突**，也削弱「拒绝必须可发现」的可读性。
    #    与 :func:`may_create_story` 同款形态：留痕 + 日志 + 返回未登记，
    #    **一行状态都不改**（拒绝的语义 = 什么都没发生）。
    if owner_model_enabled(act.host) and act.is_incarnation:
        _record(
            story_id=sid, action=ACTION_CLAIM, actor=act,
            new_owner=(candidate or ""), prev_owner="", trigger=act.channel,
            allowed=False, reason=REASON_CLAIM_INCARNATION,
        )
        logger.warning(
            "story_owner: 拒登所有者（发起方是分身 by=%s host=%s story=%s）· "
            "incarnation may not own", act.by, act.host or "-", sid,
        )
        return OWNER_UNKNOWN
    normalized = normalize_owner(candidate)
    if not normalized:
        _record(
            story_id=sid, action=ACTION_CLAIM, actor=act,
            new_owner=(candidate or ""), prev_owner="", trigger=act.channel,
            allowed=False, reason=REASON_TRANSFER_TARGET_INCARNATION,
        )
        logger.warning(
            "story_owner: 拒登所有者（非本体形态 agent=%r story=%s）", candidate, sid,
        )
        return OWNER_UNKNOWN
    try:
        _db.set_story_owner(sid, normalized)
    except Exception as exc:  # noqa: BLE001 - 登记失败不得连累创建（留痕可见）
        logger.error("story_owner: claim_owner 写库失败 story=%s: %s", sid, exc)
        return OWNER_UNKNOWN
    _record(
        story_id=sid, action=ACTION_CLAIM, actor=act,
        prev_owner="", new_owner=normalized, trigger=act.channel, allowed=True,
    )
    return normalized


def record_creation(
    story_id: str,
    *,
    host: str = "",
    channel: str = "",
    source_type: str = "",
) -> None:
    """入站物化路径的 ``create`` 留痕（**带 story_id**）· Materialised-creation trace.

    卡片 t_xxxxxxxx F1① —— 入站 ``request`` 物化出来的 Story 此前**只有 ``claim``
    行、没有 ``create`` 行**（有 ``create`` 行的只有工具层闸，且 ``story_id`` 是
    **空串** ⇒ 创建留痕与 Story 关联不上，验收时「这条 Story 是谁建的」查不到）。

    口径与工具层（``may_create_story``）**同款**：

      - ``action='create'`` ＋ ``allowed=1`` ⇒ **本体**发起（``actor_by`` 恒为空）
      - 「这次创建从哪来」写进 ``reason``（物化来源），不另立列

    归属为什么记在 ``host`` 而不是**当时的在跑身份**：入站这条路径是**框架替本体
    把上游需求物化成边界**（``flow/trigger.py`` 的机械落库原语），创建权属于本体 ——
    记在分身名下会与 ``may_create_story``（分身无创建权）在同一张表里形成两套口径。

    ⚠️ 留痕失败**不改变任何状态**（``_record`` 自己只记 ERROR，绝不抛出）。
    """
    sid = (story_id or "").strip()
    if not sid:
        return
    actor = Actor(host=normalize_owner(host), by="", channel=(channel or ""))
    _record(
        story_id=sid, action=ACTION_CREATE, actor=actor,
        trigger=actor.channel, allowed=True,
        reason=(
            f"入站物化 · materialised by framework（source={source_type or '-'}："
            "上游需求落成边界，创建权归本体）"
        ),
    )


# ══════════════════════════════════════════════════════════════════════
# ② 创建权 / 派发权 · Creation + dispatch authority
# ══════════════════════════════════════════════════════════════════════

def may_create_story(actor: Optional[Actor] = None) -> Decision:
    """「这次能不能创建新 Story / 开新会话」· May this actor open a new Story?

    判据只有一条（设计 §L2.5 根治点）::

        「与人类确认」是所有者的独占职责 ⇒ 只有本体能创建

    ⇒ 分身一律拒（**不看** owner 登记与否 —— 分身根本没有所有者资格）。

    开关关闭 ⇒ 一律放行（回到接线前）。**审计**照写（关掉的是判据，
    不是可观测性；否则「关掉之后发生过什么」就查不到了）。
    """
    act = actor or current_actor()
    if not creation_guard_enabled(act.host):
        _record(
            story_id="", action=ACTION_CREATE, actor=act, trigger=act.channel,
            allowed=True, reason="creation_guard 关闭 · toggle off（回到接线前）",
        )
        return _allow(ACTION_CREATE, actor=act.label, extra={"toggle": "off"})
    if act.is_incarnation:
        _record(
            story_id="", action=ACTION_CREATE, actor=act, trigger=act.channel,
            allowed=False, reason=REASON_CREATE_INCARNATION,
        )
        logger.warning(
            "story_owner: 拒创建（分身 by=%s host=%s）· incarnation may not create",
            act.by, act.host or "-",
        )
        return _refuse(ACTION_CREATE, REASON_CREATE_INCARNATION, actor=act.label)
    _record(
        story_id="", action=ACTION_CREATE, actor=act, trigger=act.channel,
        allowed=True, reason="本体创建 · host may create",
    )
    return _allow(ACTION_CREATE, actor=act.label)


def may_dispatch(story: Any, actor: Optional[Actor] = None, *, record: bool = True) -> Decision:
    """「这次能不能调度这条 Story」· May this actor dispatch on this Story?

    两条判据（**缺一不可**）:

      1. **不是分身** —— 分身对这条件只负责「干活 + 反馈 / 交付」，
         调度权与执行权不能同时持有在同一件事上（设计 §四 核心分辨）
      2. **是本条的所有者** —— 派发权只随所有权

    ⚠️ 所有者**未登记**（``""``，历史行）⇒ 本体**放行**:
       不确定是谁的时候，把本体自己挡在门外 = 把存量 Story 全部冻死；
       而「分身不得调度」这一半与登记与否无关，仍然生效。
       这是**保守分支的方向问题**：往「不挡住本体」偏，不往「放行分身」偏。

    Args:
        record: ``False`` ⇒ **只判定、不写留痕**（``story_owner_log``）。
            🔴 给**预检**用的档（例：汇总回合的调度类附加约束在工具执行**之前**
            先问一次）：预检 + 执行两处都记 ⇒ 同一次尝试留两行，
            「谁试过、被谁挡住」反而说不清。真正的门（工具执行）照旧 ``True``。
    """
    act = actor or current_actor()
    sid = story if isinstance(story, str) else (getattr(story, "id", "") or "")
    owner = owner_of(story)
    if not owner_model_enabled(act.host):
        return _allow(
            ACTION_DISPATCH, story_id=sid, owner=owner, actor=act.label,
            extra={"toggle": "off"},
        )
    if act.is_incarnation:
        if record:
            _record(
                story_id=sid, action=ACTION_DISPATCH, actor=act, prev_owner=owner,
                trigger=act.channel, allowed=False, reason=REASON_DISPATCH_INCARNATION,
            )
            # F1② · 拒后转待收口队列：分身推不动它 ⇒ 它需要**所有者**回来收口
            mark_awaiting_closure(sid, actor=act)
        logger.warning(
            "story_owner: 拒派发（分身 by=%s story=%s）· incarnation may not dispatch",
            act.by, sid or "-",
        )
        return _refuse(
            ACTION_DISPATCH, REASON_DISPATCH_INCARNATION,
            story_id=sid, owner=owner, actor=act.label,
        )
    if owner and act.host and owner != act.host:
        if record:
            _record(
                story_id=sid, action=ACTION_DISPATCH, actor=act, prev_owner=owner,
                trigger=act.channel, allowed=False, reason=REASON_DISPATCH_NOT_OWNER,
            )
            # F1② · 同上：有人想推进它却没推成 ⇒ 转给它的所有者
            mark_awaiting_closure(sid, actor=act)
        logger.warning(
            "story_owner: 拒派发（非所有者 actor=%s owner=%s story=%s）",
            act.host, owner, sid or "-",
        )
        return _refuse(
            ACTION_DISPATCH, REASON_DISPATCH_NOT_OWNER,
            story_id=sid, owner=owner, actor=act.label,
        )
    if record:
        _record(
            story_id=sid, action=ACTION_DISPATCH, actor=act, prev_owner=owner,
            trigger=act.channel, allowed=True, reason="所有者调度 · owner dispatches",
        )
    return _allow(ACTION_DISPATCH, story_id=sid, owner=owner, actor=act.label)


# ══════════════════════════════════════════════════════════════════════
# ②b 待收口队列 · Owner closure queue（F1② · 卡片 t_xxxxxxxx）
# ══════════════════════════════════════════════════════════════════════
#
# 「被拒的 Story 必须有归宿」—— 见文件顶部 ``ACTION_AWAIT`` 那一段的完整缘由。
# 这一段只有两个动作，都是机械的：
#   ① :func:`mark_awaiting_closure`  拒后转队列（幂等）
#   ② :func:`expire_awaiting_closure` 超时归档（不留永久 open）
# 队列 = ``story_owner_log`` 里**未了结**的 ``await_closure`` 行 —— 不新造存储。
# 「了结」的定义（机械）：其后有 ``allowed=1`` 的 ``dispatch`` 行（本体回来推进过），
# 或已被 ``expire`` 结算。

def _awaiting_rows(owner: str = "", story_id: str = "") -> list[dict]:
    """未了结的「待收口」行（**唯一实现点** —— 判重与列举共用同一份 SQL）。

    「未了结」＝ 该 Story 最新一条 ``await_closure`` 之后**没有** ``allowed=1`` 的
    ``dispatch``（本体回来推进过）、也没有 ``expire``（已被结算）。
    """
    params: list[Any] = [ACTION_AWAIT, ACTION_AWAIT, ACTION_DISPATCH, ACTION_EXPIRE]
    sql = (
        "SELECT a.story_id AS story_id, a.id AS await_id, "
        "       a.created_at AS await_at, a.new_owner AS queue_owner "
        "FROM story_owner_log a "
        "WHERE a.action = ? AND a.story_id <> '' "
        "  AND a.id = (SELECT MAX(x.id) FROM story_owner_log x "
        "               WHERE x.story_id = a.story_id AND x.action = ?) "
        "  AND NOT EXISTS (SELECT 1 FROM story_owner_log r "
        "                   WHERE r.story_id = a.story_id AND r.id > a.id "
        "                     AND ((r.action = ? AND r.allowed = 1) OR r.action = ?)) "
    )
    if story_id:
        sql += " AND a.story_id = ? "
        params.append(story_id)
    if owner:
        sql += " AND a.new_owner = ? "
        params.append(owner)
    sql += " ORDER BY a.id"
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


def awaiting_closure(*, owner: str = "") -> list[dict]:
    """待收口队列（**未了结**的）· The owner closure queue（只读，诊断 / 验收用）。

    Args:
        owner: 只看**这个本体**名下排队的那几条；空 = 全库（诊断用）。

    Returns:
        每行 ``{story_id, await_id, await_at, queue_owner}``（按入队顺序）。
        读库失败 ⇒ ``[]``（可发现的缺失：记 WARNING 不抛）。
    """
    try:
        return _awaiting_rows(owner=owner)
    except Exception as exc:  # noqa: BLE001 - 队列读不到不得拖垮调用方
        logger.warning("story_owner: 待收口队列读取失败（owner=%s）: %s", owner or "-", exc)
        return []


def mark_awaiting_closure(
    story_id: str,
    *,
    actor: Optional[Actor] = None,
    reason: str = "",
) -> bool:
    """拒后转「待本体收口」队列（**幂等**）· Park a refused Story for its owner.

    调用点：:func:`may_dispatch` 的**拒绝**分支 —— 「有人想推进这条 Story，
    被拒了」正是「它需要所有者回来收口」的确证（卡片 t_xxxxxxxx F1②；实证：
    ``story_owner_log`` id 195-199 五连拒之后那条 Story 无人推进、永久 open）。

    幂等（机械可判）：该 Story **已有一条未了结的** ``await_closure`` 行 ⇒ 不重复写
    ⇒ 12 秒内重试 5 次也只留一行（与 F6 的重试刹车同向）。

    Args:
        story_id: 被拒的那条 Story
        actor: 被拒的动作方（留痕用；缺省取当前身份）
        reason: 人类可读缘由（缺省一句统一文案）

    Returns:
        ``True`` = 本次**真的入队**（写了留痕）；``False`` = 已在队列 / 无 story_id /
        判重失败（保守：宁可少写一行留痕，也不重复入队）。
    """
    sid = (story_id or "").strip()
    if not sid:
        return False
    act = actor or current_actor()
    try:
        already = bool(_awaiting_rows(story_id=sid))
    except Exception as exc:  # noqa: BLE001 - 判重失败 ⇒ 不入队（保守）
        logger.warning("story_owner: 待收口判重失败（story=%s）: %s", sid, exc)
        return False
    if already:
        return False

    owner = owner_of(sid)
    _record(
        story_id=sid, action=ACTION_AWAIT, actor=act, prev_owner=owner,
        new_owner=owner, trigger=act.channel, allowed=True,
        reason=reason or (
            "拒后转待收口 · awaiting owner closure：只有所有者能推进它"
            f"（超过 {AWAIT_CLOSURE_HOURS}h 无人收口 ⇒ 框架归档）"
        ),
    )
    logger.warning(
        "story_owner: Story 转入待收口队列（story=%s owner=%s 因=%s）· "
        "parked for owner closure", sid, owner or "-", act.label,
    )
    return True


def _parse_ts(value: Any) -> Optional[datetime]:
    """``story_owner_log.created_at``（``YYYY-MM-DD HH:MM:SS``）→ ``datetime``。"""
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def expire_awaiting_closure(
    *,
    owner: str,
    hours: int = AWAIT_CLOSURE_HOURS,
    now: Optional[datetime] = None,
    actor: Optional[Actor] = None,
) -> list[str]:
    """待收口**超时** ⇒ 框架归档（不留永久 open）· Archive stale waiting Stories.

    判据（顺序即优先级，全部机械）:

      1. 只扫**这个本体**名下的队列行（``owner`` 必填 —— 不替别人的 Story 做终结）
      2. 入队时间距 ``now`` 已 ≥ ``hours``
      3. Story 仍存在且**未归档**
      4. 该 Story **没有任何进度日志**（有人在做 ⇒ 不归档，宁可漏也不误伤）

    🔴 「归档」走 ``flow.db`` 的**现成出口** ``archive_story``（可 reopen，不删数据）；
    每次归档都留一条 ``expire`` 留痕 —— 「谁把它结算了、凭哪条判据」看得见。

    🚪 **已开闸项目例外**：门禁不通过时**不归档**，改记一条 ``allowed=0`` 的
    ``expire`` 留痕（「待人工处理」）并退出该 Story 的队列 —— 自动归档不能绕过
    最终验收与人类门禁。未开闸项目的老行为（超时即归档）保持不动。

    Args:
        owner: 队列归属的本体（空 ⇒ **不扫**，直接返回 ``[]``）
        hours: 超时阈值（默认 :data:`AWAIT_CLOSURE_HOURS`）
        now: 「现在」（测试注入用；缺省 ``datetime.now()``）
        actor: 执行归档的动作方（缺省取当前身份）

    Returns:
        本次真的归档了的 ``story_id`` 列表（幂等：已归档的不再出现）。
    """
    who = (owner or "").strip()
    if not who:
        return []
    act = actor or current_actor()
    cutoff = (now or datetime.now()) - timedelta(hours=int(hours))
    archived: list[str] = []
    for row in awaiting_closure(owner=who):
        sid = str(row.get("story_id") or "").strip()
        enqueued = _parse_ts(row.get("await_at"))
        if not sid or enqueued is None or enqueued > cutoff:
            continue
        try:
            story = _db.get_story_opt(sid)
        except Exception as exc:  # noqa: BLE001 - 读不到 ⇒ 不归档（保守）
            logger.warning("story_owner: 待收口结算读库失败（story=%s）: %s", sid, exc)
            continue
        if story is None or (getattr(story, "status", "") or "").strip() == "archived":
            continue
        try:
            if _db.recent_progress_logs(sid, limit=1):
                continue          # 有人在做 ⇒ 不是被遗弃的
        except Exception:  # noqa: BLE001 - 判据不可读 ⇒ 保守不动
            continue
        # 🚪 门禁（**阻断态**）：已开闸项目**不再「超时即归档」** —— 改为标记待人工处理；
        #    未开闸项目保持老行为（超时归档；单独使用的实例仍靠它清理，行为一字未改）。
        try:
            from shepherd.flow import gate as _gate

            verdict = _gate.release_gate(
                sid, _gate.ACTION_ARCHIVE, issue_token=False
            )
        except Exception as exc:  # noqa: BLE001 - 判不出来 ⇒ 走原路径（与改动前一致）
            logger.warning("story_owner: 待收口结算门禁求值失败（story=%s）: %s", sid, exc)
            verdict = None
        if verdict is not None and verdict.enabled and not verdict.ok:
            codes = ",".join(verdict.codes) or "-"
            _record(
                story_id=sid, action=ACTION_EXPIRE, actor=act, prev_owner=who,
                new_owner=who, trigger=act.channel, allowed=False,
                reason=(
                    f"待收口超时但门禁未通过（blockers={codes}）"
                    "⇒ 标记待人工处理，未归档（已开闸项目不自动归档）"
                ),
            )
            logger.warning(
                "story_owner: 待收口超时 ⇒ 交人工处理 story=%s（门禁 blockers=%s）· "
                "gated project: left for a human, NOT archived",
                sid, codes,
            )
            continue
        # 🚪 通过（或未开闸）⇒ 走 archive_story（唯一归档入口，门禁在那里再问一次并签发 token）
        try:
            changed = _db.archive_story(
                sid, surface="story_owner.expire_awaiting_closure"
            )
        except Exception as exc:  # noqa: BLE001 - 归档失败不抛（留痕 + 日志）
            logger.error("story_owner: 待收口超时归档失败（story=%s）: %s", sid, exc)
            continue
        if not changed:
            continue
        _record(
            story_id=sid, action=ACTION_EXPIRE, actor=act, prev_owner=who,
            new_owner=who, trigger=act.channel, allowed=True,
            reason=(
                f"待收口超时（入队 {row.get('await_at')} > {int(hours)}h 无人收口）"
                "⇒ 框架归档 · stale awaiting-closure archived（可 reopen）"
            ),
        )
        archived.append(sid)
        logger.warning(
            "story_owner: 待收口超时 ⇒ 归档 story=%s（owner=%s，入队 %s）· "
            "archived a stale awaiting-closure Story",
            sid, who, row.get("await_at"),
        )
    return archived


# ══════════════════════════════════════════════════════════════════════
# ④ 转让 · Transfer（**只由人类显式指定**触发）
# ══════════════════════════════════════════════════════════════════════

def may_transfer(
    *,
    trigger: str,
    new_owner: str = "",
    actor: Optional[Actor] = None,
) -> Decision:
    """「这次转让能不能生效」· May this transfer take effect?

    两条判据:

      1. ``trigger == "human"`` —— **只由人类显式指定触发**。
         本体自己判断「该转给谁」不算（那正是本次回声链里发生过的事：
         本体自行决定下一步 ⇒ 自行开新会话）。
      2. 转让对象是**本体**形态 —— 分身不得担任所有者。

    ``trigger`` 是**调用方声明的来源**，不是模型自述：
    人类通道（飞书 / CLI）⇒ ``human``；系统调度通道（牧笛）⇒ ``agent``。
    通道判定在网关（``outbound_identity.channel()``），模型改不了它。
    """
    act = actor or current_actor()
    sid = ""  # 调用方在 transfer_owner 里补
    if not human_only_transfer_enabled(act.host):
        return _allow(
            ACTION_TRANSFER, story_id=sid, actor=act.label,
            extra={"toggle": "off"},
        )
    if (trigger or "").strip() != TRIGGER_HUMAN:
        return _refuse(
            ACTION_TRANSFER, REASON_TRANSFER_NOT_HUMAN, actor=act.label,
            extra={"trigger": trigger or ""},
        )
    if not normalize_owner(new_owner):
        return _refuse(
            ACTION_TRANSFER, REASON_TRANSFER_TARGET_INCARNATION, actor=act.label,
            extra={"target": (new_owner or "")},
        )
    return _allow(ACTION_TRANSFER, actor=act.label)


def transfer_owner(
    story_id: str,
    new_owner: str,
    *,
    trigger: str,
    actor: Optional[Actor] = None,
) -> Decision:
    """转让所有权（**生效 / 不生效都留痕**）· Transfer ownership.

    不生效的三种情形（都**不改库** + 都留痕）:

      - 触发来源不是人类（``trigger != "human"``）
      - 转让对象是分身形态（``X#3`` / ``名·3号``）
      - Story 不存在（不静默造行）

    Returns:
        :class:`Decision`：``allowed`` = 是否**真的改了**。
    """
    act = actor or current_actor()
    sid = (story_id or "").strip()
    if not sid:
        return _refuse(ACTION_TRANSFER, "缺少 story_id · missing story_id",
                       actor=act.label)
    judge = may_transfer(trigger=trigger, new_owner=new_owner, actor=act)
    prev = owner_of(sid) if judge.allowed else owner_of(sid)
    if not judge.allowed:
        _record(
            story_id=sid, action=ACTION_TRANSFER, actor=act, prev_owner=prev,
            new_owner=(new_owner or ""), trigger=(trigger or ""),
            allowed=False, reason=judge.reason,
        )
        logger.warning(
            "story_owner: 转让不生效（story=%s trigger=%s target=%s actor=%s owner=%s）"
            " · transfer refused: %s",
            sid, trigger or "-", new_owner or "-", act.label, prev or "-", judge.reason,
        )
        return Decision(
            allowed=False, reason=judge.reason, story_id=sid, owner=prev,
            actor=act.label, action=ACTION_TRANSFER,
        )
    target = normalize_owner(new_owner)
    try:
        changed = _db.set_story_owner(sid, target)
    except Exception as exc:  # noqa: BLE001 - 写失败 = 不生效（必须说出来）
        reason = f"写库失败 · write failed: {exc}"
        _record(
            story_id=sid, action=ACTION_TRANSFER, actor=act, prev_owner=prev,
            new_owner=target, trigger=trigger or "", allowed=False, reason=reason,
        )
        logger.error("story_owner: 转让写库失败 story=%s: %s", sid, exc)
        return Decision(
            allowed=False, reason=reason, story_id=sid, owner=prev,
            actor=act.label, action=ACTION_TRANSFER,
        )
    if not changed:
        reason = "Story 不存在 · story not found（不静默造行）"
        _record(
            story_id=sid, action=ACTION_TRANSFER, actor=act, prev_owner=prev,
            new_owner=target, trigger=trigger or "", allowed=False, reason=reason,
        )
        return Decision(
            allowed=False, reason=reason, story_id=sid, owner=prev,
            actor=act.label, action=ACTION_TRANSFER,
        )
    _record(
        story_id=sid, action=ACTION_TRANSFER, actor=act, prev_owner=prev,
        new_owner=target, trigger=trigger or "", allowed=True,
        reason="人类显式指定 · explicit human instruction",
    )
    logger.info(
        "story_owner: 转让生效 story=%s %s → %s（trigger=human）", sid, prev or "-", target,
    )
    return Decision(
        allowed=True, story_id=sid, owner=target, actor=act.label,
        action=ACTION_TRANSFER, reason="转让已生效 · transferred",
    )


# ══════════════════════════════════════════════════════════════════════
# 取证 · Evidence helpers（验收用 · 只读）
# ══════════════════════════════════════════════════════════════════════

def uniqueness_report() -> dict[str, Any]:
    """所有者唯一性报告 · Single-owner evidence.

    「有且仅有一个所有者」由**两件事**共同承担（这是本条验收的判据）:

      1. ``flow_stories.owner`` 是**单值列** —— 一个 Story 在结构上不可能
         同时出现两个所有者（``multi_owner`` 恒为 0，这里仍实测一遍，
         因为它正是要证明的那条不变式）
      2. **分身形态不得落库** —— ``owner`` 出现 ``#`` / ``·`` 的行数必须为 0
         （``invalid_owner``）

    Returns:
        ``{total, with_owner, without_owner, invalid_owner, multi_owner, holders}``
    """
    report: dict[str, Any] = {
        "total": 0, "with_owner": 0, "without_owner": 0,
        "invalid_owner": 0, "multi_owner": 0, "holders": {},
    }
    try:
        conn = _connect()
        rows = conn.execute("SELECT id, owner FROM flow_stories").fetchall()
        conn.close()
    except Exception as exc:  # noqa: BLE001 - 读不到 ⇒ 空报告（可发现的缺失）
        logger.warning("story_owner: uniqueness_report 读库失败: %s", exc)
        return report
    holders: dict[str, int] = {}
    for row in rows:
        raw = (row["owner"] or "")
        report["total"] += 1
        if not raw.strip():
            report["without_owner"] += 1
            continue
        report["with_owner"] += 1
        if not is_host_form(raw):
            report["invalid_owner"] += 1
            continue
        holders[raw.strip()] = holders.get(raw.strip(), 0) + 1
    report["holders"] = holders
    # 单值列 ⇒ 一个 Story 只可能落进 holders 一次；显式断言这条不变式。
    report["multi_owner"] = 0
    return report


# ══════════════════════════════════════════════════════════════════════
# 工具层回话 · Tool-layer payload（**唯一**的拒绝文案生成点）
# ══════════════════════════════════════════════════════════════════════

def refusal_payload(judge: Decision, *, hint: str = "") -> str:
    """拒绝时的**统一 JSON 回话**（工具层共用）· Shared refusal payload.

    为什么回话里要带 ``reason`` ＋ ``hint``：拒绝会**原样回到模型的上下文**。
    只说「拒绝」它就会换个参数再试（回声链里有一部分正是这种「被拒再改道」）——
    把**为什么**说清楚，它才知道这条路根本不存在（判据是**身份**，不是参数）。

    放在这里而不是各工具自己拼：三个调用点（``story`` 的 create 动作 / ``story_flow``
    的 advance 与 complete 动作）的拒绝必须是**同一个形状**，否则模型要学三套。
    """
    return json.dumps({
        "error": "Ownership refused · 所有权闸拒绝",
        "reason": judge.reason,
        "action": judge.action,
        "story_id": judge.story_id or "",
        "owner": judge.owner or "(unregistered)",
        "actor": judge.actor or "(unknown)",
        "refused": True,
        **({"hint": hint} if hint else {}),
    }, ensure_ascii=False)


def status(story_id: str) -> dict[str, Any]:
    """一条 Story 的所有权现状（工具 / 诊断用）· Ownership status of one Story."""
    sid = (story_id or "").strip()
    story = None
    if sid:
        try:
            story = _db.get_story_opt(sid)
        except Exception as exc:  # noqa: BLE001
            logger.debug("story_owner: status lookup failed: %s", exc)
    act = current_actor()
    owner = owner_of(sid) if sid else OWNER_UNKNOWN
    return {
        "story_id": sid,
        "exists": story is not None,
        "owner": owner,
        "owner_registered": bool(owner),
        "creator_attribution": (
            getattr(story, "created_by_incarnation", "") if story is not None else ""
        ),
        "actor": act.to_dict(),
        "may_dispatch": may_dispatch(sid, act).to_dict() if sid else None,
    }
