"""C4 · 分身四层接线 · Avatar lifecycle wiring — 会话即具现 · session == incarnation.

依据 · Design:
  ``设计文档「本体身份与号数」`` 附录 C
  ``设计文档「批处理规模拆分」`` §三 C
  前序卡：C1（号数）· C2（额度）· C3（队列与活性）

── 这一层为什么必须存在（治「孤儿能力」）· Why this layer must exist ──

  > **孤儿能力** —— 模块做完了、测试全绿、但**没人调用**。
  > 根因：卡的范围切在「**实现能力**」，没切在「**接进主路径**」。
  > 于是每一批交付都「完成」了，但**用户可见的价值是 0**。

  这是同一类病的**第三次**出现（``bind_flow()`` 无调用点 → 已修；
  ``expire_stale_approvals()`` 无调用者 → 已修；avatar 四层无 caller → 本卡）。

  所以本模块**唯一的使命**就是把 C1/C2/C3 接进**真实的会话生命周期**：
  **创建路径调 ``acquire``，结束路径调 ``end_incarnation``** —— 不多做一件事。

── 「分身」到底是谁 · What an incarnation actually is ──

  「**具现**」= ``session_id``（**现场 id**：唤醒现场，不是 runtime 会话表
  ``sessions.id``；真实 runtime 会话 id 另存 ``gateway_session_id``，未知为空串）。
  ⚠️ 但**不是每个会话都是具现**：只有**被唤醒产生**的现场才是（D2 收窄，见下）——
  **人类会话是「本体」**（长期具现）：**无号**、不纳管。
  对照 ``设计文档「审批与分身衔接」`` 断点 2 的原文——
  「等待方是**分身**，批准方在**宿主**」——那个「分身」就是**跑任务的会话**。

  真实咽喉（``gateway/core.py``）：

    - **创建（= 具现的「产生」）**：**具现模块的唤醒入口** ``flow/avatar_wake.py::wake()``
      —— 依术语表 §6「**唤醒** —— 具现模块的**唯一产生途径**」。
      🔴 **不是** ``SessionManager``：**会话创建 ≠ 具现产生**。
      这层曾在 C4把自己接在 ``SessionManager.get_or_create()`` 上，
      于是**每一个会话（含人类会话）都会拿到号数** —— D2 已收窄（见下）。
    - **结束（= 收尾）**：``_seal_record()``（TTL / token 自动封存）、``end_session()``
      （``/new`` / story 切换 / 模型建议）、``get_or_create()`` 里
      「遗弃未封存会话」的回收支（崩溃/ OOM 后的失败回收），
      以及唤醒对的另一半 ``flow/avatar_wake.py::deliver()``。
      收尾层**保留**（额度泄漏自检 / 历史记录 / 崩溃残留）：对「未登记」的会话是
      **幂等空操作** —— 绝不凭空造记录。

── 两条通道，不交叉（D2 的收窄依据）· Two channels that never cross ──

  依据 ``设计文档「具现线程模型」`` §二 / **v1.6** §二 / **v1.9** §三 **D2**：

  > **唤醒模型的适用前提，是「系统对这件事有调度权」。**
  > 人类对话系统**无权调度**（人随时来说，不能拒绝、不能推迟、不能排期）
  > ⇒ **人类对话在唤醒模型之外**。

  - **人类通道（本体）** —— 长期保留 · **无号** · **不占额度** · **不入队** · **不登记**
  - **系统调度通道（分身）** —— 一次唤醒 → 交付结束 · 有号数 · 有额度 · 可排队

  「**本体无号、分身有号**」不是靠调用方自觉，而是**取值表的直接后果**：
  唤醒源是**封闭取值**（``thread | cron | delegation | flute``，术语表 §7），
  **人类通道不在其中** ⇒ 人类入站拿不到合法 waker ⇒ 不产生具现。
  ⇒ 见 :data:`CHANNEL_HUMAN` / :data:`MANAGED_CHANNELS` / :func:`is_managed_channel`。

── 三条结束路径 · Three end paths（漏一条就是额度泄漏）──

  ① **正常完成** → ``mode='release'``（记「止」，让出活跃额度）
  ② **挂起**     → ``mode='suspend'``：会话因 **B 类审批**挂起
     （``flow/phase_approval.py``：「阶段标 ``awaiting_approval`` · 挂起 = 一条记录」，
     ``tools/story_approval.py``：「**本轮结束、释放会话**」）。
     🔴 挂起必须让出**活跃**额度 —— 否则「挂着等审批 × 3 个额度占满」**必然死锁**
     （附录 C.3 ① 的原话），而挂起改占**挂起上限**（另设 20）。
     本模块用「该具现所属 **Story 上有未决 B 类审批**」作为挂起的判据（可显式覆盖）。
  ③ **失败回收** → ``mode='release'`` + ``reason='failed'``：异常结束/遗弃回收。

── 额度泄漏自检（③）· Quota-leak self-check ──

  🔴 分身**异常结束**时额度必须释放。否则额度会被**永久占满** →
     **整个分身系统静默停摆，而没人会发现**（正是本轮在修的病）。

  两道保险：

    1. ``_end_one()`` 内**逐条 try/except**：C3 的结束路径若抛异常（队列/提升/
       knock 任一处），**兜底直接走 C2 ``release()``** 把额度放掉，再best-effort
       拉起队列头。**绝不因为「记账代码坏了」而泄漏额度。**
    2. ``reclaim_orphans()``：扫「**会话已结束/不存在，但分身仍活跃**」的孤儿
       记录并释放（网关启动时调用）—— 崩溃留下的残留不会沉淀成永久占用。

── 边界（本卡明确不做）· Boundaries ──

  - ❌ **不重写** C1/C2/C3 的任何内部逻辑，**只调用**（``acquire`` / ``enqueue_deferred``
    / ``end_incarnation`` / ``cancel`` / ``release`` —— 全部是现成公开接口）
  - ❌ 不碰 ``core/loop.py`` 的审批挂起路径（A 类工具审批，已落地勿动）
  - ⚠️ **只到「记账 + 入队」**：``deferred`` 时**不启动分身**（不分配号数、不占额度），
    任务以**持久队列项**留痕（**不丢**）。**消息本身照常处理** —— 因为「丢消息」
    比「超限」更重的病，而「回队重跑」需要一条新的驱动通路（属后续卡）。
    队列项携带 ``story_id`` / ``session_id`` 正是为了让那张卡能据此重跑；
    C3 提升时会写 ``knock`` 共享记忆信号，本体下一轮读得到「你排队的分身起来了」。
  - ⚠️ 接线层失败**绝不阻断**上层业务（网关消息处理 / 会话封存）：
    治理层坏了不能让业务层停摆。但**必须记 ERROR 日志** —— 绝不静默。

── 功能开关（本卡新增的「关」的路径）· Feature toggle ──

  > 四层治理落地并接线后**没有关的路径** —— 重启网关即永久生效，
  > 唯一的退出是回退代码（本身就是高风险动作）。
  > **「能关掉」和「能修好」是两件事** —— 出事时你需要的是前者。

  开关名 ``flow.avatar.enabled``（**默认开**）· 规范：
  ``设计文档「功能开关规范」``

  四个入口**各一个判断**，全部经 :func:`session_enabled`（会话级冻结）：

    ① :func:`on_session_start`    —— 关闭 → 不登记（不分配号数 / 不入队）
    ② :func:`on_session_end`      —— 关闭 → 无操作（**例外**：既有记录仍收尾）
    ③ :func:`on_session_failed`   —— 复用 ② 的同一个判断（同一判断只写一遍）
    ④ :func:`reclaim_orphans`     —— 关闭 → 跳过巡检（并在启动时**记一次日志**）

  🔴 收尾例外（不是「少做一点」的反例，而是**清账**）：关闭**之后**遇到
     **既有**未闭合记录仍要闭合 —— 不闭合 = 额度永久泄漏 → 系统静默停摆。
     关闭**不制造**任何新数据（不写表 / 不分配 / 不占额度 / 不发信号）。

── 复用（不另起一套）· Reuse ──

  - 落库：**flow.db**（与 C1/C2/C3 同库，``flow/db.py::ensure_schema()`` 幂等自愈）
  - 队列：C3 ``avatar_queue``（``enqueue_deferred`` / ``cancel`` / ``end_incarnation``）
  - 挂起判据：``flow/phase_approval.py::list_phase_approvals``（**只读**，不消费、不裁决）
  - 告警/激活：C2/C3 现成信号通路（本模块**不新造**任何原语）

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from . import avatar as _avatar
from . import avatar_queue as _aq
from . import phase_approval as _phase_approval

logger = logging.getLogger(__name__)

# ── 作用域 / 模式：直接复用 C1/C2/C3 的词汇（不另起一套） ──────────────
# Re-export so callers (gateway) never hard-code scope strings.

SCOPE_INTERNAL = _avatar.SCOPE_INTERNAL
SCOPE_FLUTE = _avatar.SCOPE_FLUTE

MODE_RELEASE = _aq.MODE_RELEASE
MODE_SUSPEND = _aq.MODE_SUSPEND

# ── 结束原因 · End reasons（写进 ``avatar_incarnations.end_reason``）─────

END_REASON_FINISHED = "finished"    # ① 正常完成
END_REASON_SUSPENDED = "suspended"  # ② 挂起（等人类批复）
END_REASON_FAILED = "failed"        # ③ 失败回收（异常结束）
END_REASON_RECOVERED = "recovered"  # 遗弃回收（崩溃残留的活跃分身）

# ── 启动结果 · Start outcomes ────────────────────────────────────────

START_APPLIED = "applied"    # 已准入：号数已分配，分身**真的起来了**
START_DEFERRED = "deferred"  # 超限：**不启动**（无号数）+ 任务入持久队列（**不丢**）
START_EXISTING = "existing"  # 幂等：本会话已登记 / 额度判定为 noop → 不重复分配
START_SKIPPED = "skipped"    # 缺 session_id / agent → 无法归属号数（记日志，不静默）
START_ERROR = "error"        # 登记层异常（flow.db 不可用等）→ 记 ERROR，**不阻断上层**
START_DISABLED = "disabled"  # 治理已关闭（flow.avatar.enabled=false）→ **完全不登记**

# ── 两条通道 · Two channels（v1.3 §二：两条平行通道，**不交叉**）──────────
# 「唤醒模型的适用前提，是系统对这件事有调度权」（v1.3 §一）——
# 人类对话系统**无权调度** ⇒ 它在唤醒模型之外（v1.6 §二：同一件事「继承上下文」
# 在长期具现里是**特性**、在一次性具现里是**缺陷** ⇒ 不可能被同一套规则管理）。
#
# 🔴 「人类通道不纳入一次性具现管理」在这里落成一条**取值**，而不是一句约定：
#    管理范围由 :data:`MANAGED_CHANNELS` 显式给出 ⇒ 人类通道**永远不在其中**。
CHANNEL_HUMAN = "human"      # 人类通道（本体）：长期保留 · 无号 · 不占额度 · 不入队
CHANNEL_SYSTEM = "system"    # 系统调度通道（分身）：一次唤醒 → 交付结束 · 有号数

CHANNELS: tuple[str, ...] = (CHANNEL_HUMAN, CHANNEL_SYSTEM)

#: **被管理的通道** —— 只有系统调度通道。人类通道**不在此列**（D2 的收窄）。
MANAGED_CHANNELS: tuple[str, ...] = (CHANNEL_SYSTEM,)


def is_managed_channel(channel: str) -> bool:
    """该通道是否纳入一次性具现管理 · Is this channel managed?

    - ``system`` → ``True``（分身：号数 / 额度 / 队列 / 交付）
    - ``human``  → ``False``（本体：**无号**，不占额度、不入队、不登记）
    - 未知通道   → ``False``（**默认不管理**）

    ⚠️ 未知通道一律 ``False``：纳入管理的判据必须**显式** —— 否则一个新平台
       会被静默地套上号数与额度，而那正是 D2 要修的错（「每个会话都拿到号数」）。
       宁可少管一个，也不要多管一个（多管 = 人类侧行为被悄悄改掉）。
    """
    return (channel or "").strip().lower() in MANAGED_CHANNELS



# ── 返回结构 · Result ────────────────────────────────────────────────

@dataclass
class StartOutcome:
    """一次「会话 → 具现」登记的结果 · Result of one incarnation start.

    ``outcome`` 取值见模块常量（``applied`` / ``deferred`` / ``existing`` /
    ``skipped`` / ``error``）。``queued`` 仅在 ``deferred`` 时有值 ——
    它**不是**「记录一下」，而是「任务在 ``flow.db`` 里活着」的凭据。
    """

    session_id: str
    agent: str
    outcome: str
    incarnation: Any = None
    decision: Any = None
    queued: Any = None
    note: str = ""

    @property
    def started(self) -> bool:
        """分身是否真的起来了（只有 ``applied`` 算）."""
        return self.outcome == START_APPLIED

    @property
    def deferred(self) -> bool:
        """是否被推迟（**不是被拒绝** —— 任务在队列里，不丢）."""
        return self.outcome == START_DEFERRED

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "agent": self.agent,
            "outcome": self.outcome,
            "number": getattr(self.incarnation, "number", 0) or 0,
            "queue_id": getattr(self.queued, "id", 0) or 0,
            "note": self.note,
        }


# ══════════════════════════════════════════════════════════════════════
# 功能开关 · Feature toggle —— ``flow.avatar.enabled``（默认开）
# ══════════════════════════════════════════════════════════════════════
#
# 规范: ``设计文档「功能开关规范」`` §二
#
# 为什么治理层必须有「关」的路径（本卡的存在理由）:
#   avatar 四层落地并接线后**没有关的路径** —— 重启网关即永久生效，
#   唯一的退出是回退代码 + 重新部署（本身就是高风险动作）。
#   > 「能关掉」和「能修好」是两件事。出事时你需要的是前者 ——
#   > 因为它**不需要先搞懂原因**。
#
# 🔴 关闭语义 = **完全回到接线前**（§二④）—— 不是「少做一点」:
#     不写 ``avatar_incarnations`` / ``avatar_queue``、不分配号数、不占额度、
#     不发信号 —— 等价于 C1/C2/C3 那段代码不存在。
#     ⚠️ 唯一的例外是「**收尾**」：关闭**之后**遇到**既有**未闭合记录，
#        仍要把它闭合（见 :func:`_end_targets`）。理由：
#        不收尾 = 额度**永久泄漏** → 整个分身系统静默停摆
#        （本模块存在的理由就是防这个）。**收尾不是功能，是清账。**
#
# 🔴 读取时机 = **每个会话读一次**（§二⑤）:
#     变更对**新会话**生效；**进行中的会话不中途改变行为** ——
#     否则同一个会话会前半段在治理内、后半段在治理外，那是最难查的一类数据。
#     实现：某会话第一次求值时把开关**冻结**在内存里（:data:`_TOGGLE_FREEZE`），
#     该会话的**所有入口**此后一律用冻结值，不再重读配置。

#: 会话级开关冻结 · Per-session frozen toggle，键 = ``(agent, session_id)``。
#: 为什么键里带 ``agent``：开关**按本体**可被 Profile 层覆盖（灰度），
#: 同一会话在共享模式下可能承载多个本体 —— 冻结也必须按本体分别冻结。
_TOGGLE_FREEZE: dict[tuple[str, str], bool] = {}

#: 冻结表上限（防长跑网关内存无限增长）· 超限时丢**最早**的 1/4，
#: 不整表清空：清空会让**正在跑的会话**全部掉出冻结（§二⑤ 立刻被破坏）。
_TOGGLE_FREEZE_MAX = 4096


def clear_toggle_freeze() -> None:
    """清空会话级开关冻结（**仅供测试 / 诊断**）· Drop the per-session freeze.

    生产路径**不需要**调用它：新会话天然重新求值，配置变更对新会话即刻生效。
    单测需要它 —— 会话 id 会跨用例复用，残留冻结会污染下一个用例。
    """
    _TOGGLE_FREEZE.clear()


def _remember_toggle(key: tuple[str, str], enabled: bool) -> None:
    if len(_TOGGLE_FREEZE) >= _TOGGLE_FREEZE_MAX:
        for stale in list(_TOGGLE_FREEZE)[: _TOGGLE_FREEZE_MAX // 4]:
            _TOGGLE_FREEZE.pop(stale, None)
    _TOGGLE_FREEZE[key] = enabled


def read_toggle(agent: str = "") -> bool:
    """读当前开关（**不缓存**）· Read the toggle as of now.

    🔴 读失败**不静默、也不擅自关闭**：按**默认（开）**继续，并记 ERROR。
       依据 §二③「**只有显式 ``false`` 才关闭**」—— 配置读不到 ≠ 显式关闭；
       若把「读不到」当成关闭，一个无关的 YAML 语法错就会**静默停掉治理**，
       而没人会知道（正是本设计最恨的那种失败）。

    Returns:
        生效的布尔值（读失败 → ``True`` + ERROR 日志）。
    """
    try:
        return bool(_avatar.load_enabled(agent))
    except Exception as exc:  # noqa: BLE001 - 治理层不许把配置错误变成业务中断
        logger.error(
            "avatar lifecycle: 读不到开关 %s (agent=%s): %s — 按默认（开）继续",
            _avatar.FEATURE_FLAG_PATH, agent or "*", exc,
        )
        return True


def session_enabled(session_id: str, agent: str) -> bool:
    """本会话 × 本体的治理开关（**首次求值即冻结**）· Frozen per-session toggle.

    这是「§二⑤ 每个会话读一次」的唯一实现点：四个入口都经它取开关，
    因此**同一个会话**无论被调用多少次（每条消息都会走创建路径），
    拿到的永远是**第一次**读到的那一个值。

    冻结边界 —— 进程重启后冻结表为空，此时按**当前**配置重新冻结。
    此时可能出现的唯一偏差是「重启前登记的记录，重启后开关已被关掉」；
    该情形由 :func:`_end_targets` 的**收尾**兜住（不会泄漏额度）。
    """
    key = ((agent or "").strip(), (session_id or "").strip())
    if key in _TOGGLE_FREEZE:
        return _TOGGLE_FREEZE[key]
    enabled = read_toggle(key[0])
    _remember_toggle(key, enabled)
    return enabled


def _end_targets(session_id: str, agent: str) -> tuple[bool, list[Any]]:
    """结束路径的**共用判断**（四个入口同一个判断，不各写一套）.

    返回 ``(是否继续, 该会话未闭合的分身)``。规则：

      - **开启** → 继续（该结束的照常结束）
      - **关闭** → **只收尾**：该会话**已有**未闭合记录（说明它是在开启期登记的，
        或进程重启后冻结丢失）→ 继续闭合，并**明确记日志**；
        没有任何记录 → 不继续（回到接线前：不分配、不入队、不发信号）

    🔴 为什么关闭时还要收尾：不收尾 = 记录永远 ``ended_at IS NULL`` =
       额度**永久泄漏** → 分身系统静默停摆。**绝不为「开关的纯粹性」
       牺牲额度不变量** —— 收尾不制造新数据，只是清账。
    """
    targets = open_incarnations(session_id, agent=agent)
    if session_enabled(session_id, agent):
        return True, targets
    if targets:
        logger.info(
            "avatar lifecycle: %s=false，但会话 %s 尚有 %s 个未闭合分身 → **收尾闭合**"
            "（关闭不制造新数据，但必须清账：不清就是额度永久泄漏）",
            _avatar.FEATURE_FLAG_PATH, session_id, len(targets),
        )
        return True, targets
    return False, targets


# ── 读 · Queries（唯一口径：``session_id`` 反查未闭合记录） ──────────

def open_incarnations(session_id: str, *, agent: str = "") -> list[Any]:
    """该具现（会话）上**未闭合**的分身记录 · Open incarnations of one session.

    「未闭合」= ``ended_at IS NULL`` —— **包含挂起**（挂起 = 一条记录，仍会闭合）。
    ``agent`` 为空 = 扫全部本体（同一会话可能承载多个本体的分身，共享模式）。

    ⚠️ 只读、失败即返回空列表：查询失败不等于「没有记录」，因此调用方在
    **结束路径**上不能据此认定「无事可做」—— 见 :func:`on_session_end` 的处理。
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return []
    try:
        records = _avatar.list_incarnations(agent, active_only=True)
    except Exception as exc:  # noqa: BLE001 - 只读失败不抛进业务路径
        logger.warning("avatar lifecycle: list_incarnations failed (%s): %s", agent or "-", exc)
        return []
    return [r for r in records if (getattr(r, "session_id", "") or "") == session_id]


