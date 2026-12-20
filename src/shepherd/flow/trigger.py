"""统一 Story 触发源 · Unified Story trigger entry.

问题：``create_issue`` 有 4 个调用点（人类消息 / 定时任务 / 智能体工具 / 牧笛 request），
各自拼装参数、各自决定记什么信息 —— 有的记来源，有的不记；有的处理绑定模式，有的不处理。
结果是「回程能力不一致」：只有一部分 Story 知道结果该回给谁。

设计：**一个数据描述 + 一个入口函数**。差异全部落在数据（参数取值）里，不在代码
（条件分支）里 —— 新增一种触发源只是多一种 ``source_type`` 取值，不需要动创建逻辑。

``trigger_issue`` 内部负责：

1. 落库（``create_issue`` + 来源字段）
2. ``flow`` 两阶段绑定（阶段 1 创建一定发生；阶段 2 可能延后）
3. 幂等（按 ``source_type + source_ref + binding_key`` 判重，**显式要求时**才生效）
4. 审计（记录这次 Story 是怎么来的）

**flow 两阶段绑定**（机器能定的机械记录，需要取舍的交给人类）：

```
命中 1 个  → 自动绑定（机械，不调用模型）
命中 0 个  → 留空 + 显式标注「未绑定流程」（不猜）
命中 ≥2 个 → 交付给人类决策（模型组织选项并询问），人选定后机械写入
```

禁止：让 LLM 凭空生成 flow 名 / 多候选时自己挑一个 / 查不到就猜。

Design: docs/design/flow-engine.md
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import db as flow_db
from . import issue_owner
from . import issues as issue_store

logger = logging.getLogger(__name__)

# ── 触发源取值（统一抽象 A）────────────────────────────────────
SOURCE_HUMAN = "human"
SOURCE_CRON = "cron"
SOURCE_AGENT_TOOL = "agent-tool"
SOURCE_FLUTE_REQUEST = "flute-request"
SOURCE_TYPES = (SOURCE_HUMAN, SOURCE_CRON, SOURCE_AGENT_TOOL, SOURCE_FLUTE_REQUEST)

# ── 创建归属取值（唯一口径在 flow.db，此处只是转出，不另立一份）──────
# 调用方（cron/story_carrier 等）用这些常量，不必自己 import flow.db。
CREATOR_UNKNOWN = flow_db.CREATOR_UNKNOWN   # "" = 未登记（不猜）
CREATOR_HUMAN = flow_db.CREATOR_HUMAN       # 人类创建（本体无号）
CREATOR_TIMER = flow_db.CREATOR_TIMER       # 定时创建（无具现编号）

# ── flow 绑定状态（flow 字段的显式状态，不留「沉默的空」）────────
FLOW_STATUS_BOUND = "bound"                     # 已绑定（唯一命中 / 人类选定）
FLOW_STATUS_UNBOUND = "unbound"                 # 未绑定流程（无候选，显式标注）
FLOW_STATUS_PENDING = "pending_selection"       # 等待人类在多个候选中选择

# 绑定来源（写进绑定历史，回答「谁绑的、为什么」）
BIND_SOURCE_AUTO = "auto-match"                 # 机械唯一命中（matcher）
BIND_SOURCE_HUMAN = "human-selection"           # 人类在候选中选定
BIND_SOURCE_EXPLICIT = "explicit"               # 人类/操作者**显式指定**（如 CLI 配置的 cron job flow）
BIND_SOURCE_SCANNER = "scanner"                 # 关键词扫描器自动命中（框架机械判定，非人类指定）
# 旧值 `explicit` 仍可读（历史绑定行不改写）；新写入按上面四者之一落库。
# 字段取值清单见 docs/design/flow-engine.md §4.7「绑定来源」。
# （框架库存清单 framework-inventory.md 是 `shepherd inventory --refresh` 生成的**符号级**
#   快照，只列类/函数名，不列模块常量 ⇒ 字段取值清单以 flow-engine.md 为准。）


@dataclass
class IssueTrigger:
    """一次「Story 触发」—— 描述这条 Story 是被什么引发的。"""

    # ── 必需 ──
    source_type: str
    title: str
    content: str = ""                 # 完整需求/意图正文
    assignee: str = ""                # 归属智能体（owner）

    # ── 来源与回程 ──
    source_ref: str = ""              # 来源标识：chat_id+user_id / job_id / conv_id
    reply_channel: str = "none"       # feishu | flute | none —— 结果回哪里
    user_id: str = ""

    # ── Issue 类型（story / bug，走同一条流程）──
    type: str = "story"

    # ── 业务线分类（0.4.0 · 卡 8 / #267）──
    # 单值分类 key（定义跨项目复用，仓库 YAML 分层）。给了就落 ``issues.business_line_key``
    # + 绑定时刻的定义摘要；骨架只做**默认** flow（``flow`` / 匹配结果优先）。
    business_line_key: str = ""

    # ── 创建时的项目运行模式（037）──
    # 只用于**解析一次**完成策略快照（``flow/lifecycle_policy``）：``team`` ⇒
    # ``independent``，其余 ⇒ ``human_confirm``。空 = 调用方不知道 / 还没绑定项目
    # ⇒ 保守策略（要求人类确认），不猜模式。
    operating_mode: str = ""

    # ── 流程绑定（阶段 2，可延后）──
    flow: str = ""                    # 显式指定的流程模板名（优先于匹配）
    flow_matcher: Callable[[str], list[str]] | None = None   # 机械匹配器（可注入）
    flow_source: str = ""             # `flow` 名的来源（BIND_SOURCE_*）；空 = 机械来源
    default_flow: str = ""            # profile 默认 flow（匹配不到时的兜底，仍属机械记录）
    create_phases: bool = True        # 唯一命中 → 按模板建 Phase

    # ── 复用与绑定 ──
    story_id: str = ""                # 已存在则复用（绑定模式）
    binding: str = "none"             # none | singleton | per_run | window
    binding_key: str = ""             # 绑定键

    # ── 创建归属（v1.3「归属决定归档」）· creation attribution ──
    # 具现编号（``<agent>#<N>``）或 ``human`` / ``timer``；空 = **未登记**。
    # ⚠️ 通常**不用传**：:func:`trigger_issue` 会按 ``source_type`` 机械解析
    #    （见 :func:`resolve_creator_incarnation`）。只有当调用方**确知**创建它的
    #    具现编号时才传（如具现模块的唤醒入口 —— 自己造的现场自己知道）。
    # 🔴 传的是**归属**不是委托：记在 Story 上，创建者消失不影响归档（v1.3 §五）。
    created_by_incarnation: str = ""

    # ── 幂等开关（同一来源重复触发不重复建）──
    dedup: bool = False


@dataclass
class IssueTriggerResult:
    """``trigger_issue`` 的结果：Story + 绑定状态 + 待人类决策的候选。"""

    story: Any
    created: bool = True
    dedup_hit: bool = False
    flow_status: str = ""
    candidates: list[str] = field(default_factory=list)
    binding: list[dict] = field(default_factory=list)

    @property
    def story_id(self) -> str:
        return getattr(self.story, "id", "")

    @property
    def pending_flow_selection(self) -> bool:
        """是否处于「等待 flow 选择」的显式状态（此状态本身也要能交付出去）。"""
        return self.flow_status == FLOW_STATUS_PENDING


# ── 机械 flow 匹配（不调用模型）────────────────────────────────


def match_flows(text: str) -> list[str]:
    """机械匹配：文本命中哪些**已知流程型 Flow**（去重、保持规则优先级）。

    不生成新 flow、不做语义推断 —— 只回答「规则集里命中哪几个 target」。
    规则集来自 FlowScanner 自动注册的 SKILL.md frontmatter（与网关同源），
    因此「已知 flow」的定义只有一个来源，不在这里另立一份。

    **弱 pattern 不参与**（``FlowMatch.low_confidence``）：语境无关的孤立词
    （「归档」「清理」「维护」…）命中只代表消息**提到了**这件事，不代表用户
    **要求开工**。本函数是阶段 2 的「唯一命中 ⇒ 机械绑定」判据，据此绑定会制造
    假需求（2026-09-19 事故：句中出现「归档」⇒ Story 被机械绑到 ops-flow）。
    弱信号只走「裸容器 + 反问 / 人类或智能体显式绑定」通道。
    """
    if not (text or "").strip():
        return []
    try:
        from ..gateway.flow_enforcer import Action, FlowEnforcer
    except Exception as exc:  # noqa: BLE001 - 规则集不可用 → 无候选（显式留空，不猜）
        logger.warning("flow 规则集不可用，判定为无候选 · flow rules unavailable: %s", exc)
        return []
    enforcer = FlowEnforcer()
    auto = enforcer.auto_story_flows
    found: list[str] = []
    for m in enforcer.scan(text):
        target = str(getattr(m.rule, "target", "") or "")
        if getattr(m, "low_confidence", False):
            continue                     # 弱信号 ⇒ 不自动绑定（能力由显式通道保底）
        if m.rule.action == Action.RUN_FLOW and target in auto and target not in found:
            found.append(target)
    return found


def known_flows() -> list[str]:
    """已知**流程型** Flow 名（唯一真源 = FlowEnforcer 规则集：RUN_FLOW + auto_story）。

    与 ``match_flows`` 同源 —— 两条通道（机械匹配 / 显式绑定）看到的是**同一个集合**。
    显式绑定通道不能比机械匹配更宽，否则「显式工具」就成了绕过规则集的后门，
    「已知流程」也就有了第二个定义。

    规则集不可用 → 返回空列表（fail-closed）：调用方据此**拒绝并报错**，
    而不是放行任意流程名（「查不到就猜」是明令禁止的）。
    """
    try:
        from ..gateway.flow_enforcer import FlowEnforcer
    except Exception as exc:  # noqa: BLE001 - 规则集不可用 → 空集合（不猜）
        logger.warning("flow 规则集不可用，已知流程为空 · flow rules unavailable: %s", exc)
        return []
    try:
        return sorted(FlowEnforcer().auto_story_flows)
    except Exception as exc:  # noqa: BLE001 - 读取失败同样按不可用处理
        logger.warning("flow 规则集读取失败，已知流程为空 · flow rules read failed: %s", exc)
        return []


def resolve_flow_candidates(
    text: str,
    *,
    explicit: str = "",
    matcher: Callable[[str], list[str]] | None = None,
    default_flow: str = "",
) -> list[str]:
    """解析 flow 候选集（优先级从高到低，全部机械）：

    ① 触发源显式指定 → 唯一候选（不再匹配）
    ② 匹配器（默认 = 规则集机械匹配）
    ③ profile 默认 flow（仅当匹配为空时兜底）
    ④ 都无 → 空候选（调用方留空 + 显式标注「未绑定流程」）
    """
    name = (explicit or "").strip()
    if name:
        return [name]

    fn = matcher or match_flows
    try:
        found = [str(x).strip() for x in (fn(text or "") or []) if str(x).strip()]
    except Exception as exc:  # noqa: BLE001 - 匹配器异常 = 无候选，不猜
        logger.warning("flow 匹配器异常，判定为无候选 · matcher failed: %s", exc)
        found = []

    unique: list[str] = []
    for item in found:
        if item not in unique:
            unique.append(item)
    if unique:
        return unique

    fallback = (default_flow or "").strip()
    return [fallback] if fallback else []


# ── 绑定写入（阶段 2）────────────────────────────────────────


def bind_flow(
    story_id: str,
    flow: str,
    *,
    by: str = "",
    reason: str = "",
    source: str = BIND_SOURCE_HUMAN,
) -> list[Any]:
    """机械写入 flow 绑定 + 记录绑定历史（谁绑的 / 为什么）。

    人类选定（或智能体显式指定）后调用它 —— 「选定动作本身就是确定值」，
    不需要模型再判断。

    **幂等**：Story 已有阶段时不再按模板重建（重复绑定同一个 flow 不产生
    第二套 Phase/Task）—— 见 ``_phases_for``。

    Returns:
        本次**新建**的 Phase 列表；已有阶段 / flow 为空 → 空列表。
    """
    flow_db.ensure_schema()
    flow_db.set_story_flow(story_id, flow, FLOW_STATUS_BOUND)
    # 036：显式写明「这是主 Flow、作用是 Issue 本身」——不再依赖 DAO 的默认值，
    # 换主只能 supersede 旧行 + 写新行（同 Issue 第二条 active 主 Flow 会被拒）。
    flow_db.record_flow_binding(
        story_id,
        flow,
        bound_by=by,
        reason=reason,
        source=source,
        binding_role=flow_db.FLOW_BINDING_PRIMARY,
        scope_kind=flow_db.FLOW_BINDING_SCOPE_ISSUE,
        scope_id=story_id,
    )
    return _phases_for(story_id, flow)


def _phases_for(story_id: str, flow: str) -> list[Any]:
    """按 Flow 模板建 Phase（唯一命中/人类选定后才有确定 flow 可建）。

    **幂等**：Story 已有阶段 → 不重复建（重复绑定同一个 flow、或先手工建过
    阶段再绑定，都不会产生第二套阶段 —— 阶段是结构，结构只能有一套）。

    Returns:
        本次已创建的 Phase 列表（跳过时为空列表）。
    """
    if not flow:
        return []
    try:
        if flow_db.get_story_phases(story_id):
            logger.info(
                "story=%s 已有阶段，跳过按模板重建 · phases exist, skip rebuild", story_id,
            )
            return []
        from .templates import create_phases_for_flow

        return create_phases_for_flow(story_id, flow)
    except Exception as exc:  # noqa: BLE001 - 建阶段失败不阻断建 Story（调用方兜底）
        logger.warning("flow=%s 阶段创建失败 · phase creation failed: %s", flow, exc)
        return []


# ── 幂等键 ────────────────────────────────────────────────────


def trigger_dedup_key(t: IssueTrigger) -> str:
    """触发去重键。

    只在**来源可稳定复现**时生效（重复投递/重连补发场景）：
    显式 ``dedup=True`` 或指定了 ``binding_key``。人类消息默认不启用 ——
    同一个人在同一个会话里提出第二个需求是正常的，不是重复。
    """
    if not (t.dedup or (t.binding_key or "").strip()):
        return ""
    parts = [t.source_type or "", t.source_ref or "", t.binding_key or ""]
    return "|".join(parts)


def flute_conv_ref(sender: str, conversation_id: str) -> str:
    """牧笛 request 的来源标识：``<发起方>|<conversation_id>``。

    目标解析只取第一段（发起方 agent_id）→ 交付回程到提出方；
    conversation_id 用于幂等（同一会话重复投递不重复建 Story）。
    """
    return f"{sender}|{conversation_id}"


def flute_request_dedup_key(sender: str, conversation_id: str) -> str:
    """牧笛 request 的触发去重键（回复类消息据此反查既有 Story）。"""
    return trigger_dedup_key(IssueTrigger(
        source_type=SOURCE_FLUTE_REQUEST,
        title="",
        source_ref=flute_conv_ref(sender, conversation_id),
        dedup=True,
    ))


# ── 创建归属 · Creation attribution（唯一实现点）─────────────────
#
# 依据为本仓既定设计「**归属决定归档**」（Story 的归档责任跟创建归属走）：
#   > 归档的**触发条件**由 Story 上的创建归属决定；**执行者**是框架。
#
# 🔴 为什么要在这里「机械写入」而不是让每个调用方自己传：
#   创建归属要**机械可判**（归档规则据此做判断），若靠调用方自觉，
#   漏传 = 落到「未登记」= 归档规则只能走保守分支 = 该归档的不归档（静默停摆）。
#   ⇒ 所以：**source_type 能定的由框架定死**（human / timer），
#     只有具现编号（框架此刻不知道）才留给调用方传。


def resolve_creator_incarnation(t: IssueTrigger) -> str:
    """机械解析本次触发的**创建归属**（唯一实现点）。

    优先级（全部机械，不做语义推断）:

    1. **显式传值优先** —— ``t.created_by_incarnation`` 非空（具现模块的唤醒入口
       自己造的现场，自己知道编号）。归一化见 :func:`flow_db.normalize_creator`：
       裸号数（``"2"``）会补成 ``<assignee>#2``（号数只在本体内唯一，必须带本体）。
    2. 否则按 ``source_type`` 定死:
       - ``human`` → ``human``（人类创建 = 本体无号；归档仍**显式**进行）
       - ``cron``  → ``timer``（定时创建；定时路径接唤醒入口后改传真编号）
    3. 其余（``agent-tool`` / ``flute-request``）→ ``""`` = **未登记**
       —— 这两条路径此刻拿不到具现编号（工具调用 / 远端请求都不带现场 id）。
       **不猜**：留空是显式的一条记录，归档规则对空串走保守分支（不动）。

    Returns:
        取值 ``""`` / ``human`` / ``timer`` / ``<agent>#<N>``。
    """
    explicit = (t.created_by_incarnation or "").strip()
    if explicit:
        return flow_db.normalize_creator(explicit, agent=t.assignee or "")

    source = (t.source_type or "").strip()
    if source == SOURCE_HUMAN:
        return flow_db.CREATOR_HUMAN
    if source == SOURCE_CRON:
        return flow_db.CREATOR_TIMER
    return flow_db.CREATOR_UNKNOWN


# ── 唯一入口 ─────────────────────────────────────────────────


def trigger_issue(t: IssueTrigger) -> IssueTriggerResult:
    """**唯一的** Story 创建入口 —— 所有触发源都走这里。

    差异在数据（参数取值），不在代码（条件分支）：新增触发源只是多一种
    ``source_type`` 取值，不需要动本函数。
    """
    flow_db.ensure_schema()

    # ① 复用既有 Story（绑定模式：singleton/per_run/window 由调用方解析后传入）
    if (t.story_id or "").strip():
        existing = flow_db.get_issue_opt(t.story_id.strip())
        if existing is not None:
            _audit(existing.id, t, dedup_key="")
            return IssueTriggerResult(
                story=existing, created=False, flow_status=existing.flow_status,
                binding=flow_db.list_flow_bindings(existing.id),
            )

    # ② 幂等：同一来源重复触发不重复建
    key = trigger_dedup_key(t)
    if key:
        hit = flow_db.find_issue_by_trigger(key)
        if hit is not None:
            logger.info(
                "trigger_issue 幂等命中 · dedup hit: %s → %s", key, hit.id,
            )
            return IssueTriggerResult(
                story=hit, created=False, dedup_hit=True,
                flow_status=hit.flow_status,
                binding=flow_db.list_flow_bindings(hit.id),
            )

    # ③ 阶段 1：Story 创建（一定发生，机械完成）
    #    创建归属同一步写入 —— **机械解析**（不靠调用方记得传，见
    #    :func:`resolve_creator_incarnation`）：归档规则据此判断责任主体。
    #
    #    ➕ **所有者登记**（P0 · 设计 §L2.5）：所有者与「创建归属」是**两个维度**
    #    （归属 = 谁申请了这条脉络资源，可能是分身 ``X#3``；所有者 = 谁有权调度它，
    #    **永远只能是本体**）。这里机械解析所有者，与归属同一处落地 ——
    #    两条记录同时存在，**互不推导**（新行不靠从 creator 反解）。
    #
    #    ⚠️ **本函数不拒绝分身创建**：本函数是**机械落库原语**，其中一条调用路径是
    #    「上游发来 request ⇒ 需求落地成 Story」（设计 §四①：需求方 = 人类 / 上游，
    #    上游**有权**定义需求）。那次创建不是「分身自己决定要开新活」，而是框架在
    #    替上游把需求**物化**成边界。**自我发起**的两条路径各有各的闸：
    #    ``tools/story.py``（action='create'，自己决定开新 Story）与
    #    ``tools/send_message``（自己决定向对方开新会话 ⇒ 真回声入口）。
    # 🔴 标题上限**按来源分档**（#43 follow-up）：
    #    - ``agent-tool``：工具是创建入口，与 ``flow.commands.create_issue`` /
    #      ``PATCH /v1/issues/{id}`` **同一口径**（``TITLE_MAX`` = 200，不截断）——
    #      否则同一个标题「API 建得进、工具建出来只有 50 字」。
    #    - 人类 / 定时 / 牧笛消息入口：``title`` 是**一句话摘要**（全文在 ``content``），
    #      机械截断到 ``TITLE_SUMMARY_MAX``（50）是存量语义，保持不变。
    title_max = (
        issue_store.TITLE_MAX
        if (t.source_type or "").strip() == SOURCE_AGENT_TOOL
        else issue_store.TITLE_SUMMARY_MAX
    )
    title_clean, _truncated = flow_db.truncate_title(t.title or t.content or "", max_len=title_max)
    creator = resolve_creator_incarnation(t)
    actor = issue_owner.current_actor()
    new_owner = issue_owner.normalize_owner(
        issue_owner.derive_owner_from_creator(creator) or actor.host
    )
    # 0.4.0 · 卡 8 / #267：业务线分类（key 校验在命令层是硬门；这里**响亮一行**后降级
    # 成「未分类」—— 触发入口不能因为分类 key 写错就把整单发不出去）。
    branch_key = (getattr(t, "business_line_key", "") or "").strip()
    branch_digest = ""
    branch_skeleton = ""
    if branch_key:
        try:
            from . import business_line as business_line_store

            branch_line = business_line_store.load_definition(branch_key)
            branch_digest = business_line_store.definition_digest(branch_line)
            branch_skeleton = branch_line.skeleton
        except Exception as exc:  # noqa: BLE001 - 定义不可用 ⇒ 记录并降级为未分类
            logger.warning("business_line_key 不可用，按未分类落库 · %s: %s", branch_key, exc)
            print(f"[business-line] ⚠️ 分类 key 不可用（按未分类落库）: {branch_key}: {exc}", flush=True)
            branch_key = ""

    story = flow_db.create_issue(
        title=title_clean,
        content=t.content or "",
        assignee=t.assignee or "",
        user_id=t.user_id or "",
        source_type=t.source_type or "",
        source_ref=t.source_ref or "",
        created_by_incarnation=creator,
        owner=new_owner,
        reply_channel=t.reply_channel or "none",
        flow="",
        flow_status="",
        type=t.type or "story",
        operating_mode=t.operating_mode or "",
        business_line_key=branch_key,
        business_line_digest=branch_digest,
    )
    # 留痕（**登记即留证**）：写库与留痕分两步，留痕失败不影响创建
    # （``claim_owner`` 内部对失败只记 ERROR —— 审计层坏了不让业务停摆）。
    #
    # 🔴 ``create`` 留痕（卡片 t_xxxxxxxx F1①）：入站 ``request`` 物化出来的 Story
    #    此前只有 ``claim`` 行、**没有 create 行**（有 create 行的只有工具层闸，
    #    且 ``story_id`` 是空串 ⇒ 创建留痕与 Story 关联不上）。这里补**同口径**的
    #    一条 —— 带上真 ``story_id``，归属记在**本体**（创建权归本体；记在分身名下
    #    会与 ``may_create_story`` 在同表里形成两套口径）。
    #    只挂 ``flute-request``（入站物化）：工具层（``agent-tool``）的创建已由
    #    ``may_create_story`` 自己留痕，重复记会变成「一行一件事写两行」。
    if (t.source_type or "").strip() == SOURCE_FLUTE_REQUEST:
        issue_owner.record_creation(
            story.id,
            host=new_owner or actor.host,
            channel=actor.channel,
            source_type=t.source_type or "",
        )
    #
    # 🔴 登记以**本体名义**执行（卡片 t_xxxxxxxx F2）：本函数是**机械落库原语**
    #    （替本体把上游需求物化成边界）⇒ 登记的所有者就是本体；而 ``claim_owner``
    #    现在会拒绝**分身**作为发起方（分身不得担任所有者）。这里显式构造本体形态的
    #    动作方（``by=""``），不把「框架替本体登记」记成「某个分身在登记」。
    issue_owner.claim_owner(
        story.id, agent=new_owner,
        actor=issue_owner.Actor(
            host=new_owner or actor.host, by="", channel=actor.channel,
        ),
    )

    # ④ 阶段 2：flow 绑定（可能延后 —— 取决于匹配结果）
    candidates = resolve_flow_candidates(
        f"{t.title}\n{t.content}",
        explicit=t.flow,
        matcher=t.flow_matcher,
        # 0.4.0 · 卡 8 / #267：业务线骨架只做**默认**（匹配不到且没给 explicit 时的兜底）
        default_flow=t.default_flow or branch_skeleton,
    )
    flow_status = ""
    if len(candidates) == 1:
        # 唯一命中 → 自动绑定（机械写入，不调用模型）
        # 来源口径（R4/B3）：只有调用方**显式声明**为人类指定时才记 `explicit`。
        # 旧行为把「任何非空 t.flow」都记成 `explicit` ⇒ 正则扫描结论被记成
        # 「人类显式指定了流程」（`bound_by=framework` + `reason=唯一命中，机械绑定`
        # 与 `source=explicit` 自相矛盾）。现在：声明优先，未声明按机械来源 `scanner`。
        declared = (t.flow_source or "").strip()
        source = declared or (
            BIND_SOURCE_SCANNER if (t.flow or "").strip() else BIND_SOURCE_AUTO
        )
        flow_db.set_story_flow(story.id, candidates[0], FLOW_STATUS_BOUND)
        flow_db.record_flow_binding(
            story.id, candidates[0],
            bound_by="framework",
            reason="唯一命中，机械绑定 · single candidate, mechanical bind",
            source=source,
            binding_role=flow_db.FLOW_BINDING_PRIMARY,
            scope_kind=flow_db.FLOW_BINDING_SCOPE_ISSUE,
            scope_id=story.id,
        )
        flow_status = FLOW_STATUS_BOUND
        if t.create_phases:
            _phases_for(story.id, candidates[0])
    elif not candidates:
        # 命中 0 个 → 留空 + 显式标注「未绑定流程」（不猜）
        flow_db.set_story_flow(story.id, "", FLOW_STATUS_UNBOUND)
        flow_status = FLOW_STATUS_UNBOUND
    else:
        # 命中 ≥2 个 → 交给人类决策：Story 处于「等待 flow 选择」的显式状态
        flow_db.set_story_flow(story.id, "", FLOW_STATUS_PENDING)
        flow_status = FLOW_STATUS_PENDING
        logger.info(
            "flow 多候选待人类决策 · awaiting human flow selection: story=%s candidates=%s",
            story.id, candidates,
        )

    _audit(story.id, t, dedup_key=key)

    fresh = flow_db.get_issue_opt(story.id) or story
    return IssueTriggerResult(
        story=fresh, created=True, flow_status=flow_status,
        candidates=candidates,
        binding=flow_db.list_flow_bindings(story.id),
    )


def _audit(story_id: str, t: IssueTrigger, *, dedup_key: str) -> None:
    """审计：记录这次 Story 是怎么来的（来源 / 回程 / 绑定键）。"""
    try:
        flow_db.record_story_trigger(
            story_id,
            source_type=t.source_type or "",
            source_ref=t.source_ref or "",
            reply_channel=t.reply_channel or "none",
            flow=t.flow or "",
            dedup_key=dedup_key,
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不阻断建 Story
        logger.warning("Story 触发审计写入失败 · trigger audit failed: %s", exc)


# ── 供网关使用：request 吸入提示 ────────────────────────────────


def format_flow_pending_question(candidates: Iterable[str]) -> str:
    """多候选时给人类的询问文本（模型据此「把选项讲清楚」，不替人做取舍）。"""
    items = [c for c in candidates if c]
    lines = [
        "这条需求命中了多个已知流程，需要你选择绑定哪一个 · "
        "Multiple known flows matched — please choose one:",
        "",
    ]
    for i, name in enumerate(items, start=1):
        lines.append(f"{i}. `{name}`")
    lines += [
        "",
        "请回复序号或流程名（选定后由框架机械写入，不猜测）· "
        "Reply with the number or flow name.",
    ]
    return "\n".join(lines)


def build_request_intake_prompt(result: IssueTriggerResult, *, title: str = "") -> str:
    """牧笛 request 吸入提示：需求 → **收敛式拆解**，不是把正文当任务执行。

    这是「P3.5 需求 → 任务收敛式拆解」的落地点：框架只负责把需求变成 Story
    （以及命中流程时按模板建好 Phase 结构），拆解成可执行步骤这一步交给智能体；
    但**不允许**把需求正文原样当成一个任务执行（那等于没有拆解）。
    """
    lines = [
        "[📋 需求 · Request]",
    ]
    if title:
        lines.append(f"需求标题 · Title: {title}")
    lines.append(f"已建 Story · Story: {result.story_id}")
    if result.flow_status == FLOW_STATUS_BOUND:
        lines.append(f"已绑定流程 · Flow: {result.story.flow}（阶段已按模板建立）")
    elif result.flow_status == FLOW_STATUS_PENDING:
        lines.append("流程待选 · Flow pending: " + " / ".join(result.candidates))
        lines.append(
            "流程确定（提出方回复流程名 / 人类选定）后用 `story(action='flow_bind')` **显式绑定** "
            "—— 阶段按模板机械建立；**不要在等待期间手工建 Phase**。"
        )
    else:
        lines.append("未绑定流程 · Flow: unbound（无匹配，不要臆造流程名）")
        lines.append(
            "流程由提出方 / 人类指定后，用 `story(action='flow_bind')` **显式绑定** "
            "—— 阶段按模板机械建立；**流程确定前不要手工建 Phase**"
            "（否则「流程名 ↔ 阶段结构」对不上）。"
        )
    lines.append("")
    lines.append(
        "这是一个**需求**，不是任务：请先把它**收敛式拆解**为可执行步骤集合"
        "（在已建 Story 下用 story(action='create', entity='phase'/'task') 建阶段/任务，或按已有阶段细分），"
        "再把步骤分派执行。"
    )
    lines.append(
        "不要把需求正文直接当作一个任务执行 —— 那等于没有拆解。"
        "需要人类决策的取舍，交付出去问，不要自己挑。"
    )
    lines.append(
        f"后续会话延续 / 交付回程请使用 story_id=\"{result.story_id}\"。"
    )
    return "\n".join(lines)


# ── 兼容别名（deprecated，下个大版本删）────────────────────────────────
StoryTrigger = IssueTrigger
StoryTriggerResult = IssueTriggerResult
trigger_story = trigger_issue
