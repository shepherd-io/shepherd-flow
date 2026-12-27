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

── 唤醒源树上限（D6）· Wake tree ───────────────────────────────────

  「每个具现都有唯一的唤醒源 ⇒ **唤醒源构成一棵树** = 溯源链 = 审计骨架」
  （v1.4 §四）。**没有上限就会被滥用**（无限委派 / 无限嵌套）—— 因此这张卡在
  **本入口上加约束**（不重造入口）：**深度 / 宽度 / 轮次** 三个维度，可配置，
  **超限 = 明确拒绝 + 可查**（与「超限排队不丢」的额度语义**不同**，别混）。

  实现在 :mod:`shepherd.flow.avatar_wake_tree`（树这件事有单一归属）；
  本模块只在入口处：**准入 → 生成现场 → 登记节点 → 产生具现**。

  🔴 拒绝时**连现场 id 都不给**（``outcome=refused``）：给了现场就等于给了
     「照跑不误」的机会，而拒绝必须是真的拒绝。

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
from . import avatar_wake_tree as _tree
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
    # 唤醒源树（D6）—— 常量与只读查询**再导出**，调用方不必知道内部分了模块
    "OUTCOME_REFUSED",
    "REFUSE_TREE_DEPTH",
    "REFUSE_TREE_WIDTH",
    "REFUSE_TREE_ROUNDS",
    "WakeTreeLimits",
    "WakeRefusal",
    "DEFAULT_WAKE_TREE_LIMITS",
    "load_wake_tree_limits",
    "tree_metrics",
    "list_tree",
    "wake_chain",
    "list_refusals",
    "WakeResult",
    "new_scene_id",
    "wake",
    "deliver",
]

# 唤醒源树（D6）：本模块只用它的判定/留证/读数，实现在 ``avatar_wake_tree.py``
# （G6 = 唤醒源树的读/写/判定；G1 = 唤醒原语。分开是为了让「树」这件事有单一归属）。
OUTCOME_REFUSED = _tree.OUTCOME_REFUSED
REFUSE_TREE_DEPTH = _tree.REFUSE_TREE_DEPTH
REFUSE_TREE_WIDTH = _tree.REFUSE_TREE_WIDTH
REFUSE_TREE_ROUNDS = _tree.REFUSE_TREE_ROUNDS
WakeTreeLimits = _tree.WakeTreeLimits
WakeRefusal = _tree.WakeRefusal
DEFAULT_WAKE_TREE_LIMITS = _tree.DEFAULT_WAKE_TREE_LIMITS
load_wake_tree_limits = _tree.load_wake_tree_limits
tree_metrics = _tree.tree_metrics
list_tree = _tree.list_tree
wake_chain = _tree.wake_chain
list_refusals = _tree.list_refusals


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


# ── 唤醒源树的治理开关 · Tree governance toggle ───────────────────────