def waiting_entry(session_id: str, *, agent: str = "") -> Any:
    """该具现是否**已在队列里等空槽** · The waiting queue entry of this session.

    用于 ``on_session_start`` 的幂等：同一会话重复进入时**不重复入队**
    （否则每次消息都插一条 → 队列被同一个任务灌满）。
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return None
    try:
        entries = _aq.pending(agent)
    except Exception as exc:  # noqa: BLE001
        logger.warning("avatar lifecycle: pending() failed (%s): %s", agent or "-", exc)
        return None
    for entry in entries:
        if (getattr(entry, "session_id", "") or "") == session_id:
            return entry
    return None


def has_pending_approval(story_id: str) -> bool:
    """该脉络上是否有**未决 B 类审批** · Pending Class-B approval on this story.

    这是「**挂起**」的判据：会话结束、但它在等的批复还没下来 →
    分身是**挂着等**（让出活跃额度、占挂起上限），不是**结束**（释放）。

    ⚠️ **只读**：本函数不消费审批、不裁决审批、不改阶段状态 ——
    审批的权威处理在 ``tools/story_approval.py`` 的 ``resume``。
    查询失败一律按「没有」，并且**只在正常完成路径上**使用：
    误判成「非挂起」最多是少一次挂起登记，**不会泄漏额度**（release 同样释放额度）。
    """
    story_id = (story_id or "").strip()
    if not story_id:
        return False
    try:
        rows = _phase_approval.list_phase_approvals(
            story_id=story_id, status=_phase_approval.STATUS_PENDING, limit=1,
        )
    except Exception as exc:  # noqa: BLE001 - 判定失败不阻断结束路径
        logger.warning("avatar lifecycle: pending-approval probe failed (%s): %s", story_id, exc)
        return False
    return bool(rows)


# ══════════════════════════════════════════════════════════════════════
# ① 创建路径 · Creation path —— 会话成为具现，接 C2 ``acquire``
# ══════════════════════════════════════════════════════════════════════

def on_session_start(
    session_id: str,
    agent: str,
    *,
    story_id: str = "",
    scope: str = SCOPE_INTERNAL,
    flute_conv_id: str = "",
    gateway_session_id: str = "",
    limits: Any = None,
    emit: bool = True,
) -> StartOutcome:
    """**唤醒 → 申请一个分身**（C2 ``acquire``）· Admit an incarnation for one wake.

    🔴 **本函数属「唤醒路径」**（D2）：生产代码里**唯一**的调用方是
    :func:`shepherd.flow.avatar_wake.wake`（具现模块的唤醒入口，现场 id 由它生成）。
    **人类通道的会话**（本体）**不得**调用本函数 —— 人类是**长期具现**：
    不记 incarnation / 不占额度 / 不入队 / 不发号（见 :data:`CHANNEL_HUMAN`）。
    收尾（:func:`on_session_end`）则相反：它对**任何**已登记的记录都要闭合
    （额度泄漏自检），对未登记的会话是幂等空操作。

    行为（与 C2 的判定语义**完全一致**，本函数只做搬运）:

      - 未超限 → ``applied``：号数已分配（记录落在 ``avatar_incarnations`` 上，
        ``session_id`` 可反查 → 结束路径据此找回号数，**不需要额外映射表**）
      - 超限   → ``deferred``：**不启动**（不分配号数）+ C3 ``enqueue_deferred()``
        把任务落进持久队列（**延后但不丢**）。**绝不用「拒绝」实现上限。**
      - 已登记 → ``existing``：**幂等**。同一会话重复进入（每条消息都会调本函数）
        既不重复分配号数，也不重复入队 —— 否则队列会被同一个任务灌满。

    Args:
        session_id: 具现 · 现场 id（必填 —— 没有它就无法把分身接回脉络；
            **不是** runtime 会话表 ``sessions.id``）
        agent: 本体 agent（profile id；**号数按本体分配，本体不可匿名**）
        story_id: 脉络 · Story（可空；队列项与归属记录都会带上）
        scope: ``internal`` | ``flute``（沿用 016 口径）
        flute_conv_id: 跨体系协作时的 flute conversation id
        gateway_session_id: 真实 runtime 会话 id（``sessions.id``；只在已知时传，
            没有就留空 = 未知 —— 不猜、不伪造）
        limits: C2 额度上限（缺省 = C2 现读配置；测试注入用）
        emit: 是否写告警信号（测试可关）

    Returns:
        :class:`StartOutcome` —— **永不抛异常**（失败返回 ``error`` 并记 ERROR 日志）。
    """
    session_id = (session_id or "").strip()
    agent = (agent or "").strip()

    # 缺身份 → 无法归属号数：跳过并留日志（**不静默**，也不抛进业务热路径）。
    # 真实网关在路由后才拿得到 agent（创建时 profile_id 尚为空），因此这一支
    # 只应出现在「未路由成功」或纯内存模式，不应出现在正常生产路径上。
    if not session_id or not agent:
        logger.debug(
            "avatar lifecycle: start skipped (session=%r agent=%r) — 无法归属号数",
            session_id, agent,
        )
        return StartOutcome(
            session_id=session_id, agent=agent, outcome=START_SKIPPED,
            note="missing session_id or agent",
        )

    # ── ② 开关判断（四个入口各一个判断 · 此处 = 创建路径）──────────────
    # §二④ 关闭 = **完全回到接线前**：不写 avatar_incarnations / 不分配号数 /
    # 不占额度 / 不发信号 —— 等价于 C1/C2 那段代码不存在。
    # §二⑤ 每个会话读一次 → 一律经 :func:`session_enabled`（首次求值即冻结）。
    # ⚠️ 关闭时**连库都不读**（不调 open_incarnations）——「回到接线前」的字面语义。
    if not session_enabled(session_id, agent):
        logger.info(
            "avatar lifecycle: %s=false → 会话 %s（本体 %s）**不登记分身**："
            "不分配号数 / 不入队 / 不占额度 / 不发信号（等于接线前）",
            _avatar.FEATURE_FLAG_PATH, session_id, agent,
        )
        return StartOutcome(
            session_id=session_id, agent=agent, outcome=START_DISABLED,
            note=f"{_avatar.FEATURE_FLAG_PATH}=false",
        )

    try:
        existing = open_incarnations(session_id, agent=agent)
        if existing:
            return StartOutcome(
                session_id=session_id, agent=agent, outcome=START_EXISTING,
                incarnation=existing[0], note="already registered for this session",
            )

        decision = _avatar.acquire(
            agent,
            story_id=story_id or "",
            session_id=session_id,
            scope=scope,
            flute_conv_id=flute_conv_id or "",
            gateway_session_id=gateway_session_id or "",
            limits=limits,
            emit=emit,
        )
    except Exception as exc:  # noqa: BLE001 - 登记层失败不阻断业务（但记 ERROR）
        logger.error(
            "avatar lifecycle: start failed (session=%s agent=%s): %s", session_id, agent, exc,
        )
        return StartOutcome(
            session_id=session_id, agent=agent, outcome=START_ERROR, note=str(exc),
        )

    outcome = getattr(decision, "outcome", "")
    if outcome == _avatar.OUTCOME_APPLIED:
        incarnation = getattr(decision, "incarnation", None)
        logger.info(
            "avatar lifecycle: incarnation started for session=%s agent=%s number=%s",
            session_id, agent, getattr(incarnation, "number", "?"),
        )
        return StartOutcome(
            session_id=session_id, agent=agent, outcome=START_APPLIED,
            incarnation=incarnation, decision=decision,
        )

    if outcome == _avatar.OUTCOME_DEFERRED:
        # 已在队列里 → 不重复入队（幂等）；否则把 C2 的判断落成持久队列项。
        queued = waiting_entry(session_id, agent=agent)
        if queued is None:
            try:
                queued = _aq.enqueue_deferred(decision)
            except Exception as exc:  # noqa: BLE001
                # 🔴 入队失败 = 任务会**静默消失** —— 必须 loud（这是本设计最恨的形态）
                logger.error(
                    "avatar lifecycle: deferred but enqueue FAILED (session=%s agent=%s): %s "
                    "— 任务会丢失，必须人工介入",
                    session_id, agent, exc,
                )
                return StartOutcome(
                    session_id=session_id, agent=agent, outcome=START_ERROR,
                    decision=decision, note=f"enqueue failed: {exc}",
                )
        logger.info(
            "avatar lifecycle: session=%s agent=%s deferred (%s) -> queue id=%s (durable, NOT dropped)",
            session_id, agent, getattr(decision, "reason", "-"),
            getattr(queued, "id", "?"),
        )
        return StartOutcome(
            session_id=session_id, agent=agent, outcome=START_DEFERRED,
            decision=decision, queued=queued,
        )

    # 其余（C2 目前只有 noop 一种）→ 幂等语义，不重复分配。
    return StartOutcome(
        session_id=session_id, agent=agent, outcome=START_EXISTING, decision=decision,
        note=f"quota {outcome or 'noop'}: {getattr(decision, 'reason', '')}",
    )


# ══════════════════════════════════════════════════════════════════════
# ② 结束路径 · End paths —— 正常完成 / 挂起 / 失败回收，三条都接
# ══════════════════════════════════════════════════════════════════════

def on_session_end(
    session_id: str,
    *,
    agent: str = "",
    story_id: str = "",
    mode: str = "",
    reason: str = "",
    note: str = "",
    limits: Any = None,
    emit: bool = True,
    promote: bool = True,
    cancel_waiting: bool = True,
) -> list[Any]:
    """**会话结束 → 分身结束**（C3 ``end_incarnation``）· End the session's incarnations.

    三条结束路径都走这里（``mode`` 为空时**自动判定**）：

      - 该具现所属 **Story 上有未决 B 类审批** → ``suspend``（② 挂起：挂着等批复，
        让出**活跃**额度，改占挂起上限 —— 这正是附录 C.3 ① 要防的死锁场景）
      - 否则 → ``release``（① 正常完成 / ③ 失败回收 —— 都由 ``reason`` 区分）

    🔴 **成对执行**：C3 ``end_incarnation`` 在结束生效后**立即拉起队列头** ——
    这是防饿死的活性规则。「排了队却永远不执行」比直接拒绝更糟：它看起来像在工作。

    🔴 **绝不泄漏额度**：逐条 ``try/except``，C3 路径任一环节抛异常 →
    兜底直接走 C2 ``release()`` 把额度放掉（见 :func:`_end_one`）。

    Args:
        session_id: 具现 · 会话 id
        agent: 限定本体（空 = 扫全部本体，同一会话可能承载多个本体的分身）
        story_id: 脉络 · Story（自动判定挂起时要用）
        mode: ``release`` | ``suspend``；空 = 自动判定
        reason: 释放原因（写 ``end_reason``；空 = 按 mode 取默认）
        note: 挂起缘由（人类可读，进日志/信号）
        limits: C2 额度上限（缺省 = 现读配置）
        emit: 是否写信号（挂起告警 / 提升 knock）
        promote: 结束时是否拉起队列头（**默认 True = 活性规则**）
        cancel_waiting: 该具现若仍在队列里等空槽 → 取消其等待项
            （具现已结束，这条「调度凭据」已失去意义；**任务的身份在脉络上，
            不在具现上** —— 见 ``flow/phase_approval.py`` 三层职责①）

    Returns:
        每个被结束的分身的 C3 ``EndOutcome`` 列表（无记录 → 空列表）。
        **永不抛异常**。
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return []

    # ── ② 开关判断（四个入口各一个判断 · 此处 = 结束路径）──────────────
    # 关闭 = 回到接线前（不做事）；**唯一例外**是该会话还有未闭合记录 →
    # 收尾闭合它（否则记录永远开着 = 额度永久泄漏 · 见 :func:`_end_targets`）。
    # 判断只写一遍（``_end_targets``）：失败回收 / 挂起 / 正常完成三条路径共用。
    proceed, targets = _end_targets(session_id, agent)
    if not proceed:
        logger.info(
            "avatar lifecycle: %s=false 且会话 %s 无未闭合分身 → 无操作（等于接线前）",
            _avatar.FEATURE_FLAG_PATH, session_id,
        )
        return []

    resolved_mode = mode or _mode_for_story(story_id)
    if resolved_mode not in _aq.VALID_END_MODES:
        logger.error(
            "avatar lifecycle: invalid end mode %r (session=%s) — 按 release 处理",
            resolved_mode, session_id,
        )
        resolved_mode = MODE_RELEASE
    resolved_reason = reason or (
        END_REASON_SUSPENDED if resolved_mode == MODE_SUSPEND else END_REASON_FINISHED
    )

    # 先取消该具现的等待项：否则下面 release 触发的提升可能把它拉起 ——
    # 给一个**已经结束的会话**分配号数（幽灵分身，占住额度且永不被结束）。
    if cancel_waiting:
        _cancel_waiting(session_id, agent=agent, reason=resolved_reason)

    # ``targets`` 已在开关判断（:func:`_end_targets`）里取好 —— 同一次查询，
    # 不重复读库（也保证「判断用的那批记录」与「结束的那批记录」是同一批）。
    outcomes: list[Any] = []
    for incarnation in targets:
        outcomes.append(
            _end_one(
                incarnation,
                mode=resolved_mode,
                reason=resolved_reason,
                note=note,
                limits=limits,
                emit=emit,
                promote=promote,
            )
        )
    if targets:
        logger.info(
            "avatar lifecycle: session=%s ended %s incarnation(s) mode=%s reason=%s",
            session_id, len(outcomes), resolved_mode, resolved_reason,
        )
    return outcomes


