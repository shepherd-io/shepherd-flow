"""唤醒原语 —— 具现模块的**唯一产生途径**（唯一入口）· The wake primitive.

依据 · Design:
  ``设计文档「具现线程模型」``
  —— §一「🔑 关键校正：**定时器不自己造执行现场**」+ §五 1 / 2（实现影响）
  ``设计文档「具现线程模型」`` §三 **D1**
  术语以 ``设计文档「具现术语表」`` 为准（**具现**，不写「具象」）

本模块回答一个问题：**一个具现是怎么产生的**（术语表 §6）:

    > **唤醒** —— 具现模块的**唯一产生途径**。
    > 「唤醒一个具现」= 分配执行现场 + 号数 + 初始绑定。
    > **⇒ 没有唤醒源，就没有具现。**

── 为什么必须有这个入口（D1 要修的越权）· Why ──────────────────────────

  修前（``cron/executor.py``）::

      session_id = "cron:<job id>"     # ❌ 定时器自己造了执行现场

  两条后果：

    ① **粒度错位** —— 同一个 job 每次跑都用同一个 id ⇒ 不是「**一次唤醒一个具现**」，
       而是「一个 job 固定一个 id」（同一个 job 的每一次执行都顶着同一个身份）
    ② **完全在具现模块视野之外** —— 那次执行**无号数、无额度、无归属、不入队**
       ⇒ 治理层看得见人类会话，看不见定时执行（**被静默地放在管理范围之外**）

  修后（本模块）::

      定时器 → 具现模块.唤醒(waker=cron, source=<job id>, story_id=…, payload=…)
             → 一次性具现（**现场 id 与号数都由这里生成**）

  🔴 所以**调用方不需要、也不该知道现场 id 长什么样**（v1.6 §一原话）——
     :func:`wake` **不接受调用方传入的 ``session_id``**：那正是要被消灭的越权。

── 职责边界（只做四件事）· Scope ────────────────────────────────────

  ① **生成现场 id** —— 本次唤醒专属、**永不复用**（:func:`new_scene_id`）
  ② **登记一次性具现** —— 转调 C4 接线层 :func:`avatar_lifecycle.on_session_start`
     （号数 / 归属 / 额度 / 队列**全部是 C1/C2/C3 现成逻辑**，本模块一行都不重写）
  ③ **交付** —— :func:`deliver`：唤醒段结束（**失败也是交付**，术语表 §9）→
     结束该现场的分身并**释放号数额度**（只释放不结束 = 额度永久泄漏 = 静默停摆）
  ④ **归档**（D4）—— 交付时，**一次性 Story** 随之归档（在 :func:`deliver` 内）：
     判据 = 「创建归属 × 是否循环 Story」，实现在 ``flow/db.py::auto_archive_reason``（唯一决策点），
     执行调**现成** ``flow.db.archive_story``（**不重造**，v1.9 §一）。
     **人类创建 / 循环 Story（``singleton`` / ``window``）不触发**；判不出来则不动（保守）。

  ⚠️ 不做：不改 C1/C2/C3/C4 的内部逻辑；不碰审批挂起路径（``core/loop.py``）。

── 归档：交付是它的**必然触发点**（D4）· Archive ─────────────────────

  ``v1.3 §四 理由 4``：归档原本挂在「人显式归档」上 ⇒ 无人做 ⇒ 永久粘着。
  修法不是换一个时点，而是**把归档接回因果链**：

  > **一次唤醒 → 交付结束** —— 这是唤醒模型的**必然终点**，不是「恰好会发生的事」。

  ⇒ 所以触发点就在这里（:func:`deliver`），**一次交付 = 一次归档判定**：

    - **一次性 Story**（具现创建 / ``per_run`` 定时创建）→ 归档
    - **循环 Story**（``singleton`` / ``window``）→ **不归档**（它要复用，365 天一条）
    - **人类创建** → **不归档**（人类侧仍显式归档，``v1.3 §二`` 两条通道不交叉）
    - **判不出来**（未登记 / 无绑定记录 / 读库失败）→ **不归档**（保守：误归档更贵）

  🔴 归档的**执行者**是框架，不是那个具现（``v1.3 §五``）——
     读的是 Story 上的**归属记录**，**不去找创建者**（它可能早已消失）。
  🔴 归档**永不抛异常** —— 它是收尾；收尾出错不得让业务失败再变形一次
     （与 :func:`deliver` 同一条纪律）。

── 唤醒源（封闭取值）· Wakers ──────────────────────────────────────

  术语表 §7：取值 ``thread | cron | delegation | flute``；
  **人类通道不在其中** —— 唤醒模型是「系统自我调度」框架，人类不接受被调度。
  传未知唤醒源 → ``ValueError``（**fail loudly**：这一个字段是审计骨架的第一段，
  写错了「唤醒源树」就断了）。

── 容易搞错的一处：推迟 / 关闭时，现场 id 仍然生成 · Fail-soft ──────

  额度满（``deferred``）或治理关闭（``disabled``）时**仍然返回一个全新的现场 id**，
  只是**没有号数**。理由：

  > 「**丢任务**」比「**超限**」更重的病（C3 / C4 已有的判断）。
  > 定时到点**必须跑** —— 若因为额度满就拿不到现场 id，定时执行会**静默不跑**，
  > 而那是最坏的一类失败。

  关闭（``flow.avatar.enabled=false``）的语义不变：**不写表 / 不分配号数 /
  不占额度 / 不发信号** —— 现场 id 只是**本次运行的标识**，不是治理数据。

── 可复现原则（术语表 §13）· Reproducible wake ─────────────────────

  > 一次性具现的环境，**每次由确定的输入构造，不含继承状态**。

  它在代码上的样子：每次唤醒都是**新现场 id + 新号数**，输入只来自
  :func:`wake` 的 ``payload``（唤醒源提供的载荷），**不从上一个现场继承任何东西**
  （定时路径另见 ``cron/executor.py``：不传 ``session_history``）。
  ``payload`` 的**指纹**（:func:`_payload_fingerprint`）会写进唤醒日志 ——
  两次运行「输入是否一致」因此可被事后核对，不必靠记忆。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from . import avatar as _avatar
from . import avatar_lifecycle as _lifecycle
from . import db as _flow_db

logger = logging.getLogger(__name__)

__all__ = [
    "WAKER_THREAD",
    "WAKER_CRON",
    "WAKER_DELEGATION",
    "WAKER_FLUTE",
    "VALID_WAKERS",
    "SCENE_ID_SEP",
    "END_REASON_FINISHED",
    "END_REASON_FAILED",
    "WakeResult",
    "new_scene_id",
    "wake",
    "deliver",
]


# ── 唤醒源 · Wakers（术语表 §7：封闭取值，人类通道不在其中）──────────

WAKER_THREAD = "thread"            # 脉络（Story）驱动 —— 循环 Story 的一轮
WAKER_CRON = "cron"                # 定时器模块（D1 的接入方）
WAKER_DELEGATION = "delegation"    # 智能体工具委派
WAKER_FLUTE = "flute"              # 跨体系协作（flute conversation）

VALID_WAKERS: tuple[str, ...] = (
    WAKER_THREAD,
    WAKER_CRON,
    WAKER_DELEGATION,
    WAKER_FLUTE,
)

#: 现场 id 形态 ``<唤醒源>:<uuid4>`` —— 唤醒源写在最前，
#: 使「谁唤醒的」在**任一审计日志**里一眼可见（唤醒源树 = 溯源链 = 审计骨架，§12）。
SCENE_ID_SEP = ":"

# 交付原因：**复用 C4 词汇**（不另起一套）
END_REASON_FINISHED = _lifecycle.END_REASON_FINISHED   # 正常完成
END_REASON_FAILED = _lifecycle.END_REASON_FAILED       # 失败交付（失败也是交付）


# ── 工具 · Helpers ───────────────────────────────────────────────────

def _now() -> str:
    """本地时间字符串（与 ``avatar._now`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize_waker(waker: str) -> str:
    """校验并归一唤醒源 · Validate the waker.

    Raises:
        ValueError: 未知唤醒源 —— **不猜、不回退成默认值**：
            这个字段写错的后果是审计链断在第一段，静默回退会让断点查不出来。
    """
    value = (waker or "").strip().lower()
    if value not in VALID_WAKERS:
        raise ValueError(f"unknown waker: {waker!r} (valid: {VALID_WAKERS})")
    return value


def _payload_fingerprint(payload: Mapping[str, Any] | None) -> str:
    """``payload`` 的**指纹**（不落内容，只留可核对的短串）· Payload fingerprint.

    用途：唤醒日志里带上它 —— 两次运行「**输入是否一致**」于是可事后核对
    （可复现原则 §13：可复现 ≠ 可读；但**不可复现必先看得出来**）。

    取 sha256 前 12 位十六进制；序列化失败（含不可序列化对象）→ ``"unserializable"``
    （**不抛异常**：留痕失败不该阻断唤醒）。
    """
    if not payload:
        return "-"
    try:
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 指纹只是留痕，不是通路
        return "unserializable"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


# ── 现场 id · Scene id ───────────────────────────────────────────────

def new_scene_id(waker: str) -> str:
    """生成**本次唤醒专属**的现场 id · Mint a scene id for one wake.

    形态 ``<唤醒源>:<uuid4>`` —— **唯一 · 永不复用**。

    🔴 为什么不能是 ``cron:<job id>``：那是「**一个 job 固定一个 id**」，
       粒度错位 —— 一个 job 会跑很多次，每一次都是**新的一次唤醒、一个新的具现**
       （术语表 §8：号数跟着**唤醒段**走，不跟着「会话」走）。

    Args:
        waker: 唤醒源（见 :data:`VALID_WAKERS`）

    Raises:
        ValueError: 未知唤醒源
    """
    return f"{_normalize_waker(waker)}{SCENE_ID_SEP}{uuid.uuid4()}"


# ── 返回结构 · Result ────────────────────────────────────────────────

@dataclass
class WakeResult:
    """一次唤醒的结果 · Result of one wake —— 「现场 id + 号数 + 初始绑定」.

    字段即设计原文的三件事：

    - **现场 id** —— ``session_id``（具现 = ``sessions.id`` 口径，C1 沿用）
    - **号数** —— ``number``（0 = **没有具现**：推迟 / 关闭 / 缺身份）
    - **初始绑定** —— ``agent``（本体）+ ``story_id``（脉络）+ ``scope`` / ``flute_conv_id``
      （跨体系字段，沿用 016 词汇）

    ``outcome`` 取 C4 现成词汇（``applied`` / ``deferred`` / ``disabled`` /
    ``skipped`` / ``error``）—— **不另起一套枚举**。
    """

    session_id: str                     # 现场 id（本次唤醒专属 · 永不复用）
    waker: str                          # 唤醒源 · 谁唤醒的
    agent: str = ""                     # 本体 agent（号数按本体分配）
    source: str = ""                    # 唤醒来源的具体标识（cron job id / 委托任务 id …）
    story_id: str = ""                  # 脉络 · Story（初始绑定之一）
    scope: str = _avatar.SCOPE_INTERNAL  # internal | flute
    flute_conv_id: str = ""             # 跨体系协作时的 flute conversation id
    outcome: str = ""                   # applied | deferred | disabled | skipped | error
    number: int = 0                     # 号数（0 = 没有具现出来）
    payload: dict[str, Any] = field(default_factory=dict)   # 唤醒源提供的载荷
    incarnation: Any = None             # AvatarIncarnation（applied 时有值）
    decision: Any = None                # C2 QuotaDecision（推迟时带完整载荷与告警留痕）
    queued: Any = None                  # C3 持久队列项（deferred 时任务在库里活着）
    note: str = ""
    woken_at: str = ""                  # 唤醒时刻（本地时间）

    @property
    def incarnated(self) -> bool:
        """是否**真的具现出来了**（判据 = 号数）· Did an incarnation come into being?

        只有 ``applied`` 有号数 —— 推迟 / 关闭时**现场存在但没有具现**（见模块注释）。
        """
        return self.number > 0

    def to_dict(self) -> dict[str, Any]:
        """序列化（审计 / 只读展示 / 调试）· Serialize for audit & read-only display."""
        return {
            "session_id": self.session_id,
            "waker": self.waker,
            "source": self.source,
            "agent": self.agent,
            "story_id": self.story_id,
            "scope": self.scope,
            "flute_conv_id": self.flute_conv_id,
            "outcome": self.outcome,
            "number": self.number,
            "queue_id": getattr(self.queued, "id", 0) or 0,
            "incarnated": self.incarnated,
            "note": self.note,
            "woken_at": self.woken_at,
        }


# ══════════════════════════════════════════════════════════════════════
# 唤醒 · wake —— 具现模块的唯一入口
# ══════════════════════════════════════════════════════════════════════

def wake(
    waker: str,
    source: str = "",
    *,
    agent: str,
    story_id: str = "",
    payload: Mapping[str, Any] | None = None,
    scope: str = _avatar.SCOPE_INTERNAL,
    flute_conv_id: str = "",
    limits: Any = None,
    emit: bool = True,
) -> WakeResult:
    """唤醒一个**一次性具现** · Wake a one-shot incarnation（唯一入口）.

    由本函数生成：**现场 id + 号数 + 初始绑定**。调用方只管说清「谁唤醒的 / 为了哪件事」。

    签名对应设计原文 ``wake(waker, 来源, story_id, payload)`` —— ``story_id`` /
    ``payload`` 以**关键字**传入：位置参数会把「唤醒来源」与「脉络」摆在一起，
    这两个东西在多唤醒源场景下最容易写颠倒，而它们的后果完全不同
    （前者只进审计，后者是**初始绑定**）。

    行为（与 C4 的判定语义**完全一致**，本函数只做搬运 + 生成 id）:

      - 未超限 → ``applied``：**新现场 id + 新号数**，归属落库（可按 ``session_id`` 反查）
      - 超限   → ``deferred``：**不启动**（无号数）+ 任务落**持久队列**（延后但**不丢**）
      - 已关闭 → ``disabled``：不登记（等于接线前），但**现场 id 照给**
      - 缺身份 → ``skipped``：无法归属号数（记日志，**不静默**）

    🔴 **永不抛异常**（除 ``waker`` 非法这一种**编程错误**）：
       治理层失败不得变成业务中断 —— 定时任务该跑还是要跑。

    Args:
        waker: 唤醒源 · ``thread`` | ``cron`` | ``delegation`` | ``flute``
        source: 唤醒来源的具体标识（cron 传 job id；委托传任务 id；本字段**只用于审计**，
            它**不参与**现场 id 的生成 —— id 不绑定任何一次具体来源，避免「一个 job 固定一个 id」）
        agent: 本体 agent（profile id）· **号数按本体分配**
        story_id: 脉络 · Story（初始绑定之一；循环 Story 由多个具现轮流承载）
        payload: 唤醒源提供的**载荷**（job 定义 / story_context / 交接物标记 …）——
            它是一次性具现的**确定输入**（可复现原则 §13）。本模块只留指纹，不改内容。
        scope: ``internal`` | ``flute``（沿用 016 口径）
        flute_conv_id: 跨体系协作时的 flute conversation id
        limits: C2 额度上限（缺省 = C2 现读配置；测试注入用）
        emit: 是否写告警信号（测试可关）

    Returns:
        :class:`WakeResult` —— ``session_id`` **必定非空**（缺身份也有现场 id）。
    """
    waker = _normalize_waker(waker)
    agent = (agent or "").strip()
    story_id = (story_id or "").strip()
    source = (source or "").strip()
    payload_dict = dict(payload or {})

    # 🔑 现场 id 在这里生成 —— 唯一入口的意义就在这一行：
    #    调用方（定时器 / 委托 / 跨体系）**没有机会**、也**不需要**自己造现场。
    session_id = new_scene_id(waker)

    started = None
    try:
        started = _lifecycle.on_session_start(
            session_id,
            agent,
            story_id=story_id,
            scope=scope,
            flute_conv_id=flute_conv_id or "",
            limits=limits,
            emit=emit,
        )
    except Exception as exc:  # noqa: BLE001
        # ``on_session_start`` 的契约就是「永不抛」；这里是第二道保险：
        # 万一破了契约，唤醒**仍然返回可用现场**（定时任务照跑），但**绝不静默**。
        logger.error(
            "唤醒：登记失败但现场已生成 · wake: registration failed, scene still usable "
            "(waker=%s source=%s agent=%s scene=%s): %s",
            waker, source or "-", agent or "-", session_id, exc,
        )

    result = WakeResult(
        session_id=session_id,
        waker=waker,
        agent=agent,
        source=source,
        story_id=story_id,
        scope=scope,
        flute_conv_id=flute_conv_id or "",
        outcome=getattr(started, "outcome", _lifecycle.START_ERROR),
        number=int(getattr(getattr(started, "incarnation", None), "number", 0) or 0),
        payload=payload_dict,
        incarnation=getattr(started, "incarnation", None),
        decision=getattr(started, "decision", None),
        queued=getattr(started, "queued", None),
        note=str(getattr(started, "note", "") or ""),
        woken_at=_now(),
    )
    logger.info(
        "唤醒 · wake: waker=%s source=%s agent=%s scene=%s number=%s story=%s "
        "outcome=%s payload=%s（可复现：输入指纹固定，现场与号数每次全新）",
        result.waker, result.source or "-", result.agent or "-", result.session_id,
        result.number or "-", result.story_id or "-", result.outcome,
        _payload_fingerprint(payload_dict),
    )
    return result


# ══════════════════════════════════════════════════════════════════════
# 归档 · Auto-archive —— 「一次性 Story 交付后归档」（D4）
# ══════════════════════════════════════════════════════════════════════

def _story_is_recurring(story_id: str) -> bool | None:
    """这条 Story 是不是**循环 Story**（``singleton`` / ``window``）· Probe.

    判定的唯一读点在 ``cron.story_carrier``（绑定模式是那里的概念）——
    **惰性导入**：避免 ``flow`` → ``cron`` 的模块级依赖（同 ``flow/delivery.py`` 既有做法）。

    Returns:
        ``True`` / ``False`` / ``None``（判不出来 —— 无绑定记录或读库失败）。
    🔴 **不抛异常**：判据不可读 ⇒ 返回 ``None`` ⇒ 调用方保守不动，但**留痕**（不静默）。
    """
    sid = (story_id or "").strip()
    if not sid:
        return None
    try:
        from ..cron import story_carrier

        return story_carrier.is_recurring_story(sid)
    except Exception as exc:  # noqa: BLE001 - 判据读不到不得阻断交付
        logger.warning(
            "归档判据不可读（story=%s）→ 按「判不出来」处理（不归档）· "
            "story-mode probe failed, staying conservative: %s", sid, exc,
        )
        return None


def _auto_archive_delivered_story(story_id: str) -> str:
    """交付后归档「一次性 Story」—— **接线的唯一落点** · Auto-archive after delivery.

    决策与执行都在 ``flow/db.py``（``auto_archive_reason`` / ``auto_archive_delivered_story``）；
    本函数只负责把「这条 Story 是不是循环的」这一个输入补齐。

    Returns:
        归档原因（``""`` = 未归档）。
    🔴 **永不抛异常** —— 归档是**收尾**：收尾出错不得让业务失败再变形一次。
    """
    sid = (story_id or "").strip()
    if not sid:
        return ""
    try:
        return _flow_db.auto_archive_delivered_story(sid, recurring=_story_is_recurring(sid))
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "归档失败（story=%s）：唤醒已交付但 Story 未归档 → 需人工介入 · "
            "auto-archive failed: %s", sid, exc,
        )
        return ""


# ══════════════════════════════════════════════════════════════════════
# 交付 · deliver —— 唤醒段结束（**失败也是交付**）
# ══════════════════════════════════════════════════════════════════════

def deliver(
    awakening: WakeResult | str,
    *,
    failed: bool = False,
    mode: str = "",
    reason: str = "",
    note: str = "",
    promote: bool = True,
    emit: bool = True,
) -> list[Any]:
    """交付一次唤醒（= 唤醒段结束）· Deliver one wake — the wake segment ends.

    术语表 §9：**交付 = 唤醒源那件事了结**；⚠️ **交付 ≠ 成功** ——
    **失败也是交付**（否则失败的唤醒永不结束 = 静默停摆）。

    因此本函数是 :func:`wake` 的**必配另一半**：

      - 只唤醒不交付 ⇒ 号数/额度**永久被占** ⇒ 具现系统**静默停摆**
        （正是这一整轮在修的病；C4 ``_end_one`` 的兜底理由与此同源）
      - 结束动作全部复用 C3 ``end_incarnation``（**结束 + 立即拉起队列头**，
        「排了队却永远不执行」比直接拒绝更糟）

    并在**同一次交付**里做归档判定（D4 · ``v1.3 §四 理由 4``）——
    「一次唤醒 → 交付结束」是唤醒模型的**必然终点**，归档因此有了必然触发点：

      - **一次性 Story**（具现创建 / ``per_run``）→ 归档
      - **循环 Story**（``singleton`` / ``window``）｜**人类创建**｜判不出来 → **不归档**

    两条路径（都是现成接口，**不新造**）:

      - ``failed=True`` → C4 :func:`avatar_lifecycle.on_session_failed`
        （``release`` + ``reason='failed'``）：异常结束的具现**不会回来接着做**，
        因此**不占挂起上限**（否则挂起池会被崩溃残留灌满 —— C4 的硬边界）
      - 否则 → C4 :func:`avatar_lifecycle.on_session_end`；``mode`` 留空即由 C4
        **自动判定**（该脉络上有未决 B 类审批 → **挂起**：让出活跃额度、改占挂起上限）

    Args:
        awakening: :class:`WakeResult`（或直接给现场 id 字符串）
        failed: 本次交付是否**失败交付**（异常结束）—— **优先于** ``mode``
        mode: ``release`` | ``suspend``；空 = 由 C4 自动判定
        reason: 交付原因（空 = 由 C4 按 mode 取默认）
        note: 人类可读缘由（进日志 / 信号）
        promote: 是否拉起队列头（**默认 True = 活性规则**）
        emit: 是否写信号（挂起告警 / 提升 knock）

    Returns:
        被结束的具现的 C3 ``EndOutcome`` 列表（无记录 → 空列表）。**永不抛异常。**
    """
    session_id = awakening if isinstance(awakening, str) else getattr(awakening, "session_id", "")
    session_id = (session_id or "").strip()
    if not session_id:
        logger.warning(
            "交付缺现场 id · deliver without scene id (awakening=%r) → 无法收尾，需人工介入",
            awakening,
        )
        return []

    agent = getattr(awakening, "agent", "") or ""
    story_id = getattr(awakening, "story_id", "") or ""

    ended: list[Any] = []
    try:
        if failed:
            ended = _lifecycle.on_session_failed(
                session_id, agent=agent, story_id=story_id,
                error=note or reason, limits=None, emit=emit,
            )
        else:
            ended = _lifecycle.on_session_end(
                session_id, agent=agent, story_id=story_id,
                mode=mode, reason=reason, note=note, promote=promote, emit=emit,
            )
    except Exception as exc:  # noqa: BLE001 - 交付层失败不得抛出（否则业务失败 + 额度仍在）
        logger.error(
            "交付失败 · deliver failed (scene=%s failed=%s): %s — 额度可能未释放",
            session_id, failed, exc,
        )
        # ⚠️ 此处**不 return**：交付**已经发生**（失败也是交付，术语表 §9）——
        #    Story 的了结不因收尾动作出错而搁置，否则又是「没人归档」那一个病。
        ended = []

    # ── 归档（D4）：交付即判定「这条 Story 是否随本次交付了结」──────────
    # 永不抛；判据与执行见 flow/db.py，本模块只补齐「是否循环 Story」这一个输入。
    archived = _auto_archive_delivered_story(story_id)

    logger.info(
        "交付 · deliver: scene=%s waker=%s failed=%s ended=%s mode=%s reason=%s "
        "story=%s archived=%s",
        session_id,
        getattr(awakening, "waker", "-") or "-",
        failed,
        len(ended or []),
        mode or ("release(failed)" if failed else "auto"),
        reason or "auto",
        story_id or "-",
        archived or "-",
    )
    return list(ended or [])