def _tree_governance_on(agent: str) -> bool:
    """唤醒源树治理是否生效（**从属于**具现治理总开关）· Is tree governance on?

    D6 的树治理是 ``flow.avatar.enabled`` 的一部分：「**关闭 = 完全回到接线前**」
    的语义包含树 —— 关闭时**不判定、不登记、不拒绝**（与接线前逐字一致）。

    ⚠️ 开关读不到 → **按默认（开）继续** + ERROR：直接复用 C4
       :func:`avatar_lifecycle.read_toggle` 的纪律（配置读不到 ≠ 显式关闭；
       否则一个无关的 YAML 笔误就会**静默停掉**树治理）。
    """
    return bool(_lifecycle.read_toggle(agent))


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

    - **现场 id** —— ``session_id``（**唤醒现场**，``<唤醒源>:<uuid>``；不是 runtime
      会话表 ``sessions.id``）
    - **真实 runtime 会话 id** —— ``gateway_session_id``（``sessions.id``；只在调用方
      已知时写入，未知为空串 = 不猜）
    - **号数** —— ``number``（0 = **没有具现**：推迟 / 关闭 / 缺身份）
    - **初始绑定** —— ``agent``（本体）+ ``story_id``（脉络）+ ``scope`` / ``flute_conv_id``
      （跨体系字段，沿用 016 词汇）

    ``outcome`` 取 C4 现成词汇（``applied`` / ``deferred`` / ``disabled`` /
    ``skipped`` / ``error``）—— **不另起一套枚举**；外加 D6 的 ``refused``：

    - ``refused`` —— **唤醒源树超限**：明确拒绝（**连现场 id 都不给**），
      原因与实测值在 ``refusal`` 里，拒绝记录已落库（``list_refusals()`` 可查）。
      🔴 调用方**必须**据此放弃这次唤醒（不要拿空 ``session_id`` 去跑业务）。
    """

    session_id: str                     # 现场 id（本次唤醒专属 · 永不复用）
    waker: str                          # 唤醒源 · 谁唤醒的
    gateway_session_id: str = ""        # 真实 runtime 会话 id（sessions.id；空串 = 未知）
    agent: str = ""                     # 本体 agent（号数按本体分配）
    source: str = ""                    # 唤醒来源的具体标识（cron job id / 委托任务 id …）
    story_id: str = ""                  # 脉络 · Story（初始绑定之一）
    scope: str = _avatar.SCOPE_INTERNAL  # internal | flute
    flute_conv_id: str = ""             # 跨体系协作时的 flute conversation id
    outcome: str = ""                   # applied | deferred | disabled | skipped | error | refused
    number: int = 0                     # 号数（0 = 没有具现出来）
    payload: dict[str, Any] = field(default_factory=dict)   # 唤醒源提供的载荷
    incarnation: Any = None             # AvatarIncarnation（applied 时有值）
    decision: Any = None                # C2 QuotaDecision（推迟时带完整载荷与告警留痕）
    queued: Any = None                  # C3 持久队列项（deferred 时任务在库里活着）
    parent_scene_id: str = ""           # 唤醒源树（D6）：唤醒它的**具现现场**（空 = 树根）
    refusal: Any = None                 # WakeRefusal（树超限时带原因 / 实测 / 上限）
    note: str = ""
    woken_at: str = ""                  # 唤醒时刻（本地时间）

    @property
    def incarnated(self) -> bool:
        """是否**真的具现出来了**（判据 = 号数）· Did an incarnation come into being?

        只有 ``applied`` 有号数 —— 推迟 / 关闭时**现场存在但没有具现**（见模块注释）；
        **被拒绝时连现场都没有**（``refused`` ⇒ ``session_id == ""``）。
        """
        return self.number > 0

    @property
    def refused(self) -> bool:
        """是否因**唤醒源树超限**被明确拒绝（D6）· Refused by tree limits?

        🔴 这是「**不要跑**」的信号（不是「等一会儿再跑」，那是 ``deferred``）——
           拒绝 = 结构越界，再多资源也不该做。
        """
        return self.outcome == OUTCOME_REFUSED

    def to_dict(self) -> dict[str, Any]:
        """序列化（审计 / 只读展示 / 调试）· Serialize for audit & read-only display."""
        return {
            "session_id": self.session_id,
            "gateway_session_id": self.gateway_session_id,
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
            "parent_scene_id": self.parent_scene_id,
            "refused": self.refused,
            "refusal": self.refusal.to_dict() if self.refusal else None,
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
    gateway_session_id: str = "",
    parent_scene_id: str = "",
    limits: Any = None,
    tree_limits: WakeTreeLimits | None = None,
    emit: bool = True,
) -> WakeResult:
    """唤醒一个**一次性具现** · Wake a one-shot incarnation（唯一入口）.

    由本函数生成：**现场 id + 号数 + 初始绑定**。调用方只管说清「谁唤醒的 / 为了哪件事」。

    签名对应设计原文 ``wake(waker, 来源, issue_id, payload)`` —— ``issue_id`` /
    ``payload`` 以**关键字**传入：位置参数会把「唤醒来源」与「脉络」摆在一起，
    这两个东西在多唤醒源场景下最容易写颠倒，而它们的后果完全不同
    （前者只进审计，后者是**初始绑定**）。

    行为（与 C4 的判定语义**完全一致**，本函数只做搬运 + 生成 id）:

      - 未超限 → ``applied``：**新现场 id + 新号数**，归属落库（可按 ``session_id`` 反查）
      - 超限   → ``deferred``：**不启动**（无号数）+ 任务落**持久队列**（延后但**不丢**）
      - 已关闭 → ``disabled``：不登记（等于接线前），但**现场 id 照给**
      - 缺身份 → ``skipped``：无法归属号数（记日志，**不静默**）
      - 树越界 → ``refused``：**唤醒源树超限**（D6）—— **明确拒绝 + 留证**，
        **连现场 id 都不给**（详见下）

    🔴 **永不抛异常**（除 ``waker`` 非法这一种**编程错误**）：
       治理层失败不得变成业务中断 —— 定时任务该跑还是要跑。

    ── 唤醒源树（D6）· Wake tree ────────────────────────────────────

    每次放行的唤醒都会**在树上占一个节点**（``parent_scene_id`` 指向唤醒它的具现），
    并在准入前受**三个维度**约束：**深度 / 宽度 / 轮次**（可配置，
    见 ``avatar_wake_tree.load_wake_tree_limits``）。

    🔴 树越界 = **明确拒绝**（不是排队）：与 C2 额度超限**行为相反** ——
       额度是「资源不够」（等一会儿就有 ⇒ 排队不丢），
       树上限是「结构越界」（再多资源也不该做 ⇒ 拒绝）。

    🔴 拒绝时**连现场 id 都不给**（``WakeResult.session_id == ""``）：
       现场 id 的含义是「**这次唤醒专属的执行现场**」；拒绝 = 这次唤醒不存在。
       给了现场，就等于给了调用方「照跑不误」的机会 —— 而拒绝必须是真的拒绝。

    ⚠️ **拒绝 ≠ 静默丢弃**：拒绝是一个被记录下来的动作（① 返回值 ② 落库
       ③ ERROR 日志）。调用方据此**上抛 / 回报**给它的唤醒源
       （与「丢任务」不同：这里没有任务被丢，是这次唤醒**本来就不该发生**）。

    Args:
        waker: 唤醒源 · ``thread`` | ``cron`` | ``delegation`` | ``flute``
        source: 唤醒来源的具体标识（cron 传 job id；委托传任务 id；本字段**只用于审计**，
            它**不参与**现场 id 的生成 —— id 不绑定任何一次具体来源，避免「一个 job 固定一个 id」）
        agent: 本体 agent（profile id）· **号数按本体分配**
        issue_id: 脉络 · Story（初始绑定之一；循环 Story 由多个具现轮流承载）
        payload: 唤醒源提供的**载荷**（job 定义 / story_context / 交接物标记 …）——
            它是一次性具现的**确定输入**（可复现原则 §13）。本模块只留指纹，不改内容。
        scope: ``internal`` | ``flute``（沿用 016 口径）
        flute_conv_id: 跨体系协作时的 flute conversation id
        gateway_session_id: **真实 runtime 会话 id**（``sessions.id``，例如网关系统入站
            当前的会话 id）。只在调用方**已知**时传入；cron / internal 等通道没有就留空
            （空串 = 未知）—— 与 ``session_id``（现场 id）是两个标识，不要混用。
            也接受放在 ``payload["gateway_session_id"]``（网关的载荷口径）；显式参数优先。
        parent_scene_id: **唤醒它的那个具现的现场 id**（D6 的树边）——
            树根（定时 / 外部系统 / 本体委派）**留空**。
            ⚠️ 与本函数**自己生成**的 ``session_id`` 完全是两回事：这里是「我从哪来」，
            那里是「我是谁」；调用方只知道前者。
        limits: C2 额度上限（缺省 = C2 现读配置；测试注入用）
        tree_limits: 唤醒源树上限（缺省 = 现读配置；测试注入用）
        emit: 是否写告警信号（测试可关）

    Returns:
        :class:`WakeResult` —— **放行时** ``session_id`` 必定非空（缺身份也有现场 id）；
        **被拒绝时** ``session_id`` 为空且 ``outcome == refused``
        （调用方必须先判 ``result.refused``）。
    """
    waker = _normalize_waker(waker)
    agent = (agent or "").strip()
    story_id = (story_id or "").strip()
    source = (source or "").strip()
    parent_scene_id = (parent_scene_id or "").strip()
    payload_dict = dict(payload or {})
    # 真实 runtime 会话 id：显式参数优先，其次读载荷里的同名事实（网关既有口径）。
    # 两者都没有 ⇒ 空串 = **未知**（不按时间窗口猜、不伪造）。
    gateway_session_id = (
        (gateway_session_id or "").strip()
        or str(payload_dict.get("gateway_session_id") or "").strip()
    )

    # ── ① 唤醒源树准入（D6）—— 必须发生在**生成现场之前** ──────────────
    #    理由：拒绝 = 这次唤醒不存在 ⇒ **连现场都不能生成**（见函数注释）。
    #    ⚠️ 治理关闭（``flow.avatar.enabled=false``）时**不做树治理**
    #       「完全回到接线前」的语义包含树：不判定、不登记、不拒绝
    #       （既是关闭语义的要求，也保证「关掉后行为与接线前逐字一致」）。
    #    ⚠️ **缺本体（agent 为空）也不做树治理**：树是**归属结构**（「谁授意的」），
    #       匿名唤醒没有归属可言 —— 让它继续走 C4 既有的 ``skipped``（记日志，不静默），
    #       而不是被树护栏抢答成一个「超限」。
    tree_on = bool(agent) and _tree_governance_on(agent)
    if tree_on:
        refusal = _tree.admit(
            waker=waker, agent=agent, source=source, story_id=story_id,
            parent_scene_id=parent_scene_id, limits=tree_limits,
        )
        if refusal is not None:
            logger.error(
                "唤醒被拒绝（唤醒源树超限）· wake refused: waker=%s source=%s agent=%s "
                "parent=%s reason=%s observed=%s limit=%s",
                waker, source or "-", agent or "-", parent_scene_id or "-",
                refusal.reason, refusal.observed, refusal.limit,
            )
            return WakeResult(
                session_id="",              # 🔴 拒绝 = 连现场都不给
                waker=waker,
                gateway_session_id=gateway_session_id,
                agent=agent,
                source=source,
                story_id=story_id,
                scope=scope,
                flute_conv_id=flute_conv_id or "",
                outcome=OUTCOME_REFUSED,
                number=0,
                payload=payload_dict,
                parent_scene_id=parent_scene_id,
                refusal=refusal,
                note=refusal.explain(),
                woken_at=_now(),
            )

    # 🔑 现场 id 在这里生成 —— 唯一入口的意义就在这一行：
    #    调用方（定时器 / 委托 / 跨体系）**没有机会**、也**不需要**自己造现场。
    session_id = new_scene_id(waker)

    # ── ② 登记到唤醒源树（审计骨架）—— 先登记，再产生具现 ─────────────
    #    为什么先登记：一次唤醒即使随后因额度推迟（``deferred``）也**已经发生**，
    #    它仍然是树上的一个节点（v1.7：**一轮 = 一次唤醒**，与是否跑起来无关）。
    #    登记失败**不阻断**（留痕层坏了不该让业务停摆），但会记 ERROR（不静默）。
    if tree_on:
        _tree.record_position(
            scene_id=session_id, waker=waker, agent=agent, source=source,
            story_id=story_id, parent_scene_id=parent_scene_id,
            limits=tree_limits,
        )

    started = None
    try:
        started = _lifecycle.on_session_start(
            session_id,
            agent,
            story_id=story_id,
            scope=scope,
            flute_conv_id=flute_conv_id or "",
            gateway_session_id=gateway_session_id,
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
        gateway_session_id=gateway_session_id,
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
        parent_scene_id=parent_scene_id,
        note=str(getattr(started, "note", "") or ""),
        woken_at=_now(),
    )
    logger.info(
        "唤醒 · wake: waker=%s source=%s agent=%s scene=%s number=%s story=%s "
        "outcome=%s gateway_session=%s payload=%s（可复现：输入指纹固定，现场与号数每次全新）",
        result.waker, result.source or "-", result.agent or "-", result.session_id,
        result.number or "-", result.story_id or "-", result.outcome,
        result.gateway_session_id or "-", _payload_fingerprint(payload_dict),
    )
    return result


# ══════════════════════════════════════════════════════════════════════
# 归档 · Auto-archive —— 「一次性 Story 交付后归档」（D4）
# ══════════════════════════════════════════════════════════════════════

def _story_is_recurring(story_id: str) -> bool | None:
    """这条 Story 是不是**循环 Story**（``singleton`` / ``window``）· Probe.

    判定的唯一读点在 ``cron.issue_carrier``（绑定模式是那里的概念）——
    **惰性导入**：避免 ``flow`` → ``cron`` 的模块级依赖（同 ``flow/delivery.py`` 既有做法）。

    Returns:
        ``True`` / ``False`` / ``None``（判不出来 —— 无绑定记录或读库失败）。
    🔴 **不抛异常**：判据不可读 ⇒ 返回 ``None`` ⇒ 调用方保守不动，但**留痕**（不静默）。
    """
    sid = (story_id or "").strip()
    if not sid:
        return None
    try:
        from ..cron import issue_carrier

        return issue_carrier.is_recurring_story(sid)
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
    summary: str = "",
    needs_archive: Any = None,
    bugs: Any = None,
    archive_evidence: str = "",
    metadata: Mapping[str, Any] | None = None,
    on_recovery: bool = False,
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

    ── 回注本体收件箱（C5 · docs/design/story-authority.md §八）· Handoff ──────────────

    「一次唤醒 → 交付结束」也是**结论回注**的必然触发点（同一条因果链）：

      孙悟空的分身散了就散了；**我们的分身结束要把结论总结回本体**，
      而且本体要清楚知道这条**来自分身**（谁 / 几号 / 为了哪件事）。

    ⇒ 所以回注写在这里（**唯一调用点**）—— 正常 / 挂起 / 失败**三条路径都经本函数**
      ⇒ **没有任何调用方能漏掉回注**（「只在成功时回注」= 失败的活静默消失）。
      结论落 **``avatar_handoff`` 持久收件箱**（不向会话投递：分身**可以随时不活着**，
      见设计 §二 理由 2），本体按**话题锚点**消费 ⇒ 回复**永不悬空**。

    🔴 回注失败**绝不影响**交付（收尾不得让业务再变形一次），但**记 ERROR 不静默** ——
      结论丢了是**可发现的缺失**。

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
        summary: **唤醒段产出的成果**（正文）—— 结论②的「已产出」与交付物摘要取自它
        needs_archive: 结论④「是否需经验归档」—— **三态**：``None`` = 交付这一刻
            **还判不出来**（补判见 :func:`shepherd.flow.avatar_handoff.set_verdict`）；
            **不得**用 ``False`` 冒充「不用归档」
        bugs: 结论⑤「是否发现 bug」—— 问题清单（``None`` = 未报）
        archive_evidence: 归档判定的证据（进结论④的括号）
        metadata: 附加机器可读事实（进收件箱而不进人类文案）
        on_recovery: 本次交付是否为**启动自检回收**孤儿具现（结论要如实说明
            「这是框架回收，不是分身干的活」）

    Returns:
        被结束的具现的 C3 ``EndOutcome`` 列表（无记录 → 空列表）。**永不抛异常。**
    """
    session_id = awakening if isinstance(awakening, str) else getattr(awakening, "session_id", "")
    session_id = (session_id or "").strip()
    if not session_id:
        if getattr(awakening, "refused", False):
            # 唤醒源树超限被拒（D6）：**这次唤醒从未发生** ⇒ 没有可交付的东西。
            # ⚠️ 这不是异常，也不该喊「需人工介入」—— 拒绝本身已经留证并报过错了；
            #    这里只是把「无事可交付」说清楚（否则调用方会以为出了新问题）。
            logger.info(
                "交付跳过：唤醒被树上限拒绝（未产生具现）· deliver skipped: "
                "wake was refused by wake-tree limits (reason=%s)",
                getattr(getattr(awakening, "refusal", None), "reason", "-"),
            )
            return []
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

    # ── 回注本体收件箱（C5 · docs/design/story-authority.md §八）：**交付即回注，一条都不能漏** ──
    # 放**最后**（归档已判完 ⇒ 「Story 是否了结」这个结论要素已经确定）。
    # 🔴 三条结束路径（正常 / 挂起 / 失败）都经本函数 ⇒ 这里就是「强制」的落点：
    #    没有任何调用方**有机会**漏掉回注（漏 = 那颗猴毛的经验蒸发）。
    # ⚠️ 失败**绝不影响**交付结果（收尾不得让业务再变形一次），但内部会记 ERROR。
    _record_handoff_best_effort(
        awakening,
        failed=failed, mode=mode, reason=reason, note=note, archived=archived,
        summary=summary, needs_archive=needs_archive, bugs=bugs,
        archive_evidence=archive_evidence, metadata=metadata,
        on_recovery=on_recovery,
    )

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