def on_session_failed(
    session_id: str,
    *,
    agent: str = "",
    story_id: str = "",
    error: str = "",
    limits: Any = None,
    emit: bool = True,
) -> list[Any]:
    """**失败回收**：会话异常结束 → 释放它的分身（③ 结束路径之一）.

    与 :func:`on_session_end` 的唯一区别是 ``mode='release'`` +
    ``reason='failed'`` —— 额度同样释放，但**归属记录记得住「这次是异常结束」**。

    ⚠️ 语义上它**不是**「挂起」：异常结束的分身**不会**回来接着做，
    所以不能占挂起上限（否则挂起池会被崩溃残留灌满）。

    ⚠️ **开关判断**：本函数**不自己再判一遍**，直接复用 :func:`on_session_end`
    的同一个判断（:func:`_end_targets`）—— **同一个判断只写一遍**
    （这个系统反复出现的病就是「每个功能自己发明一套」）。
    关闭时同样只**收尾**既有记录，绝不制造新数据。
    """
    return on_session_end(
        session_id, agent=agent, story_id=story_id, mode=MODE_RELEASE,
        reason=END_REASON_FAILED, note=error or "", limits=limits, emit=emit,
    )


# ══════════════════════════════════════════════════════════════════════
# ③ 额度泄漏自检 · Quota-leak self-check（孤儿回收）
# ══════════════════════════════════════════════════════════════════════

def reclaim_orphans(
    *,
    is_session_open: Callable[[str], bool] | None = None,
    agent: str = "",
    limits: Any = None,
    emit: bool = False,
    reason: str = END_REASON_RECOVERED,
    promote: bool = True,
) -> list[Any]:
    """扫出**孤儿分身**并释放 · Release incarnations whose session is already gone.

    「孤儿」= 记录仍**活跃**（``ended_at IS NULL``），但它所属的**会话已经结束
    或根本不存在** —— 典型成因：进程崩溃/ OOM 时没走到结束路径。

    🔴 不修就是**永久泄漏**：额度被占满 → 整个分身系统**静默停摆**，没人会发现。

    判据由调用方注入（``is_session_open``）：本模块在 ``flow`` 层，
    **不越层去读 gateway 的 ``sessions`` 表** —— 那是另一层的事实。
    判定失败（抛异常）时**跳过该条**：宁可漏判，也不误杀一个还活着的分身。

    ⚠️ **已知边界（开关=关时）**：关闭时本函数**直接跳过**（§二④ 回到接线前）。
    因此关闭**之前**遗留的孤儿不会被清掉；它们不影响关闭状态（关闭不写不读），
    会在开关**重新打开**后的第一次巡检里被回收。
    要与「接线前」严格一致，就必须连巡检都不做 —— 这是 §二④ 的直接后果。

    Args:
        is_session_open: ``(session_id) -> bool``；**必需**，缺省（None）→ 什么都不做
        agent: 限定本体（空 = 全部本体）
        limits: C2 额度上限
        emit: 是否写信号（巡检默认关闭：这是自愈动作，不是业务事件）
        reason: 释放原因（默认 ``recovered``）
        promote: 是否拉起队列头（释放了额度就该拉起）

    Returns:
        被回收分身的 ``EndOutcome`` 列表（无孤儿 → 空列表）。
    """
    agent = (agent or "").strip()

    # ── ② 开关判断（四个入口各一个判断 · 此处 = 启动巡检）──────────────
    # ⑥ **绝不静默**：启动时记一次开关状态 —— 关掉了必须能从日志里看出来，
    #    否则「为什么这条会话没有分身号」永远查不出来。
    if not read_toggle(agent):
        logger.info(
            "avatar lifecycle: reclaim_orphans — %s=false → **跳过巡检**"
            "（回到接线前：不读分身表、不释放、不发信号）",
            _avatar.FEATURE_FLAG_PATH,
        )
        return []
    logger.info(
        "avatar lifecycle: reclaim_orphans — %s=true（agent=%s）→ 巡检开始",
        _avatar.FEATURE_FLAG_PATH, agent or "*",
    )

    if is_session_open is None:
        logger.debug("avatar lifecycle: reclaim_orphans skipped (no session predicate)")
        return []

    try:
        records = _avatar.list_incarnations(agent, active_only=True)
    except Exception as exc:  # noqa: BLE001 - 巡检失败不该影响启动
        logger.warning("avatar lifecycle: reclaim_orphans scan failed: %s", exc)
        return []

    reclaimed: list[Any] = []
    for incarnation in records:
        session_id = (getattr(incarnation, "session_id", "") or "").strip()
        if not session_id:
            continue  # 无具现归属（显式 allocate）→ 无从判定，不动
        try:
            still_open = bool(is_session_open(session_id))
        except Exception as exc:  # noqa: BLE001 - 判定失败 → 跳过（不误杀）
            logger.warning(
                "avatar lifecycle: orphan probe failed (session=%s): %s", session_id, exc,
            )
            continue
        if still_open:
            continue
        logger.warning(
            "avatar lifecycle: orphan incarnation detected — %s (session=%s already gone) -> releasing",
            getattr(incarnation, "name", "?"), session_id,
        )
        reclaimed.append(
            _end_one(
                incarnation, mode=MODE_RELEASE, reason=reason, note="orphan reclaim",
                limits=limits, emit=emit, promote=promote,
            )
        )
    return reclaimed