def _record_handoff_best_effort(
    awakening: WakeResult | str,
    *,
    failed: bool,
    mode: str,
    reason: str,
    note: str,
    archived: str,
    summary: str,
    needs_archive: Any,
    bugs: Any,
    archive_evidence: str,
    metadata: Mapping[str, Any] | None,
    on_recovery: bool,
) -> int:
    """回注本体收件箱（**旁路**：任何失败都不得影响交付）· Best-effort handoff.

    独立成函数只为把「交付逻辑」与「回注旁路」分开读：交付是主链路，
    回注是结论层 —— 结论层坏了，交付该成功还是成功（但**不静默**）。
    """
    try:
        from . import avatar_handoff as _handoff

        return _handoff.record_from_delivery(
            awakening,
            failed=failed, mode=mode, reason=reason, note=note,
            summary_text=summary, needs_archive=needs_archive, bugs=bugs,
            archive_evidence=archive_evidence, archived=archived,
            metadata=metadata, on_recovery=on_recovery,
        )
    except Exception as exc:  # noqa: BLE001 - 收尾失败不得让业务再变形一次
        logger.error(
            "回注本体收件箱失败（交付已发生）· handoff failed (scene=%s): %s — "
            "结论未回流，需人工介入",
            getattr(awakening, "session_id", awakening if isinstance(awakening, str) else "?"),
            exc,
        )
        return 0