# ── 内部 · Internals ─────────────────────────────────────────────────

def _mode_for_story(story_id: str) -> str:
    """自动判定结束模式：等批复 → 挂起；否则 → 释放.

    ⚠️ 只在 ``mode`` 未显式给出时使用。「**挂起**」的语义是
    「还活着、但冻结着等判决」，因此判据必须是**未决审批**这种客观事实，
    不能靠调用方猜。
    """
    return MODE_SUSPEND if has_pending_approval(story_id) else MODE_RELEASE


def _end_one(
    incarnation: Any,
    *,
    mode: str,
    reason: str,
    note: str,
    limits: Any,
    emit: bool,
    promote: bool,
) -> Any:
    """结束**一个**分身；C3 路径失败 → 兜底释放额度（**绝不泄漏**）.

    为什么要有兜底而不是直接放行异常：
      额度是**记账**，而记账代码本身可能坏（队列表损坏 / 提升逻辑抛异常）。
      「记账代码坏了」不能变成「额度永久泄漏」—— 所以兜底直接走 C2 ``release()``
      （它只做一条带条件的 ``UPDATE``，是最不容易坏的那一步）。

    ⚠️ 兜底之前**必须先核对状态**：``end_incarnation`` 是「结束 + 拉起队列头」两步，
      异常可能发生在**第二步**（提升）—— 此时结束其实**已经生效**。不核对就会
      把「已释放」误报成「没释放」（记账一旦开始说谎，比不记更糟）。
    """
    agent = (getattr(incarnation, "agent", "") or "").strip()
    number = int(getattr(incarnation, "number", 0) or 0)
    try:
        return _aq.end_incarnation(
            agent, number, mode=mode, reason=reason, note=note,
            limits=limits, emit=emit, promote=promote,
        )
    except Exception as exc:  # noqa: BLE001 - 必须兜底，否则额度泄漏
        logger.error(
            "avatar lifecycle: end_incarnation FAILED (%s#%s mode=%s): %s — 核对状态后兜底释放",
            agent, number, mode, exc,
        )
        return _fallback_release(
            agent, number, mode=mode, reason=_fallback_reason(mode, reason),
            limits=limits, emit=emit, promote=promote,
        )


def _fallback_reason(mode: str, reason: str) -> str:
    """兜底释放用的原因（挂起路径失败时不能假装「正常完成」）."""
    if mode == MODE_SUSPEND:
        return END_REASON_FAILED
    return reason or END_REASON_FAILED


def _already_ended(agent: str, number: int, mode: str) -> Any:
    """结束是否**其实已经生效**（异常发生在提升那一步）· Did the end take effect?

    ``mode='release'`` → 记录已闭合（``ended_at`` 已写）；``mode='suspend'``
    → 记录处于挂起态。命中即**不重复释放**（重复释放会返回 ``None``，
    把「已释放」误报成「没释放」）。
    """
    try:
        record = _avatar.get(agent, number)
    except Exception as exc:  # noqa: BLE001 - 读不到 → 当作没生效（走释放，幂等）
        logger.warning("avatar lifecycle: state probe failed (%s#%s): %s", agent, number, exc)
        return None
    if record is None:
        return None
    if mode == MODE_SUSPEND:
        return record if record.state == _avatar.STATE_SUSPENDED else None
    return record if not record.is_open() else None


def _fallback_release(
    agent: str, number: int, *, mode: str, reason: str, limits: Any, emit: bool, promote: bool,
) -> Any:
    """兜底：确认额度已释放（必要时走 C2 ``release()``），再 best-effort 拉起队列头.

    - 挂起路径失败 → **退化为释放**：宁可少一次挂起，也**不可泄漏额度**。
      （挂起池被占满会让**后续真正的挂起**排队 —— 那才是真问题。）
    - 提升单独 try：**释放额度**与**拉起队列头**是两件事，
      提升失败不该把「额度已释放」这件事一起吞掉。
    """
    released = _already_ended(agent, number, mode)
    if released is None:
        try:
            released = _avatar.release(agent, number, reason=reason)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "avatar lifecycle: fallback release FAILED (%s#%s): %s — 额度可能泄漏，需人工核对",
                agent, number, exc,
            )

    promotion = None
    if promote and released is not None:
        try:
            promotion = _aq.promote_next(
                agent, limits=limits, emit=emit, promoted_by=f"{agent}#{number}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "avatar lifecycle: fallback promotion FAILED (%s): %s — 队列项仍在，下次入口仍可提升",
                agent, exc,
            )

    outcome = _aq.EndOutcome(
        agent=agent, number=number, mode=mode,
        released=released is not None, incarnation=released,
        promotion=promotion,
    )
    # C3 ``EndOutcome`` 无 note 字段（其 ``to_dict`` 也不含）→ 兜底标记只进日志。
    logger.warning(
        "avatar lifecycle: fallback release used for %s#%s (mode=%s released=%s reason=%s)",
        agent, number, mode, outcome.released, reason,
    )
    return outcome


def _cancel_waiting(session_id: str, *, agent: str = "", reason: str = "") -> int:
    """取消该具现**仍在等空槽**的队列项（具现已结束 → 调度凭据失效）.

    这不是「上限造成的拒绝」（那永远走 ``waiting``）—— 而是
    「**请求它的那个具现已经不在了**」，属 ``cancel`` 的定义（调用方明确放弃）。
    **任务的身份在脉络（Story）上，不在具现上** —— 因此取消队列项不等于丢任务。

    Returns:
        取消成功的条数（幂等：已提升/已取消 → 不计数）。
    """
    cancelled = 0
    try:
        entries = _aq.pending(agent)
    except Exception as exc:  # noqa: BLE001 - 取不到就不取消（队列项仍在，下次入口仍可提升）
        logger.warning("avatar lifecycle: cancel scan failed (session=%s): %s", session_id, exc)
        return 0
    for entry in entries:
        if (getattr(entry, "session_id", "") or "") != session_id:
            continue
        try:
            if _aq.cancel(entry.id, reason=reason or "incarnation ended"):
                cancelled += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "avatar lifecycle: cancel failed (queue_id=%s): %s", entry.id, exc,
            )
    if cancelled:
        logger.info(
            "avatar lifecycle: cancelled %s stale queue entry(ies) for session=%s",
            cancelled, session_id,
        )
    return cancelled
