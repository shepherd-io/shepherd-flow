"""Flow DB — Schema + CRUD for stories, phases, tasks, bugs, progress_log."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from shepherd.paths import get_flow_db_path

from . import phase_graph
from . import lifecycle_policy

logger = logging.getLogger(__name__)


# ── Data classes ──

@dataclass
class Issue:
    id: str
    title: str
    status: str
    assignee: str
    content: str = ""
    user_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    archived_at: str = ""
    # ── 统一触发源（trigger_issue）与 flow 绑定 ──
    source_type: str = ""       # human | cron | agent-tool | flute-request
    source_ref: str = ""        # 来源标识（chat_id|user_id / job_id / conv_id …）
    # ── 创建归属（v1.3「归属决定归档」）· creation attribution ──
    created_by_incarnation: str = ""   # human | timer | <agent>#<N> | 空 = 未登记
    # ── Story 所有者（P0 · L2.5 所有者模型）· Story owner ──
    # 取值 = **本体 agent id**（无号）。空 = 未登记。分身形态（``<agent>#<N>``）
    # 是**非法**取值 —— 写入一律经 ``flow/issue_owner.normalize_owner``。
    owner: str = ""
    reply_channel: str = "none"  # 结果回哪里：feishu | flute | none
    flow: str = ""              # 绑定的已知流程模板名；空 = 未绑定
    flow_status: str = ""       # '' | bound | unbound | pending_selection | awaiting_human
    # ── 批 4：删除与人类覆盖留痕（迁移 026）──
    deleted_at_ms: int = 0      # 非空 = 已软删（只对已开闸项目生效）
    archived_override_reason: str = ""  # 非空 = 这次归档是人类显式覆盖（永久显示）
    # ── Issue 类型（运行时补列；老库默认 story）──
    # ``story`` = 需求/变更；``bug`` = 已有需求的缺陷。
    # **同一套流程**：type 只影响「这是什么」，不影响 claim/deliver/accept。
    type: str = "story"
    #: 项目级编号：``<项目 KEY>-<序号>``，如 ``PAY-12``；空 = 尚未绑定项目
    issue_key: str = ""
    issue_number: int = 0
    #: 归属项目 id（唯一真相 = ``issues.project_id``；空 = 未绑定项目）
    project_id: str = ""
    # 父工作项（可选）：bug 所属的需求 / 子任务所属的父 Issue；空 = 顶层
    parent_issue_id: str = ""
    # ── 生命周期基座（037）· lifecycle baseline ──
    #: 创建时绑定的生命周期版本；空 = 未版本化（``lifecycle_versions`` 表族尚未落地）
    lifecycle_version_id: str = ""
    #: 创建时解析出的有效完成策略：``independent`` / ``human_confirm``；空 = 未快照
    #: （历史行）。**不存** ``project_default`` —— 那是解析输入，不是快照值。
    completion_policy: str = ""
    #: 角色留痕（reporter/creator 创建后不可变；assigner/verifier 随动作变化）
    reporter_uid: str = ""
    creator_uid: str = ""
    assigner_uid: str = ""
    verifier_uid: str = ""
    #: 归档留痕：``archived_at`` 是生命周期时间，「谁、为什么」在这两列
    archive_reason: str = ""
    archived_by: str = ""
    #: 归档时的原始状态（037 卡 2）；空串 = 历史归档行（读面标 ``legacy_archived``）
    archived_from_status: str = ""
    #: 完成确认的证据引用（037 卡 2）：引用/摘要文本，空 = 确认时未附证据
    verification_evidence: str = ""
    #: 第一责任人（0.4.0 · 051）：首个成功领取该 Issue 任意 Task 的人。
    #: 写入即**不可变**（转交 / 撤回 / 返工 / 再 claim 都不改写）；空串 / 0 = 尚未有人领取。
    #: 不是权限角色（不进 ``ROLE_ORDER``，不授予任何权限）。
    first_owner_uid: str = ""
    first_owner_at_ms: int = 0
    #: 业务线分类（0.4.0 · 卡 8 / 056）：单值 = **单值覆盖**（同一时刻至多一条）。
    #: 定义仍跨项目复用（仓库 YAML 分层，Issue 只持 key）；空串 = 未分类（不伪造）。
    business_line_key: str = ""
    #: 绑定时刻的业务线定义摘要（``business_line.definition_digest``，sha256 前 16 位）。
    #: 🔴 读侧**不现算**：定义事后改了，这一行也不变（「不追溯控制已有 Issue」）。
    business_line_digest: str = ""

@dataclass
class FlowPhase:
    id: str
    story_id: str
    title: str
    sequence: int
    status: str
    #: 并行批次（人读/展示用；**不参与解锁** —— 解锁只看 ``flow_phase_edges``）
    parallel_group: str = ""
    #: 汇合口径；当前只有 ``all``（全部入边完成才解锁）
    join_policy: str = "all"

@dataclass
class FlowTask:
    id: str
    phase_id: str
    story_id: str
    title: str
    sequence: int
    status: str
    assignee: str
    #: 项目内可读编号（052 · task_key）；空串 = 未发号（``task_key_mode=off`` / 存量行）
    task_key: str = ""
    #: Task 角色（0.6.0 · #407 M2）：默认 ``handler`` = 0.5.4 的「经办人」；为业务线 flow 预留
    role_key: str = ""

@dataclass
class ProgressReport:
    """Result of a story_flow(action='progress') call."""
    report_id: str
    story_id: str
    task_id: str
    status: str
    progress_pct: int
    summary: str
    blockers: str
    estimated_remaining_minutes: int
    idempotency_hash: str
    created_at: str
    checkpoint_status: str = "ok"
    warnings: list = None
    #: 0.4.2 · #311：progress 路径完成最后一条 Task 后的自动收口结果（与验收路径
    #: 响应同名字段）。只在 ``status='done'`` 且真正走到收口时才可能非空。
    auto_resolved: bool = False
    auto_resolve_skipped: str = ""

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []

@dataclass
class StoryApproval:
    """Pending approval for a destructive action on a Story."""
    approval_id: str
    story_id: str
    action: str
    chat_id: str
    agent_profile: str
    created_at: str
    status: str  # pending | approved | rejected


# ══════════════════════════════════════════════════════════════════════
# 创建归属 · Creation attribution —— ``issues.created_by_incarnation``
# ══════════════════════════════════════════════════════════════════════
#
# 裁定（本仓既定设计：**归属决定归档**）——
#
#   > **谁申请，谁释放。** 创建者申请了一条脉络资源，就由它负责了结。
#   > ⇒ 归档的**触发条件**由 Story 上的创建归属决定；归档的**执行者**是框架。
#
#   ⇒ 所以这一列记的是「**归属**」（记在 Story 上，**不依赖创建者存活**），
#     不是「委托给某个可能已消失的具现」（创建者一消失，归档又没人管了）。
#
# 取值空间（**有限、机械可判** —— 归档规则要据此做判断，不能有歧义）:
#
#   ``""``              未登记 —— 旧数据 / 尚无具现上下文的路径（显式留空，**不猜**）
#   ``"human"``         人类创建（本体无号）→ 归档**仍显式进行**（保持现状）
#   ``"timer"``         定时创建（定时路径尚无具现编号；接唤醒入口后改传真编号）
#   ``"<agent>#<N>"``   具现创建（本体 id + 号数）—— 与 ``avatar_queue.promoted_by`` 同款
#
# 🔴 为什么空串是**一条记录**（「未登记」）而不是「没写」：
#     归档规则必须能区分「人类创建 → 不自动归档」与「不知道 → 不敢归档」。
#     读方对 ``""`` 一律走**保守分支**（不动）。留空沉默 = 归档规则会误伤历史数据。
#
# 🔴 号数只在**本体内**唯一（``hostA·1号`` 与 ``hostB·1号`` 并存）⇒
#     光有号数无法定位归属，因此具现编号必须**带本体**：``<agent>#<N>``。

CREATOR_UNKNOWN = ""       # 未登记（不是「人类」也不是「定时」—— 无人认领）
CREATOR_HUMAN = "human"    # 人类创建（本体，无号）
CREATOR_TIMER = "timer"    # 定时创建（无具现编号 —— 见 D1）

#: 无具现编号的两个「非具现」创建者（v1.3 §三：human / timer）
NON_INCARNATION_CREATORS = (CREATOR_HUMAN, CREATOR_TIMER)


def incarnation_ref(agent: str, number: int) -> str:
    """具现编号的规范写法 ``<agent>#<N>``（唯一口径）。

    与 ``avatar_queue`` / ``avatar_lifecycle`` 写 ``promoted_by`` 的写法同款 ——
    「哪个本体的几号」是一个**跨模块复用**的标识，只应有一种拼法。
    """
    return f"{(agent or '').strip()}#{int(number)}"


def normalize_creator(value: "str | None", *, agent: str = "") -> str:
    """归一化创建归属取值（**机械归一，不做语义推断**）。

    - 空 → ``""``（未登记）
    - ``human`` / ``timer``（大小写不敏感）→ 规范小写
    - 纯数字（如 ``"2"``）→ ``"<agent>#2"`` —— 号数只在本体内唯一，必须补本体
      （``agent`` 也为空 ⇒ 无法定位归属 → 返回 ``""``）
    - 其余原样保留（调用方已给出 ``<agent>#<N>`` 形态，或自定义标记）
    """
    v = (value or "").strip()
    if not v:
        return CREATOR_UNKNOWN
    low = v.lower()
    if low in NON_INCARNATION_CREATORS:
        return low
    if v.isdigit():
        return incarnation_ref(agent, int(v)) if (agent or "").strip() else CREATOR_UNKNOWN
    return v


def is_incarnation_creator(value: str) -> bool:
    """是否「具现创建」（``<agent>#<N>`` 形态）· True when an incarnation owns it.

    归档规则（D4）据此回答「这条 Story 有没有一个**具现**创建者」——
    人类 / 定时 / 未登记都不算（它们各有各的规则，不能混进「具现创建」那一支）。
    """
    v = (value or "").strip()
    if not v or v in NON_INCARNATION_CREATORS:
        return False
    head, sep, tail = v.rpartition("#")
    return bool(sep and head.strip() and tail.isdigit())


# ══════════════════════════════════════════════════════════════════════
# 归档规则 · Auto-archive at delivery —— 「一次性 Story 交付后归档」（D4）
# ══════════════════════════════════════════════════════════════════════
#
# 裁定（v1.3 §三「归属决定归档」）:
#
#   - **唤醒具现创建** → **交付后自动归档**（创建者的作用到此结束）
#   - **定时创建**     → **事务结束后归档**（``per_run``；``singleton`` 例外见 §六 缺口 2）
#   - **人类创建**     → **仍显式归档**（保持现状，不动）
#   - **执行型具现（被指派去执行）** → 不管归档（不是它创建的，它无权终结）
#
# 🔑 判据是**两个维度** —— 单看创建归属不够（v1.3 §六 缺口 2 的结论）:
#
#     ① **创建归属**（本模块的 ``created_by_incarnation``）
#     ② **Story 的绑定模式**：是「**循环 Story**」（``singleton`` / ``window``，长存复用）
#        还是「**一次性 Story**」（``per_run`` / 具现创建）
#
#   ⇒ 循环 Story **不随单次交付归档** —— 365 天 = 一条 Story + 365 条轮次（v1.7 §二），
#     按轮归档会把「跨执行延续」的载体本身毁掉。
#
# 🔴 归档的**执行者**是框架，不是那个具现（v1.3 §五）——
#    所以这里读的是 Story 上的**归属记录**，**不去找创建者**（它可能早已消失）。
#
# 🔴 判不出来时**不动**（未登记 / 查无绑定记录 / 读库失败）:
#    误归档一条还在复用的 Story，比漏归档一条更贵 —— 保守分支是显式的判断，
#    不是「忘了写」。

#: 归档判据的机械取值 —— 进日志 / 供测试断言用（**不是** ``status`` 的取值）
ARCHIVE_REASON_INCARNATION = "incarnation-created"   # 具现创建 → 交付即归档
ARCHIVE_REASON_TIMER_ONESHOT = "timer-per-run"       # 定时的一次性 Story → 事务结束归档


def auto_archive_reason(created_by_incarnation: str, *, recurring: bool | None) -> str:
    """交付后是否该归档这条 Story —— **决策的唯一实现点** · The single decision point.

    Args:
        created_by_incarnation: Story 的创建归属（本模块列的取值空间）
        recurring: 是否**循环 Story**（``singleton`` / ``window``）
            - ``True``  —— 是循环 Story：**不随单次交付归档**
            - ``False`` —— 绑定记录在册且是一次性（``per_run``）
            - ``None``  —— **判不出来**（无绑定记录 / 读库失败）→ 保守不动

    Returns:
        ``""`` = **不归档**；非空 = 归档（值为机械判据，见 ``ARCHIVE_REASON_*``）。

    规则（顺序即优先级 —— 循环 Story 优先于一次性，因为「复用」是更强的约束）:

    1. 未登记 / 人类创建 → **不归档**（人类侧保持显式归档，v1.3 §二）
    2. 循环 Story（``recurring=True``）→ **不归档**（它要复用，v1.3 §六 缺口 2）
    3. 具现创建（``<agent>#<N>``）→ **归档**
    4. 定时创建（``timer``）+ **确知**一次性（``recurring=False``）→ **归档**
    5. 其余（含 ``timer`` 但判不出来）→ **不归档**（保守）
    """
    creator = (created_by_incarnation or "").strip()
    if not creator or creator.lower() == CREATOR_HUMAN:
        return ""
    if recurring is True:
        return ""
    if is_incarnation_creator(creator):
        return ARCHIVE_REASON_INCARNATION
    if creator.lower() == CREATOR_TIMER:
        return ARCHIVE_REASON_TIMER_ONESHOT if recurring is False else ""
    return ""


def auto_archive_delivered_story(story_id: str, *, recurring: bool | None) -> str:
    """交付后归档「一次性 Story」—— **执行的唯一实现点** · The single execution point.

    调**现成** :func:`archive_story`（v1.9 §一：这是「接一个触发点」，
    不是重新设计生命周期 —— ``archived`` 本来就是 ``status`` 的一个取值）。

    幂等：已经归档的 Story 不重复写（否则 ``archived_at`` 被反复刷新，
    那个时间戳就不再是「它是什么时候被了结的」）。

    Args:
        story_id: 交付的 Story
        recurring: 见 :func:`auto_archive_reason`

    Returns:
        归档原因（非空 = **本次真的归档了**）；``""`` = 未归档（不存在 / 判据不成立 / 已归档）。
    """
    sid = (story_id or "").strip()
    if not sid:
        return ""
    try:
        story = get_issue_opt(sid)
    except Exception:  # noqa: BLE001 - 库不可读 ⇒ 判不出来 ⇒ 不归档（由调用方留痕）
        return ""
    if story is None:
        return ""
    reason = auto_archive_reason(story.created_by_incarnation, recurring=recurring)
    if not reason:
        return ""
    if (story.status or "").strip() == "archived":
        return ""
    # 🚪 门禁（**阻断态**）在 archive_story 里统一问（唯一归档入口），这里只传发起面。
    #    已开闸项目不通过 ⇒ **不归档**、返回 ""（本次没有归档发生），不向上抛 ——
    #    自动归档是旁路，拦下是常态，不是异常。
    from shepherd.flow.gate import GateBlocked

    try:
        archive_story(sid, surface="db.auto_archive_delivered_story")
    except GateBlocked as exc:
        print(
            f"[flow.db] auto_archive_delivered_story: 门禁未放行，未归档 story={sid}: {exc}",
            flush=True,
        )
        return ""
    return reason


# ── DB connection ──

#: 路径来自**框架统一出口**（`paths.get_flow_db_path()`）—— 不再在本模块手拼
#: `~/.shepherd/data/flow.db`：默认值要跟着 `SHEPHERD_HOME` 走，否则会出现
#: 「记忆库/运行时库搬了、flow.db 没搬」的半迁移状态（半迁移是**静默**的）。
FLOW_DB_PATH = get_flow_db_path()
# Backward-compat: keep DB_PATH alias
DB_PATH = FLOW_DB_PATH

def _connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ── Schema ──

#: 本版本**运行时必需**的表 · Runtime-required tables of this release.
#:
#: 口径（本仓既定）：``flow.db`` 的表**不在启动时跑迁移文件**，而由本模块
#: ``ensure_schema()`` 幂等自愈（见 migrations/020 头注释与 install.sh 的 doctor
#: 说明）。``migrations/023`` / ``024`` / ``025`` 的建表 DDL 因此必须在**这里**
#: 有一份；``migrations/*.sql`` 保留为可审阅的契约与 repair 基线。
#:
#: 🔴 这张清单是「缺表」判据的**唯一真源**：``python -m shepherd.api --check``、
#:    ``scripts/install.sh doctor``（F3）与 ``ensure_schema`` 的补 DDL 闸门都读它。
#:    加表时**两处一起改**（迁移文件 + 这里），否则生产库会出现「静默缺表」——
#:    ``api/`` 起不来、``flow/commands.py`` 一调就 ``no such table``。
RUNTIME_REQUIRED_TABLES: tuple[str, ...] = (
    # 023_state_integrity.sql · 核心层（纯增量）
    "project_members",
    "pending_grants",
    "project_field_defs",
    # 项目版本（target version）：项目级实体 + Issue 目标关系。
    # 版本不是 Issue 上的单值字符串 —— 关系表保留换版本的历史。
    "project_versions",
    "issue_versions",
    "task_dependencies",
    "flow_phase_edges",
    # 036 阶段 4：联调 Gate 结论（只追加；空表 = 该 Issue 还没有结论，不是「没有 Gate」）
    "flow_gate_results",
    "task_claims",
    "runs",
    "git_identities",
    "pushed_commits",
    "delivery_manifests",
    "acceptance_tasks",
    "domain_events",
    "idempotency_keys",
    # 024_release_gate.sql · 可选层（表建出来 = 开关**数据**化；空表 = 全关）
    "gate_policy",
    "gate_tokens",
    # 025_api_keys.sql · 对外 API 凭据（只存哈希）
    "agent_keys",
    # 039_project_roles.sql · 项目角色 × 智能体 + 项目知识库元数据（纯增量）
    # 缺这两张表 ⇒ flow/project_store.py 一调就 no such table；角色解析与知识库
    # 绑定都会静默失效，所以纳入「缺表」判据（doctor / api --check 可见）。
    "project_agent_roles",
    "project_kb",
    # 043 · 审批单（A 类）。**与 flow.db 同库**：`approval/engine.py::default_db_path()`
    # 就是 `paths.get_flow_db_path()`。DDL 归审批引擎（`SCHEMA_SQL` + 补列），
    # flow.db 只请它自愈一次（`_ensure_approval_schema`）—— 列进这份清单的理由：
    # 缺了它「必需列全部就位」判据会在全新库上永远差一列（假红），而不列就会让
    # 老库（表在、列缺）的缺口看不见（假绿）。
    "approval_requests",
    # 072 · 0.8.0 · #213 · 审批作用域 always 授权表（`approval/grants.py` 建表；
    # `_ensure_approval_schema` 请引擎自愈时一并落地）。缺表 ⇒ always grant
    # 查不到（lookup 失败按「没有 grant」照常发卡）—— 缺表判据要能提前看见。
    "approval_grants",
    # 044 · 子智能体分支与可恢复运行（docs/design/agent-branches.md）
    "agent_branches",
    "agent_runs",
    "agent_branch_merges",
    "agent_attempts",
    "agent_checkpoints",
    "agent_effects",
    "agent_events",
    # 046 · 子 run 终态 / waiting 的父 run 唤醒收件箱（0.3.0 S2c）
    "agent_wake_inbox",
    # 047 · run 指令消息（checkpoint 边界投递 + worker ack）（0.3.0 S2c2）
    "agent_run_messages",
    # 052 · 项目级 Task 序列（0.4.0 · #246/#283：task_key 的取号账本）
    "project_task_seq",
    # 065 · 0.6.0 / #326 · task_key 受审计改号的瞬时守卫表（缺它 ⇒ rekey_task 会 no such table）
    "task_key_rekey_guard",
    # 054 · Issue 级门禁结论（0.4.0 · Review / QA；只追加，快照变化让旧结论失效）
    "issue_gate_results",
    # 059 · 内核事件订阅定义（0.5.0 · #317 4B；只存策略，不存投递游标 / 通道目标）
    "event_subscriptions",
    # 062 · 0.6.0 / #407 M1a · 全局状态 / 角色 / 迁移策略数据模型（workflow foundation）
    # 缺任一张 ⇒ 策略解析 / issue_roles 读取会 no such table，所以纳入「缺表」判据。
    "workflow_statuses",
    "workflow_roles",
    "workflow_role_presets",
    "workflow_policies",
    "workflow_transitions",
    "workflow_transition_roles",
    "project_workflow_bindings",
    "issue_roles",
    # 066 · 0.6.0 / #419 · 项目 × 全局自定义角色启用选择（缺表 ⇒ 读 helper 退化为「未启用」= 全量可用）
    "project_role_selections",
    "project_role_selection_items",
    # 067 · 0.7.0 / #432 M0 · 事件自动化基础层（规则 / 终态 run log / runner 游标与租约）
    "automation_rules",
    "automation_runs",
    "automation_runner_state",
    "automation_runner_lease",
    # 068 · 0.7.1 / #260 M1 · 自定义字段 v3：全局定义 + 项目选择 + 值 + 事件（五表）
    # 缺任一张 ⇒ 读 helper / API 一调就 no such table，所以纳入「缺表」判据。
    "field_defs",
    "field_values",
    "field_events",
    "project_field_selections",
    "project_field_selection_items",
    # 070 · 0.7.2 · 项目 Sprint（时间承诺轴）：Sprint 实体 + Issue ↔ Sprint 成员关系
    # 缺任一张 ⇒ 写命令 / 读模型一调就 no such table，所以纳入「缺表」判据。
    "project_sprints",
    "issue_sprints",
)

#: 新增列的声明（表, 列, DDL）—— 023 / 026 / 037 的增量。
#: 新库由上方 ``CREATE TABLE`` 直接带列；老库走 ``ALTER TABLE ADD COLUMN``。
_RUNTIME_COLUMN_DDL: tuple[tuple[str, str, str], ...] = (
    # 023
    ("issues", "revision", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "project_id", "TEXT NOT NULL DEFAULT ''"),
    ("flow_tasks", "revision", "INTEGER NOT NULL DEFAULT 0"),
    ("flow_tasks", "metadata", "TEXT NOT NULL DEFAULT '{}'"),
    ("flow_tasks", "verified_delivery_id", "TEXT NOT NULL DEFAULT ''"),
    # 035（进度日志的完成度：``write_progress_log()`` 的幂等分支要读这一列；
    # 老库没有它 ⇒ 第二次同 (task, status, summary) 写入炸 IndexError）
    ("flow_progress_log", "progress_pct", "INTEGER NOT NULL DEFAULT 0"),
    # 026（deleted_at_ms 可空 —— 与迁移逐列一致；非空 = 已软删）
    ("issues", "deleted_at_ms", "INTEGER"),
    ("issues", "archived_override_reason", "TEXT NOT NULL DEFAULT ''"),
    # 030（归属适配：验收独立性判据的责任主体；存量行默认空串 = 未登记，fail closed）
    ("agent_keys", "owner_uid", "TEXT NOT NULL DEFAULT ''"),
    # 040（归属 P1：凭据记住签发时的绑定 revision。存量行 0 = 本列存在之前签发
    # ⇒ 运行时 gate 判 authz_stale，reconcile 路径是重新申请绑定 + 重新铸造）
    ("agent_keys", "authz_revision", "INTEGER NOT NULL DEFAULT 0"),
    # 031（实例固定模板版本：绑定时刻的快照；存量行默认空串 = 老行，读侧标 legacy）
    ("issue_flow_bindings", "flow_version", "TEXT NOT NULL DEFAULT ''"),
    ("issue_flow_bindings", "flow_digest", "TEXT NOT NULL DEFAULT ''"),
    # Gate 声明快照（绑定时刻）：空串 = 老行没有快照，读侧按 digest 反查或标 unversioned
    ("issue_flow_bindings", "flow_gates_json", "TEXT NOT NULL DEFAULT ''"),
    # 036（绑定主次模型：唯一主 Flow + 按作用域挂 Sub Flow）
    # 存量行一律空串 = **未分类**（fail-closed：空串不参与任何 active 判定），
    # 由 :func:`_migrate_flow_binding_roles` 机械回填成 primary/issue/active/legacy。
    # 🔴 不给默认值 'primary'/'active'：那样老库 ALTER 的瞬间就会凭空产生
    #    「重复主 Flow」，唯一索引建不起来 —— 分类必须是**显式的迁移动作**。
    ("issue_flow_bindings", "binding_role", "TEXT NOT NULL DEFAULT ''"),
    ("issue_flow_bindings", "scope_kind", "TEXT NOT NULL DEFAULT ''"),
    ("issue_flow_bindings", "scope_id", "TEXT NOT NULL DEFAULT ''"),
    ("issue_flow_bindings", "state", "TEXT NOT NULL DEFAULT ''"),
    ("issue_flow_bindings", "origin", "TEXT NOT NULL DEFAULT ''"),
    ("issue_flow_bindings", "superseded_at_ms", "INTEGER"),

    # 033（Issue 类型：story / bug；存量行 = story）
    ("issues", "type", "TEXT NOT NULL DEFAULT 'story'"),
    ("issues", "issue_key", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "issue_number", "INTEGER NOT NULL DEFAULT 0"),
    # 034（项目级 Issue 编号：项目 KEY）
    ("projects", "project_key", "TEXT NOT NULL DEFAULT ''"),
    # 项目运行模式（solo 个人 / team 协作）：存量行默认 solo（= 既有行为）。
    # 🔴 这里**不带 CHECK**：SQLite 的 ALTER TABLE ADD COLUMN 只补列、不重跑表级
    #    约束 ⇒ 老库永远拿不到 CHECK。合法值由 projects.py 写入时校验、
    #    reads._project_row 读时兜底（非法/缺失 ⇒ solo），两处都在应用层。
    ("projects", "operating_mode", "TEXT NOT NULL DEFAULT 'solo'"),
    # 041（项目工作区模式：integrated 有工程 / none 管理型项目无工程）。
    # 存量行该值由 :func:`_migrate_project_workspace_mode` 按**事实**一次性回填：
    # 建列默认的 'integrated' 只保证「列在」，不声称任何项目真的有路径。
    # 🔴 同样**不带 CHECK**（理由同 operating_mode：ALTER TABLE 只补列、不重跑表级
    #    约束）⇒ 合法值由 projects.py 写入时校验、读侧兜底（非法/缺失 ⇒ integrated）。
    ("projects", "workspace_mode", "TEXT NOT NULL DEFAULT 'integrated'"),
    # 042（项目显示名：可变的「人看的名字」，与稳定引用键 name 分开）。
    # 空串 = 没设显示名 ⇒ 显示侧回落到 name（读侧兜底，不写回填值）。
    # 🔴 不给唯一索引：显示名允许重复（它不是引用键，不参与查找/路由）。
    ("projects", "display_name", "TEXT NOT NULL DEFAULT ''"),
    # 049（0.3.0 · S2e1 · 项目级 post-rebase 复核策略：目标分支在验收后移动过时
    # 是否要求跑 post-rebase 验证）。默认 required（fail closed）。
    # 🔴 同样**不带 CHECK**（理由同 operating_mode / workspace_mode）：合法值由
    #    projects.py 写入时校验、读侧兜底（非法/缺失 ⇒ required）。
    ("projects", "rebase_revalidation", "TEXT NOT NULL DEFAULT 'required'"),
    # 043（审批人显示名：机器键 decided_by 之外的第二列「名字快照」）。
    # 空串 = 本列存在之前的老行 ⇒ 渲染侧按 decided_by 实时解析，不假装知道。
    # 🔴 表由 ``approval/engine.py`` 的 ``CREATE TABLE`` 建；这里只在**表已存在**
    #    时补列（``_ensure_state_integrity_schema`` 的 ``if columns`` 闸门挡住
    #    「表还没建 ⇒ 直接 ADD COLUMN」）。三处同一 DDL：
    #    approvals 的 SCHEMA_SQL / 本行 / ``migrations/043_approval_decided_by_name.sql``。
    ("approval_requests", "decided_by_name", "TEXT NOT NULL DEFAULT ''"),
    # 071（0.8.0 · #405 · 审批人规范人类 uid 快照：决策时解析到的 canonical uid）。
    # 空串 = 未解析 / 机器键 / 歧义 —— 老行**不回填**（不按今天的链接改写当时的证据）。
    # 🔴 表由 ``approval/engine.py`` 建；四处同一 DDL：
    #    engine SCHEMA_SQL / _ensure_schema_on / 本行 /
    #    ``migrations/071_approval_decided_by_uid.sql``。
    ("approval_requests", "decided_by_uid", "TEXT NOT NULL DEFAULT ''"),
    # 072（0.8.0 · #213 · 审批作用域）：人类对这张卡的作用域选择（once / session /
    # always；老行默认 'once' = 当时语义，不回填）。纯增量列，无 CHECK（合法值由
    # approval/engine.py::resolve 校验、读侧缺列 / 脏值兜底 once）。
    # 🔴 表由 ``approval/engine.py`` 建；四处同一 DDL：engine SCHEMA_SQL /
    #    _ensure_schema_on / 本行 / ``migrations/072_approval_grants.sql``。
    ("approval_requests", "scope", "TEXT NOT NULL DEFAULT 'once'"),
    # 032（执行侧自报的工作区标识；存量行默认空串 = 没申报过，读侧如实返回空串）
    ("runs", "workspace_id", "TEXT NOT NULL DEFAULT ''"),
    # 036 · 阶段 3（阶段图的两条非图元数据；存量行默认 = 「无并行批次 / 汇合口径 all」）
    ("flow_phases", "parallel_group", "TEXT NOT NULL DEFAULT ''"),
    ("flow_phases", "join_policy", "TEXT NOT NULL DEFAULT 'all'"),
    # 061（0.5.3 · #401 Phase 标题可编辑）：Phase 的乐观锁版本号。
    # 🔴 与 ``flow_tasks.revision`` 同构（023 那条只声明在本清单、不写进 CREATE TABLE
    #    ⇒ 新鲜库与老库都由这条 ALTER 补列，列序一致）。
    #    默认 **1**（新建阶段即 1；第一次编辑成功后 reconcile 到 2）——
    #    客户端一律以读面给的值为准，不假定 0 起点。
    ("flow_phases", "revision", "INTEGER NOT NULL DEFAULT 1"),

    # 037（生命周期基座：完成策略快照 + 角色/时间留痕，见
    # docs/design/work-item-status-and-roles.md §8.1）
    # 🔴 存量行一律**留空**：空串 = 未快照 / 未登记，读面如实返回，不按今天的
    #    项目模式倒推历史策略（那会把在途工作项的策略凭空改写）。
    #    ``completion_policy`` 这里**不带 CHECK** 与 ``projects.operating_mode``
    #    同理：SQLite 的 ALTER TABLE 只补列、不重跑表级约束 ⇒ 老库永远拿不到
    #    CHECK；合法值由 ``flow/lifecycle_policy.py`` 写入时保证、读侧兜底。
    ("issues", "lifecycle_version_id", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "completion_policy", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "reporter_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "creator_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "assigner_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "verifier_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "assigned_at_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "resolved_at_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "verified_at_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "refused_at_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "closed_at_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "reopen_count", "INTEGER NOT NULL DEFAULT 0"),
    # 归档留痕：``archived_at`` 是既有列（生命周期），这两列补「谁、为什么」
    ("issues", "archive_reason", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "archived_by", "TEXT NOT NULL DEFAULT ''"),
    # 037 卡 2（生命周期收尾）：归档记录**原始状态**，完成确认记录**证据引用**。
    # 🔴 存量行留空：空串 = 历史归档行（读面标 legacy_archived，不猜成 done），
    #    以及「确认时没有附证据」——两者都不伪造。
    ("issues", "archived_from_status", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "verification_evidence", "TEXT NOT NULL DEFAULT ''"),
    # 045（分支环境配方与指纹：``baseline`` / ``pending`` / ``verified`` /
    # ``failed`` / ``drift``）。存量行默认 ``baseline`` = 无 recipe（可 claim），
    # 与「045 之前没有 recipe 声明」的事实一致；指纹列为空对象，首次 claim /
    # env:verify 时按 baseline 回填（只读语义：回填后不再改写）。
    # 🔴 不给 CHECK：ALTER TABLE ADD COLUMN 只补列、不重跑表级约束 ⇒ 老库拿不到
    #    CHECK；合法值由 ``flow/agent_branch_env.py`` 写入前校验、读侧兜底。
    ("agent_branches", "env_state", "TEXT NOT NULL DEFAULT 'baseline'"),
    ("agent_branches", "env_fingerprint_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("agent_branches", "env_verified_at_ms", "INTEGER"),
    # 048（handoff manifest 结构化正文；存量行默认空对象 = 048 之前未存结构化 manifest）
    ("delivery_manifests", "manifest_json", "TEXT NOT NULL DEFAULT '{}'"),
    # 051（0.4.0 · First Owner 第一责任人：首个领取该 Issue 任意 Task 的人）。
    # 🔴 写入即不可变：空串 / 0 = 尚未有人领取（历史行如实缺，读面不猜、不回填）。
    #    这两列**只**在本清单声明（不写进 ``CREATE TABLE issues``）：新鲜库与老库
    #    都靠本条 ALTER 补列 ⇒ 两侧列序一致（都在 ``issues`` 末尾，升级窗口测试守住）。
    ("issues", "first_owner_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "first_owner_at_ms", "INTEGER NOT NULL DEFAULT 0"),
    # 052（0.4.0 · #246/#283 Task 标识）：task_key = 项目内可读编号（NULL = 未发号：
    #   ``task_key_mode=off`` 或存量行）；project_id 从所属 Issue 复制，唯一索引按
    #   (project_id, task_key) 约束已发号的行。两列只在本清单声明（不进 CREATE TABLE
    #   flow_tasks）：新鲜库与老库列序一致，升级窗口测试守住。
    ("flow_tasks", "task_key", "TEXT"),
    ("flow_tasks", "project_id", "TEXT NOT NULL DEFAULT ''"),
    # 052 · 项目级 Task 编号设置（默认 ON：task_key_mode=auto / prefix=T / padding=3 /
    #   task_required=1）。🔴 同样**不带 CHECK**（理由同 operating_mode：ALTER TABLE 只补列、
    #   不重跑表级约束）⇒ 合法值由 flow/task_keys.py 写入时校验、读侧 *_of 兜底。
    ("projects", "task_key_mode", "TEXT NOT NULL DEFAULT 'auto'"),
    ("projects", "task_key_prefix", "TEXT NOT NULL DEFAULT 'T'"),
    ("projects", "task_key_padding", "INTEGER NOT NULL DEFAULT 3"),
    ("projects", "task_required", "INTEGER NOT NULL DEFAULT 1"),
    # 057（0.4.4 · #359 task_key 去掉批次段）：项目设置 task_key_batch_segment（默认 1 = ON，
    #   旧格式 ``T-00-001``；0 ⇒ ``{prefix}-{seq:0{padding}d}``，无批次段、不进位）。
    #   🔴 不带 CHECK（理由同 operating_mode）；合法值由 flow/task_keys.py 写侧校验、
    #   读侧 task_key_batch_segment_of 兜底（缺列 / 脏值 ⇒ True = 旧格式）。
    ("projects", "task_key_batch_segment", "INTEGER NOT NULL DEFAULT 1"),
    # 053（0.4.0 · #284 Task 生命周期）：项目开关「最后一个 Task 收口时自动
    #   in_progress -> resolved」。默认 **ON**（1）；仍只在 Issue 为 in_progress 且
    #   require_resolution_ready() 通过时由系统触发，被 gate 阻塞则保持 in_progress。
    #   🔴 不带 CHECK（理由同 operating_mode）；合法值由 flow/task_lifecycle.py 写侧
    #   校验、读侧 auto_resolve_on_last_task_of 兜底（缺列 / 脏值 ⇒ 默认 ON）。
    ("projects", "auto_resolve_on_last_task", "INTEGER NOT NULL DEFAULT 1"),
    # 054（0.4.0 · Issue 级 Review / QA 门禁）：Reviewer / QA 两个**显式槽位** +
    #   Issue 级门禁策略覆盖（inherit / require / skip；默认 inherit = 跟随项目开关）。
    #   🔴 不引入通用 issue_roles 表（设计 §2.2）；两槽位不进 ROLE_ORDER、不授予权限。
    #   🔴 不带 CHECK（理由同 operating_mode）：合法值由 flow/issue_gates.py 写侧校验、
    #      读侧 *_of 兜底（缺列 / 脏值 ⇒ inherit / 空串）。
    ("issues", "reviewer_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "qa_uid", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "review_policy", "TEXT NOT NULL DEFAULT 'inherit'"),
    ("issues", "qa_policy", "TEXT NOT NULL DEFAULT 'inherit'"),
    # 055（0.4.0 · 卡 7 项目级门禁开关）：Review / QA 默认 **OFF**（0）—— 与 054 的
    #   默认关闭口径一致（既有 resolved -> done 行为不变）；maintainer / owner 经
    #   PATCH /v1/projects/{projectId} 维护。🔴 不带 CHECK（理由同 operating_mode）；
    #   读侧 project_switch_of / project_switch_on 对缺列 / 脏值一律兜底为 False。
    ("projects", "review_required", "INTEGER NOT NULL DEFAULT 0"),
    ("projects", "qa_required", "INTEGER NOT NULL DEFAULT 0"),
    # 056（0.4.0 · 卡 8 / #267 Issue 业务线分类）：单值分类 key + 绑定时刻的定义摘要。
    #   business_line_key —— 定义仍跨项目复用（仓库 YAML 分层），这里只记「归到哪条线」；
    #     空串 = 未分类（历史行与未命中的消息**都不写**，不伪造）。
    #   business_line_digest —— 绑定那一刻单条定义的内容指纹（``definition_digest``，sha256
    #     前 16 位）：审计用快照，**读侧不现算、不追溯**（定义事后改了老 Issue 也不变）。
    #   两列只在本清单声明（不进 CREATE TABLE issues）：新鲜库与老库列序一致，升级窗口守住。
    ("issues", "business_line_key", "TEXT NOT NULL DEFAULT ''"),
    ("issues", "business_line_digest", "TEXT NOT NULL DEFAULT ''"),
    # 058（0.5.0 · #314 / #315 run 终态字段）：``stop-confirm`` 一次写入的结果三元组。
    #   outcome —— unknown / succeeded / failed / cancelled（默认 unknown：旧行与旧客户端
    #     不写 ⇒ 不按 Task 状态猜成功或失败）；
    #   result_summary —— 可选短摘要（默认空串；长度与密钥模式由命令层校验，**不进事件**）；
    #   error_code —— 可选稳定错误码（默认空串）。
    #   🔴 不带 CHECK（理由同 operating_mode / task_key_batch_segment：ALTER TABLE 只补列、
    #   不重跑表级约束）⇒ 合法性由 commands.confirm_stop 写侧校验、读侧缺列 / 脏值兜底。
    #   三列同时也在 CREATE TABLE runs 的表尾声明（新鲜库建表即带；老库由这里的 ALTER 追加，
    #   两处列序一致 ⇒ 升级窗口的新鲜/升级形状比对成立）。
    ("runs", "outcome", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("runs", "result_summary", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "error_code", "TEXT NOT NULL DEFAULT ''"),
    # 060（0.5.1 · #378 claim 身份策略）：
    #   projects.claim_identity —— agent（默认，旧行为）/ owner（责任单位 = 智能体 owner）。
    #   task_claims.on_behalf_uid —— owner 代领时的责任 owner 快照（agent 模式为空串）。
    #   🔴 不带 CHECK（理由同 operating_mode）：合法值由 flow/claim_identity.py 写侧校验、
    #   读侧 claim_identity_of / _row_text 缺列兜底（agent / 空串）。
    #   task_claims.on_behalf_uid 同时写在 CREATE TABLE task_claims 表尾（新鲜库建表即带；
    #   老库由这里的 ALTER 追加，两处列序一致 ⇒ 升级窗口的新鲜/升级形状比对成立）。
    ("projects", "claim_identity", "TEXT NOT NULL DEFAULT 'agent'"),
    ("task_claims", "on_behalf_uid", "TEXT NOT NULL DEFAULT ''"),
    # 062（0.6.0 / #407 M1a · 全局状态 / 角色 / 迁移策略数据模型）：
    #   issues.workflow_policy_key —— Issue 创建时解析出的策略 key（默认内置策略 'default'；
    #     存量 Issue 回填 'default'，不改 issues.status 既有值）。
    #   flow_tasks.role_key —— Task 角色（默认 'handler' = 0.5.4 的「经办人」；为业务线 flow 预留）。
    #   🔴 不带 CHECK（理由同 operating_mode）：合法值由写侧校验 / 读侧兜底（缺列 ⇒ 默认值）。
    #   两列只在本清单声明（不进 CREATE TABLE issues / flow_tasks）：新鲜库与老库列序一致，
    #   升级窗口测试守住。
    ("issues", "workflow_policy_key", "TEXT NOT NULL DEFAULT 'default'"),
    ("flow_tasks", "role_key", "TEXT NOT NULL DEFAULT 'handler'"),
    # 063（0.6.0 · #408 claim 租约过期开关）：项目级 claim_lease_expiry —— off（默认，
    #   claim 不因 lease 到期被任何无关命令隐式转 expired，释放只走显式命令）/ lazy（保留
    #   0.6.0 之前的懒清理行为，仅显式 opt-in 的项目启用）。
    #   🔴 不带 CHECK（理由同 operating_mode：ALTER TABLE 只补列、不重跑表级约束）；
    #   合法值由 flow/claim_lease_expiry.py 写侧校验、读侧 claim_lease_expiry_of 兜底
    #   （缺列 / 脏值 ⇒ off）。本清单与迁移 063 逐列一致（新鲜库与老库列序一致）。
    ("projects", "claim_lease_expiry", "TEXT NOT NULL DEFAULT 'off'"),
    # 064 · #269 · 版本发布守卫：记录发布者 / 强制发布者与原因 / 发布时目标 Issue 快照。
    # 默认空串 = 尚未通过 release 动作发布（老行不回填，保持「未发布」语义）。
    # 与迁移 064 逐列一致（列序放在表尾：老库由 ALTER 追加，新鲜库同序）。
    ("project_versions", "released_by", "TEXT NOT NULL DEFAULT ''"),
    ("project_versions", "release_forced_by", "TEXT NOT NULL DEFAULT ''"),
    ("project_versions", "release_reason", "TEXT NOT NULL DEFAULT ''"),
    ("project_versions", "release_snapshot_json", "TEXT NOT NULL DEFAULT ''"),
    # 069 · #461-A · 分身具现 ↔ 真实 runtime 会话（默认空串 = 未知；历史行不回填）。
    # 与迁移 069 逐列一致（列序放在表尾：老库由 ALTER 追加，新鲜库同序）。
    ("avatar_incarnations", "gateway_session_id", "TEXT NOT NULL DEFAULT ''"),
    # 070 · 0.7.2 · 项目 Sprint 开关：projects.sprint_mode —— off（默认，写命令 403
    #   sprint_disabled，读面照常）/ on（显式 opt-in）。不加 CHECK（理由同
    #   claim_lease_expiry：合法值由 flow/sprints.py 写侧校验、读侧 sprint_mode_of 兜底，
    #   缺列 / 脏值 ⇒ off）。本清单与迁移 070 逐列一致（新鲜库与老库列序一致）。
    ("projects", "sprint_mode", "TEXT NOT NULL DEFAULT 'off'"),
    # 074 · 0.8.3 / #510 M1 · 门禁判定人模式（策略级两列：review / qa，
    #   默认 independent = 今天行为）+ 门禁结论审计快照三列（来源 / 当时模式 / 是否同一
    #   责任主体；默认 slot / independent / 0 = 老结论行按显式槽位解释）。只加列零回填，
    #   与迁移 074 逐列同序一致（新鲜库与老库列序一致）。
    ("workflow_policies", "review_decider_mode", "TEXT NOT NULL DEFAULT 'independent'"),
    ("workflow_policies", "qa_decider_mode", "TEXT NOT NULL DEFAULT 'independent'"),
    ("issue_gate_results", "decider_source", "TEXT NOT NULL DEFAULT 'slot'"),
    ("issue_gate_results", "decider_mode", "TEXT NOT NULL DEFAULT 'independent'"),
    ("issue_gate_results", "self_decided", "INTEGER NOT NULL DEFAULT 0"),
    # 075 · 0.8.3 / #434 M1 · 门禁结论 provenance：'gate'（门禁位置上的真实判定，
    #   含 skipped）/ 'late'（done 之后经 late-verdicts 端点补记的 pass）。存量行
    #   默认 'gate' = 今天的真实结论；读侧缺列 / 脏值 fail closed ⇒ gate。
    ("issue_gate_results", "verdict_origin", "TEXT NOT NULL DEFAULT 'gate'"),
)

#: 044 泛化列（``delivery_manifests`` / ``acceptance_tasks``）—— **不**走 ALTER：
#: 这两张表由 ``_ensure_agent_branch_schema()`` 整表重建带出（改表级 CHECK / 可空性
#: 只能重建）。这里只把它们登记进「必需列」清单，供 doctor / ``--check`` 盘缺口。
_GENERALIZED_SCHEMA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("delivery_manifests", "source_kind"),
    ("delivery_manifests", "agent_run_id"),
    ("delivery_manifests", "branch_id"),
    ("delivery_manifests", "base_commit"),
    ("delivery_manifests", "snapshot_commit"),
    ("delivery_manifests", "head_commit"),
    ("delivery_manifests", "patch_digest"),
    ("delivery_manifests", "env_fingerprint_json"),
    ("delivery_manifests", "context_delta_ref"),
    ("acceptance_tasks", "assignee_kind"),
    ("acceptance_tasks", "assignee_ref"),
    ("acceptance_tasks", "grant_json"),
)

#: 本版本**运行时必需**的列（由 :data:`_RUNTIME_COLUMN_DDL` 派生 + 044 泛化列）。
RUNTIME_REQUIRED_COLUMNS: tuple[tuple[str, str], ...] = tuple(
    (table, column) for table, column, _ in _RUNTIME_COLUMN_DDL
) + _GENERALIZED_SCHEMA_COLUMNS


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """表的列名集合（``PRAGMA table_info``；表不存在 ⇒ 空集，不抛）。"""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """:func:`_table_columns` 的公开别名（跨模块判断「这一列在不在」用它，别摸下划线）。"""
    return _table_columns(conn, table)


def _missing_runtime_schema(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """在**已打开的连接**上盘点缺哪些本版本必需的表/列。

    表都没有时**只报表**（不重复报它的列 —— 一条缺失不拆成两条）。
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    missing_tables = [name for name in RUNTIME_REQUIRED_TABLES if name not in tables]
    missing_columns = [
        f"{table}.{column}"
        for table, column in RUNTIME_REQUIRED_COLUMNS
        if table in tables and column not in _table_columns(conn, table)
    ]
    return {"missing_tables": missing_tables, "missing_columns": missing_columns}


def missing_runtime_schema(db_path: str | None = None) -> dict[str, Any]:
    """**只读**盘点 flow.db：本版本必需的表/列缺哪些 · Read-only runtime schema audit.

    给 ``doctor`` 与 ``--check`` 用 —— 「缺表」必须在**启动前**可见，而不是等到
    ``api/`` 起不来或 ``flow/commands.py`` 抛 ``no such table`` 才发现。

    只读纪律（与 doctor 同款）：库旁没有 ``-wal`` ⇒ 用 ``immutable=1``（读数精确、
    不建副文件）；有 ``-wal`` ⇒ 写者在场，用 ``mode=ro``（副文件本已存在）。
    **绝不**用默认 ``connect()`` —— 那会在路径缺失时创建一个空库。

    Returns:
        ``{"db", "exists", "missing_tables", "missing_columns", "error"}``。
        库不存在 ⇒ ``exists=False`` 且两个缺失清单为空（「没有库」不是「缺表」）。
    """
    path = str(db_path or DB_PATH)
    report: dict[str, Any] = {
        "db": path,
        "exists": os.path.exists(path),
        "missing_tables": [],
        "missing_columns": [],
        "error": "",
    }
    if not report["exists"]:
        return report
    uri = f"file:{path}?mode=ro"
    if not os.path.exists(f"{path}-wal"):
        uri += "&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        report["error"] = str(exc)
        return report
    try:
        report.update(_missing_runtime_schema(conn))
    except sqlite3.Error as exc:  # noqa: BLE001 - 盘不出结论就如实报，不猜「齐了」
        report["error"] = str(exc)
    finally:
        conn.close()
    return report


def _migrate_issue_table_names(conn: sqlite3.Connection) -> None:
    """把 story 时代的表名改成 issue 时代（幂等，先于任何 CREATE TABLE 执行）。

    SQLite 的 ``ALTER TABLE ... RENAME TO`` 会自动改写子表外键、索引与触发器里的引用
    （3.25+，默认 ``legacy_alter_table=OFF``）。旧库只在这里搬一次；
    新库没有旧表，函数直接跳过。
    """
    renames = (
        ("flow_stories", "issues"),
        ("story_flow_bindings", "issue_flow_bindings"),
        ("story_project_bindings", "legacy_story_project_bindings"),
        ("story_approvals", "issue_approvals"),
        ("story_phase_approvals", "issue_phase_approvals"),
        ("story_triggers", "issue_triggers"),
        ("story_owner_log", "issue_owner_log"),
    )
    existing = {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    for old, new in renames:
        if old in existing and new not in existing:
            conn.execute(f'ALTER TABLE "{old}" RENAME TO "{new}"')


#: 含 ``story_id`` 列的表（第三步：列名 story_id → issue_id）。
_ISSUE_ID_COLUMN_TABLES = (
    "flow_phases", "flow_tasks", "flow_progress_log",
    "flow_bugs",  # 仅旧库可能仍存在；新库不再建表
    "gate_tokens", "avatar_incarnations", "avatar_queue", "avatar_handoff",
    "avatar_wake_tree", "avatar_wake_refusals",
    "issue_approvals", "issue_phase_approvals", "issue_flow_bindings",
    "issue_triggers", "issue_owner_log", "legacy_story_project_bindings",
)


def _migrate_issue_column_names(conn: sqlite3.Connection) -> None:
    """把子表的 ``story_id`` 列改名为 ``issue_id``（幂等，先于 DDL 执行）。

    SQLite 3.25+ 的 ``RENAME COLUMN`` 会同步改写索引、触发器、外键里的列引用。
    只在旧列存在且新列不存在时执行，新库直接跳过。
    """
    for table in _ISSUE_ID_COLUMN_TABLES:
        cols = {
            str(r[1])
            for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        if not cols:
            continue
        old_col = "story_" + "id"  # 拆开写：避免批量改名脚本误伤迁移本身
        if old_col in cols and "issue_id" not in cols:
            conn.execute(
                f'ALTER TABLE "{table}" RENAME COLUMN {old_col} TO issue_id'
            )


def _migrate_issue_parent_column(conn: sqlite3.Connection) -> None:
    """给旧库补 ``issues.parent_issue_id``（幂等；新库由 CREATE TABLE 带上）。

    不用外键：父工作项删除时不应连带删除子项；由命令层校验「同一项目、存在」。
    """
    cols = {
        str(r[1])
        for r in conn.execute('PRAGMA table_info("issues")').fetchall()
    }
    if cols and "parent_issue_id" not in cols:
        conn.execute(
            "ALTER TABLE issues ADD COLUMN parent_issue_id TEXT NOT NULL DEFAULT ''"
        )


#: 065（0.6.0 · #326）守卫表 DDL —— 与 ``migrations/065_task_key_rekey.sql`` 逐字一致。
_TASK_KEY_REKEY_GUARD_DDL = (
    "CREATE TABLE IF NOT EXISTS task_key_rekey_guard ("
    " task_id TEXT PRIMARY KEY,"
    " actor_uid TEXT NOT NULL DEFAULT '',"
    " reason TEXT NOT NULL DEFAULT '',"
    " created_at_ms INTEGER NOT NULL DEFAULT 0)"
)

#: 065（0.6.0 · #326）不可变触发器（带守卫例外）—— 与迁移 065 逐字一致。
_TASK_KEY_IMMUTABLE_TRIGGER_SQL = """CREATE TRIGGER trg_task_key_immutable
BEFORE UPDATE OF task_key ON flow_tasks
WHEN (OLD.task_key IS NOT NULL AND NEW.task_key IS NULL)
   OR (OLD.task_key IS NOT NULL AND NEW.task_key IS NOT OLD.task_key
       AND NOT EXISTS (SELECT 1 FROM task_key_rekey_guard WHERE task_id = OLD.id))
BEGIN
    SELECT RAISE(ABORT, 'task_key_immutable');
END"""


def ensure_task_key_rekey_schema(conn: sqlite3.Connection) -> None:
    """065（0.6.0 · #326）：task_key 受审计改号的守卫表 + 重建不可变触发器。

    守卫表 ``task_key_rekey_guard`` 是**瞬时**表（正常恒为空）：受审计改号在同一事务里
    INSERT 守卫 → UPDATE ``task_key`` → DELETE 守卫，触发器只在那行守卫存在时放行。

    - 触发器必须**重建**而不是 ``CREATE TRIGGER IF NOT EXISTS``：052 的旧谓词
      （值 → 别的 / 清空一律 abort）在既有库上已经存在，IF NOT EXISTS 会静默留着旧版本。
    - 健康库只读两条 ``sqlite_master``（守卫表在 + 触发器 SQL 提到守卫表）⇒ 零写不拿锁。
    - ``UPDATE … SET task_key = NULL`` 即使有守卫行也被拦（本版不支持清空为 NULL）。
    """
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_key_rekey_guard'"
    ).fetchone()
    trigger_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_task_key_immutable'"
    ).fetchone()
    trigger_sql = str(trigger_row[0] or "") if trigger_row is not None else ""
    if table is not None and "task_key_rekey_guard" in trigger_sql:
        return
    if table is None:
        conn.execute(_TASK_KEY_REKEY_GUARD_DDL)
    conn.execute("DROP TRIGGER IF EXISTS trg_task_key_immutable")
    conn.execute(_TASK_KEY_IMMUTABLE_TRIGGER_SQL)


def ensure_schema(path: str | None = None, *, check_baseline: bool = True) -> None:
    """幂等建表 / 补列 / 迁移 flow.db。

    升级闸门：``check_baseline`` 为真（**生产默认**）时，在**任何 DDL 之前**调用
    :func:`shepherd.schema_baseline.check_flow_schema_supported`：``fresh`` /
    ``supported`` 照旧建库 / 升级；``unsupported`` / ``unknown`` 立即抛
    :class:`~shepherd.schema_baseline.SchemaUnsupportedError`（错误码
    ``schema_unsupported``），不会建表、补列、建索引，库 schema 完全不变。

    ``check_baseline=False`` 是**仅测试 / 内部**的显式 opt-out（构造极简旧表 fixture
    测试 ALTER 分支时使用）；没有环境变量绕过开关。
    """
    if check_baseline:
        from shepherd.schema_baseline import check_flow_schema_supported

        check_flow_schema_supported(os.path.expanduser(str(path or DB_PATH)))
    conn = _connect(path)
    _migrate_issue_table_names(conn)
    _migrate_issue_column_names(conn)
    _migrate_issue_parent_column(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS issues (
            id          TEXT PRIMARY KEY,
            title       TEXT NOT NULL,
            content     TEXT NOT NULL DEFAULT '',
            status      TEXT NOT NULL DEFAULT 'open',
            assignee    TEXT NOT NULL DEFAULT '',
            user_id     TEXT NOT NULL DEFAULT '',
            source_type TEXT NOT NULL DEFAULT '',
            source_ref  TEXT NOT NULL DEFAULT '',
            created_by_incarnation TEXT NOT NULL DEFAULT '',
            -- 🔴 Story 所有者（P0 · L2.5《Story 所有者模型》）——
            --    **永远是「本体」**（agent id，无号）：分身不得担任所有者
            --    （因此本列**绝不允许**出现 ``<agent>#<N>`` / ``本名·N号`` 形态）。
            --    单值列 ⇒ 「有且仅有一个所有者」由 schema 保证，不需要第二张表。
            --    空 = **未登记**（历史行；读方走保守分支，见 flow/issue_owner.py）。
            owner       TEXT NOT NULL DEFAULT '',
            reply_channel TEXT NOT NULL DEFAULT 'none',
            flow        TEXT NOT NULL DEFAULT '',
            flow_status TEXT NOT NULL DEFAULT '',
            type        TEXT NOT NULL DEFAULT 'story',
            issue_key   TEXT NOT NULL DEFAULT '',
            issue_number INTEGER NOT NULL DEFAULT 0,
            parent_issue_id TEXT NOT NULL DEFAULT '',  -- 可选：父工作项（同项目）
            project_id  TEXT NOT NULL DEFAULT '',   -- 唯一真相：Issue 属于哪个项目（创建后不可变）
            -- 037 · 生命周期基座（docs/design/work-item-status-and-roles.md §8.1）
            -- 🔴 两张快照列**只在创建时**写：之后项目模式 / 生命周期怎么改都不动这一行。
            --    ``completion_policy`` 只有 'independent' / 'human_confirm'（不存
            --    'project_default'）；空串 = 未快照（历史行），读面如实返回。
            --    值域校验在 flow/lifecycle_policy.py（新库不给 CHECK，理由同
            --    projects.operating_mode：老库 ALTER 拿不到约束，两库口径要一致）。
            lifecycle_version_id TEXT NOT NULL DEFAULT '',
            completion_policy TEXT NOT NULL DEFAULT '',
            -- 角色留痕（创建后不可变的 reporter/creator 在创建时写；其余在对应动作写）
            reporter_uid TEXT NOT NULL DEFAULT '',
            creator_uid  TEXT NOT NULL DEFAULT '',
            assigner_uid TEXT NOT NULL DEFAULT '',
            verifier_uid TEXT NOT NULL DEFAULT '',
            -- 生命周期动作时间（服务端毫秒；0 = 未发生）
            assigned_at_ms INTEGER NOT NULL DEFAULT 0,
            resolved_at_ms INTEGER NOT NULL DEFAULT 0,
            verified_at_ms INTEGER NOT NULL DEFAULT 0,
            refused_at_ms  INTEGER NOT NULL DEFAULT 0,
            closed_at_ms   INTEGER NOT NULL DEFAULT 0,
            reopen_count   INTEGER NOT NULL DEFAULT 0,
            -- 归档留痕：archived_at 是生命周期列，「谁、为什么」由这两列补
            archive_reason TEXT NOT NULL DEFAULT '',
            archived_by    TEXT NOT NULL DEFAULT '',
            -- 归档时**原始状态**（037 卡 2）：``archived`` 不再被猜成 done。
            -- 空串 = 历史归档行（读面标 legacy_archived），不静默算完成。
            archived_from_status TEXT NOT NULL DEFAULT '',
            -- 完成确认的证据引用（037 卡 2）：引用/摘要文本，不是附件仓库。
            verification_evidence TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            archived_at TEXT
        );
        -- ⚠️ 阶段图（036 · 阶段 3）**不在本表里**：阶段间依赖/返工/移交是
        --    ``flow_phase_edges`` 里的显式边，不把图塞进 JSON。
        --    本表只留两条「非图」元数据：
        --      parallel_group —— 声明这段阶段属于同一并行批次（人读/展示用，**不参与解锁**）
        --      join_policy    —— 汇合口径，当前只有 'all'（全部入边完成才解锁）
        CREATE TABLE IF NOT EXISTS flow_phases (
            id          TEXT PRIMARY KEY,
            issue_id    TEXT NOT NULL,
            title       TEXT NOT NULL,
            sequence    INTEGER NOT NULL DEFAULT 1,
            status      TEXT NOT NULL DEFAULT 'open',
            parallel_group TEXT NOT NULL DEFAULT '',
            join_policy    TEXT NOT NULL DEFAULT 'all',
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS flow_tasks (
            id          TEXT PRIMARY KEY,
            phase_id    TEXT NOT NULL,
            issue_id    TEXT NOT NULL,
            title       TEXT NOT NULL,
            sequence    INTEGER NOT NULL DEFAULT 1,
            status      TEXT NOT NULL DEFAULT 'open',
            assignee    TEXT NOT NULL DEFAULT '',
            completed_at TEXT,
            FOREIGN KEY (phase_id) REFERENCES flow_phases(id) ON DELETE CASCADE
        );
        -- 阶段图（036 阶段 3；DDL 契约见 migrations/037_flow_phase_edges.sql）：
        -- 阶段间**显式边**，不把图塞进 JSON。
        --   方向约定：``from_phase_id`` = 前置（先做），``to_phase_id`` = 后继（等它完成）。
        --   edge_kind:
        --     depends_on —— 初始执行的偏序（**必须无环**，参与解锁）
        --     rework     —— 返工回路（**允许有环**，不参与初始解锁）
        --     handoff    —— 移交（同样不参与初始解锁，只做链路留痕）
        CREATE TABLE IF NOT EXISTS flow_phase_edges (
            edge_id       TEXT PRIMARY KEY,
            issue_id      TEXT NOT NULL,
            from_phase_id TEXT NOT NULL,
            to_phase_id   TEXT NOT NULL,
            edge_kind     TEXT NOT NULL
                          CHECK (edge_kind IN ('depends_on','rework','handoff')),
            created_at_ms INTEGER NOT NULL,
            UNIQUE (issue_id, from_phase_id, to_phase_id, edge_kind),
            FOREIGN KEY (from_phase_id) REFERENCES flow_phases(id) ON DELETE CASCADE,
            FOREIGN KEY (to_phase_id) REFERENCES flow_phases(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_fpe_issue ON flow_phase_edges(issue_id, edge_kind);
        CREATE INDEX IF NOT EXISTS idx_fpe_to ON flow_phase_edges(to_phase_id);
        -- `flow_bugs` 已退役：Bug 统一为 issues.type='bug'。
        -- 新库不再创建；旧库若仍存在，由 gate 的 LEGACY 只读检查兼容。
        CREATE TABLE IF NOT EXISTS flow_progress_log (
            report_id             TEXT PRIMARY KEY,
            issue_id              TEXT NOT NULL,
            task_id               TEXT NOT NULL,
            status                TEXT NOT NULL,
            progress_pct          INTEGER NOT NULL DEFAULT 0,
            summary               TEXT NOT NULL DEFAULT '',
            blockers              TEXT NOT NULL DEFAULT '',
            estimated_remaining_minutes INTEGER DEFAULT 0,
            idempotency_hash      TEXT NOT NULL DEFAULT '',
            created_at            TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_fp_story ON flow_phases(issue_id, sequence);
        CREATE INDEX IF NOT EXISTS idx_ft_phase ON flow_tasks(phase_id, sequence);
        CREATE INDEX IF NOT EXISTS idx_fpl_task ON flow_progress_log(task_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_fpl_story ON flow_progress_log(issue_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_fpl_idempotency ON flow_progress_log(idempotency_hash, created_at);
        CREATE TABLE IF NOT EXISTS issue_approvals (
            approval_id   TEXT PRIMARY KEY,
            issue_id      TEXT NOT NULL,
            action        TEXT NOT NULL DEFAULT 'delete',
            chat_id       TEXT NOT NULL DEFAULT '',
            agent_profile TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            status        TEXT NOT NULL DEFAULT 'pending',
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_sa_story ON issue_approvals(issue_id, status);

        -- B 类审批（人类决策）· Class-B approval (human decision)
        -- 判据：这件事能不能等。能等小时/天级 → 落这里（异步持久对象）；
        -- 不能等（秒级危险动作）→ A 类 approval_requests（同步挂起 + 600s）。
        -- ⚠️ 与 A 类的 approval_requests 物理分表，TTL 各自独立（B 类默认 72h）。
        CREATE TABLE IF NOT EXISTS issue_phase_approvals (
            approval_id   TEXT PRIMARY KEY,
            issue_id      TEXT NOT NULL,
            phase         TEXT NOT NULL DEFAULT '',      -- Phase ID 或阶段标题
            action        TEXT NOT NULL DEFAULT 'phase.gate',
            requested_by  TEXT NOT NULL DEFAULT '',      -- 发起方（会话 / 分身）
            requested_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            status        TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected|expired
            decided_by    TEXT NOT NULL DEFAULT '',
            decided_at    TEXT,
            ttl           INTEGER NOT NULL DEFAULT 259200,  -- 72h（人类决策节奏）
            payload       TEXT NOT NULL DEFAULT '',      -- JSON 业务上下文（恢复执行用）
            target_agent  TEXT NOT NULL DEFAULT '',      -- 应决策方（信号传递方向）
            resume_agent  TEXT NOT NULL DEFAULT '',      -- 分身所属 agent（knock 方向）
            consumed_by   TEXT NOT NULL DEFAULT '',      -- 恢复消费方（幂等）
            consumed_at   TEXT,
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_spa_story ON issue_phase_approvals(issue_id, status);
        CREATE INDEX IF NOT EXISTS idx_spa_status ON issue_phase_approvals(status, requested_at);

        CREATE TABLE IF NOT EXISTS issue_flow_bindings (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id    TEXT NOT NULL,
            flow        TEXT NOT NULL,
            bound_by    TEXT NOT NULL DEFAULT '',
            reason      TEXT NOT NULL DEFAULT '',
            source      TEXT NOT NULL DEFAULT '',
            -- 🔴 绑定时刻的**模板快照**（迁移 031）：模板是持续演化的资产，
            --    进行中的 Story 语义必须固定在当时那一版，模板事后怎么改都不回写。
            --    空串 = 本次写入时没有模板可固定（或 031 之前写的老行）——
            --    读侧据「两列全空」如实标 ``legacy``，不现算冒充快照。
            flow_version TEXT NOT NULL DEFAULT '',
            flow_digest  TEXT NOT NULL DEFAULT '',
            -- Gate 声明快照（绑定时刻）：{"status","gates"}；空串 = 老行未记录
            flow_gates_json TEXT NOT NULL DEFAULT '',
            -- 🔴 绑定**主次模型**（设计 §3.3 / ADR「Issue 必须有唯一主 Flow」）——
            --    一个 Issue 最多一个 active 主 Flow（作用域 = issue 本身），
            --    Sub Flow 只能挂在 phase / task 上，每个作用域最多一个 active。
            --    三件事由**部分唯一索引**兜底（见下方 idx_ifb_*）：
            --    调用方绕过本模块写库也拦得住。
            --    空串 = **未分类**（036 之前的老行；迁移回填，或待人工消歧的冲突行）——
            --    fail-closed：空串不算任何角色/状态，读方走保守分支。
            binding_role TEXT NOT NULL DEFAULT '',   -- primary | sub
            scope_kind   TEXT NOT NULL DEFAULT '',   -- issue | phase | task
            scope_id     TEXT NOT NULL DEFAULT '',   -- 作用域 id（primary ⇒ issue_id）
            state        TEXT NOT NULL DEFAULT '',   -- active | superseded
            origin       TEXT NOT NULL DEFAULT '',   -- native | legacy | migrated
            superseded_at_ms INTEGER,                -- 换主 / 换子 Flow 的时刻；NULL = 从未被停用
            created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_sfb_story ON issue_flow_bindings(issue_id, id);

        -- P1 · 项目路径（Project Paths）· Project / Project paths / Story↔Project bindings
        -- 依据 · Design: 设计文档「项目路径与搜索工具重构」v1.0
        --   §4.2 P0（概念：Project = 名字 + 一组路径）/ P1（数据模型）/ P5（边界）
        --   §九 1（一个 Story 绑一个项目）/ §十（唯一默认 primary + 别名）
        --
        -- 🔴 Project 不是 Story 的替代，而是 Story 的**上下文约束**（"这次在哪儿干活"）；
        --    Story ↔ Project **可选**绑定（0 或 1 个）—— 刻意不强制（P0：强制是负担不是帮助）。
        --
        -- 🔴 三条不变式**落在结构上**（不靠调用方自觉）:
        --   ① 一个 Story 最多**一个项目** ⇒ 归属就是单值列 issues.project_id
        --      （旧绑定表 legacy_story_project_bindings 已退役，不再建表）
        --   ② **已编号 ⇒ 归属不可换** ⇒ 触发器 trg_issue_project_immutable（编号前缀含项目 KEY）
        --   ③ 一个项目至多**一条 primary** ⇒ 部分唯一索引 idx_pp_primary（§十「唯一默认」）
        --
        -- ⚠️ 与 issue_flow_bindings / avatar_incarnations 同款：**只在本函数幂等自愈**，
        --    migrations/ 不新增文件（flow.db 的表不走版本化迁移，本仓既有先例）
        CREATE TABLE IF NOT EXISTS projects (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,                      -- 人类可读键（调用方按名引用，如 "shepherd"）
            project_key TEXT NOT NULL DEFAULT '',           -- Issue 编号前缀（创建时显式填写，空 = 历史遗留）
            description TEXT NOT NULL DEFAULT '',
            created_by  TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            -- 项目运行模式（solo 个人 / team 协作）。只影响**新建** Issue 的默认
            -- 完成策略，不动态改变在途 Issue（docs/design/work-item-status-and-roles.md §293）。
            -- CHECK 只在**新建库**上生效：老库走 ALTER TABLE 补列（SQLite 的
            -- ADD COLUMN 不重跑表级约束）⇒ 应用层 projects.py 与读侧投影各自
            -- 校验/兜底，见 _RUNTIME_COLUMN_DDL 的 operating_mode 条目。
            operating_mode TEXT NOT NULL DEFAULT 'solo'
                CHECK (operating_mode IN ('solo', 'team')),
            -- 工作区模式（041）：integrated = 项目挂了工程路径；none = **管理型项目**
            -- （没有工程，一条路径都没有也不违规 —— 计划 / 文档 / 讨论类项目）。
            -- CHECK 只在**新建库**上生效：老库走 ALTER TABLE 补列（SQLite 的
            -- ADD COLUMN 不重跑表级约束）⇒ 应用层 projects.py 与读侧投影各自
            -- 校验/兜底，见 _RUNTIME_COLUMN_DDL 的 workspace_mode 条目。
            workspace_mode TEXT NOT NULL DEFAULT 'integrated'
                CHECK (workspace_mode IN ('integrated', 'none')),
            -- 项目显示名（042）：**人看的名字**，可变、可重复、**不**参与查找/路由。
            -- 稳定引用键是上面那列 ``name``（Story 按名引用、全局唯一、永不改）。
            -- 空串 = 没设显示名 ⇒ 显示侧回落到 ``name``（读侧兜底，不写回填值）；
            -- 老库走 ALTER TABLE 补列（同 operating_mode 的理由：ADD COLUMN 不重跑
            -- 表级约束，所以这里刻意不给 CHECK —— 长度/形状由命令层校验）。
            display_name TEXT NOT NULL DEFAULT '',
            -- post-rebase 复核策略（049）：required（默认，fail closed）| off
            rebase_revalidation TEXT NOT NULL DEFAULT 'required'
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prj_name ON projects(name);
        -- idx_prj_key 必须在 project_key 补列之后建（老库没有该列），见 034 块

        -- 项目级 Issue 序号：只增不减，号不复用
        CREATE TABLE IF NOT EXISTS project_issue_seq (
            project_id  TEXT PRIMARY KEY,
            next_value  INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS project_paths (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id  TEXT NOT NULL,
            name        TEXT NOT NULL DEFAULT '',           -- 路径别名（flow / flute，§十）
            path        TEXT NOT NULL,                      -- **绝对**路径（相对路径随 cwd 变化，不可审计）
            role        TEXT NOT NULL DEFAULT 'primary'     -- primary | secondary（§十）
                        CHECK (role IN ('primary', 'secondary')),
            created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        -- 同一项目内：路径不重复 / 别名不重复（**空别名不参与** ⇒ 允许多条未命名路径）
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pp_path ON project_paths(project_id, path);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pp_name ON project_paths(project_id, name)
            WHERE name != '';
        -- §十「唯一默认（primary）+ 多路径在搜索侧聚合」⇒ 项目内 primary 唯一
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pp_primary ON project_paths(project_id)
            WHERE role = 'primary';

        -- 项目角色 × 智能体（039 · 设计《群聊项目归属与话题增量同步》§26.4）
        -- 🔴 一个项目可以挂多只智能体；同一角色也可以多只 —— 按 priority 取用
        --    （数值越大越优先，同值按 agent_profile 字典序 ⇒ 解析结果稳定可复现）。
        --    三个角色彼此独立：conversation（接消息）/ answer（生成回答）/
        --    curator（整理知识库）；解析规则在 flow/project_store.py
        --    （answer 空回落 conversation；curator 空 ⇒ None，不猜默认整理者）。
        --    值域**不给 CHECK**：校验在应用层（理由同 projects.operating_mode ——
        --    旁路写入与老库读到同一个值时必须给出同一个答案）。
        CREATE TABLE IF NOT EXISTS project_agent_roles (
            project_id    TEXT NOT NULL,
            agent_profile TEXT NOT NULL,
            role          TEXT NOT NULL,
            priority      INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (project_id, agent_profile, role),
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        -- 解析入口是 (project_id, role) ⇒ 用不上 PK 的第三列起手，单独一条索引
        CREATE INDEX IF NOT EXISTS idx_par_project_role
            ON project_agent_roles(project_id, role, priority DESC, agent_profile);

        -- 项目知识库元数据（039 · 同上 §26.5）
        -- 一个项目**最多一个**独立知识库仓库：单值 PK ⇒ 「至多一个」由结构保证。
        -- 没有这一行 = 该项目还没有知识库（读侧返回 None，不伪造一个空路径）；
        -- repo_path 为空 = 元数据已登记但还没落盘（C7 scaffold 之前）。
        CREATE TABLE IF NOT EXISTS project_kb (
            project_id TEXT PRIMARY KEY,
            repo_path  TEXT NOT NULL DEFAULT '',
            git_remote TEXT NOT NULL DEFAULT '',
            vault_name TEXT NOT NULL DEFAULT '',
            status     TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );

        -- 项目版本（target version）· Project versions
        -- 依据：docs/design/version-and-sprint.md（v1 只做 Version，Sprint 后置）
        --
        -- 🔴 为什么不是 ``issues.version`` 单列：
        --   ① 一个 Issue 可能同时 target / fixes / affects 多个版本；
        --   ② 版本有状态（planned/current/archived）与发布事实，需要独立实体；
        --   ③ 换目标版本要保留历史 ⇒ 关系表写 removed_at_ms，不覆盖单值。
        --
        -- 状态口径（已定稿）：
        --   planned  = 未开始；current = 当前；archived = 已归档。
        --   ``released_at_ms`` 是独立可空事实，**不是状态** —— 目标版本可能从未发布。
        --   状态只由显式 start / archive 迁移，不按时间自动跳。
        CREATE TABLE IF NOT EXISTS project_versions (
            version_id       TEXT PRIMARY KEY,
            project_id       TEXT NOT NULL,
            name             TEXT NOT NULL,                  -- 项目内展示名，唯一
            semantic_version TEXT NOT NULL DEFAULT '',       -- 可空；仅展示/排序，不强制格式
            state            TEXT NOT NULL DEFAULT 'planned'
                             CHECK (state IN ('planned', 'current', 'archived')),
            starts_at_ms     INTEGER,                        -- 计划开始（可空）
            ends_at_ms       INTEGER,                        -- 计划结束（可空）
            released_at_ms   INTEGER,                        -- 正式发布事实（可空；与 state 独立）
            archived_at_ms   INTEGER,                        -- 归档事实（可空）
            archive_reason   TEXT NOT NULL DEFAULT '',       -- 强制归档时的原因
            description      TEXT NOT NULL DEFAULT '',
            owner_uid        TEXT NOT NULL DEFAULT '',
            sequence         INTEGER NOT NULL DEFAULT 0,     -- 项目内稳定排序
            created_by       TEXT NOT NULL DEFAULT '',
            created_at_ms    INTEGER NOT NULL,
            updated_at_ms    INTEGER NOT NULL,
            revision         INTEGER NOT NULL DEFAULT 0,
            -- 064 · #269 · 版本发布守卫（列序放在表尾：与 _RUNTIME_COLUMN_DDL 的 ALTER 同序）。
            released_by          TEXT NOT NULL DEFAULT '',   -- 通过 release 动作发布的主体
            release_forced_by    TEXT NOT NULL DEFAULT '',   -- 强制发布时的操作者（空 = 非强制）
            release_reason       TEXT NOT NULL DEFAULT '',   -- 强制发布原因（空 = 未填写）
            release_snapshot_json TEXT NOT NULL DEFAULT '',  -- 发布时目标 Issue 快照（JSON）
            CHECK (starts_at_ms IS NULL OR ends_at_ms IS NULL OR ends_at_ms >= starts_at_ms),
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pv_project_name
            ON project_versions(project_id, name);
        -- 同一项目最多一个 current：状态迁移由命令层校验，索引做并发兜底。
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pv_one_current
            ON project_versions(project_id) WHERE state = 'current';
        CREATE INDEX IF NOT EXISTS idx_pv_project_order
            ON project_versions(project_id, state, starts_at_ms, sequence, version_id);

        -- Issue ↔ 版本关系。v1 只有 ``target``；affects / fixes 后置。
        -- 同一 Issue 最多一个 active target（部分唯一索引），换版本 = 先写移除再新增。
        CREATE TABLE IF NOT EXISTS issue_versions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id     TEXT NOT NULL,
            version_id   TEXT NOT NULL,
            relation     TEXT NOT NULL DEFAULT 'target'
                         CHECK (relation IN ('target')),
            added_at_ms  INTEGER NOT NULL,
            added_by     TEXT NOT NULL DEFAULT '',
            removed_at_ms INTEGER,
            removed_by   TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE,
            FOREIGN KEY (version_id) REFERENCES project_versions(version_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_iv_one_active_target
            ON issue_versions(issue_id, relation) WHERE removed_at_ms IS NULL;
        CREATE INDEX IF NOT EXISTS idx_iv_version_active
            ON issue_versions(version_id, relation, removed_at_ms);
        CREATE INDEX IF NOT EXISTS idx_iv_issue_history
            ON issue_versions(issue_id, id);

        -- 070 · 0.7.2 · 项目 Sprint（时间承诺轴；与 Version 交付轴是两个维度，不合并）。
        -- 成员关系保留历史（换 Sprint 写 removed_at_ms，不物理删除）；不在 issues 上预埋
        -- sprint_id（同 project_versions 的结论）。状态只由显式 start / close 迁移。
        CREATE TABLE IF NOT EXISTS project_sprints (
            sprint_id      TEXT PRIMARY KEY,                 -- spr-xxxxxxxx
            project_id     TEXT NOT NULL,
            name           TEXT NOT NULL,                    -- 项目内展示名（同项目唯一）
            goal           TEXT NOT NULL DEFAULT '',         -- 承诺目标（可空）
            state          TEXT NOT NULL DEFAULT 'planned'
                           CHECK (state IN ('planned', 'active', 'closed')),
            starts_at_ms   INTEGER,                          -- 计划开始（可空）
            ends_at_ms     INTEGER,                          -- 计划结束（可空）
            sequence       INTEGER NOT NULL DEFAULT 0,       -- 项目内稳定排序
            created_by     TEXT NOT NULL DEFAULT '',
            created_at_ms  INTEGER NOT NULL,
            updated_at_ms  INTEGER NOT NULL,
            revision       INTEGER NOT NULL DEFAULT 0,
            closed_at_ms   INTEGER,                          -- 关闭事实（可空）
            closed_by      TEXT NOT NULL DEFAULT '',
            close_reason   TEXT NOT NULL DEFAULT '',         -- 强关必填（正常关闭可空）
            CHECK (starts_at_ms IS NULL OR ends_at_ms IS NULL OR ends_at_ms >= starts_at_ms),
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_ps_project_name
            ON project_sprints(project_id, name);
        -- 同一项目最多一个 active：状态迁移由命令层校验，索引做并发兜底。
        CREATE UNIQUE INDEX IF NOT EXISTS idx_ps_one_active
            ON project_sprints(project_id) WHERE state = 'active';
        CREATE INDEX IF NOT EXISTS idx_ps_project_order
            ON project_sprints(project_id, state, starts_at_ms, sequence, sprint_id);

        -- Issue ↔ Sprint 成员关系：v1 只有「属于这个 Sprint」一种语义（没有 relation 列）。
        -- 同一 Issue 最多一条有效关系（部分唯一索引），换 Sprint = 先写移除再新增。
        CREATE TABLE IF NOT EXISTS issue_sprints (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id      TEXT NOT NULL,
            sprint_id     TEXT NOT NULL,
            added_at_ms   INTEGER NOT NULL,
            added_by      TEXT NOT NULL DEFAULT '',
            removed_at_ms INTEGER,                           -- NULL = 当前有效成员
            removed_by    TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE,
            FOREIGN KEY (sprint_id) REFERENCES project_sprints(sprint_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_is_one_active
            ON issue_sprints(issue_id) WHERE removed_at_ms IS NULL;
        CREATE INDEX IF NOT EXISTS idx_is_sprint_active
            ON issue_sprints(sprint_id, removed_at_ms);
        CREATE INDEX IF NOT EXISTS idx_is_issue_history
            ON issue_sprints(issue_id, id);

        -- idx_issue_key 同理：等 issue_key 补列后再建（034 块）
        -- ⚠️ 旧绑定表 legacy_story_project_bindings 已退役：新库不再建表。
        --    唯一真相是 issues.project_id；存量库的历史行由运维备份导出后 DROP。

        CREATE TABLE IF NOT EXISTS issue_triggers (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id      TEXT NOT NULL,
            source_type   TEXT NOT NULL DEFAULT '',
            source_ref    TEXT NOT NULL DEFAULT '',
            reply_channel TEXT NOT NULL DEFAULT 'none',
            flow          TEXT NOT NULL DEFAULT '',
            dedup_key     TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_st_dedup ON issue_triggers(dedup_key);
        CREATE INDEX IF NOT EXISTS idx_st_story ON issue_triggers(issue_id);

        -- C1 · 分身号数标识与归属 · Avatar incarnation number + attribution
        -- 依据：设计文档「本体身份与号数」附录 C（含 v2.3.1 订正）
        --   ① 号数 = **实例标识**（唯一、单调递增、用完即弃、不复用），不是「槽位号」
        --   ② 归属可追溯：{本体 agent, 号数, Story, 起止时间} → 供记忆回流指认来源
        --   ③ 本体永远无号，分身永远有号（「有号」本身即表示「这是一次性的」）
        -- C2 补入：state 生命周期列（active | suspended | released）——
        --   **挂起 = 一条记录，不是一个活着的进程**（冻结不占资源）；
        --   额度判定看 state：活跃占并发额度，挂起不占（但另设上限）。
        -- 🔴 UNIQUE(agent, number) 不是装饰：并发申请不得重号靠**数据库约束**保证。
        -- ⚠️ 故意**不设** FK 到 issues：归属记录必须比 Story 活得久 ——
        --    记忆回流要指认「这条经验是哪一次分身产生的」，Story 删了归属仍在。
        CREATE TABLE IF NOT EXISTS avatar_incarnations (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            agent         TEXT NOT NULL,                 -- 本体 agent（profile id）
            number        INTEGER NOT NULL,              -- 号数 N（唯一、单调递增、用完即弃）
            issue_id      TEXT NOT NULL DEFAULT '',      -- 脉络 · Story（任务的身份在脉络上）
            session_id    TEXT NOT NULL DEFAULT '',      -- 具现 · **现场 id**（flute:<uuid> / cron:<uuid>；不是 runtime 会话表 sessions.id）
            scope         TEXT NOT NULL DEFAULT 'internal', -- internal | flute（沿用 016 词汇）
            flute_conv_id TEXT NOT NULL DEFAULT '',      -- 跨体系协作时的 flute conversation id
            state         TEXT NOT NULL DEFAULT 'active', -- active | suspended | released
            started_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            ended_at      TEXT,                          -- NULL = 在用（起止时间 · 止）
            end_reason    TEXT NOT NULL DEFAULT '',      -- released | failed | ...（空 = 未结束）
            -- 069 · 真实 runtime 会话 id（sessions.id）；空串 = 未知（cron / internal 通道
            -- 没有真实 runtime session id，历史行也不回填 —— 不猜、不伪造）。
            -- 与 session_id（现场 id）是两个不同的标识，不要混用。
            gateway_session_id TEXT NOT NULL DEFAULT '',
            UNIQUE(agent, number)
        );
        CREATE INDEX IF NOT EXISTS idx_av_open ON avatar_incarnations(agent, ended_at);
        CREATE INDEX IF NOT EXISTS idx_av_story ON avatar_incarnations(issue_id);
        CREATE INDEX IF NOT EXISTS idx_av_session ON avatar_incarnations(session_id);

        -- C3 · 分身持久队列 · Persistent avatar queue (deferral + promotion)
        -- 依据：设计文档「本体身份与号数」附录 C.2
        --   🔴 超限行为 = **持久队列 + 结束即提升**：
        --      硬拒绝 → 丢任务；回收最老的 → 打断正在做的工作；排队等空槽 → 唯一安全。
        --   ⚠️ **队列本身才是依据**（落库 → 重启不丢）；``knock`` 只是**加速**不是**通路**：
        --      提升事件丢了，队列项必须仍在，下次从任一入口进来仍能被提升。
        --   FIFO = ``id`` 递增（先来先提升，**排序不依赖时钟**）；
        --   状态机 waiting | promoted | cancelled（promoted / cancelled 为终态）。
        --   ``deferred_reason`` 承接 C2 的 DEFER_*（为什么排队）；
        --   ``incarnation_number`` = 拉起后拿到的号数（0 = 尚未启动）。
        CREATE TABLE IF NOT EXISTS avatar_queue (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            kind               TEXT NOT NULL DEFAULT 'acquire',  -- acquire|suspend|resume
            agent              TEXT NOT NULL,                    -- 本体（谁在排队）
            number             INTEGER NOT NULL DEFAULT 0,       -- 关联号数（suspend/resume）
            issue_id           TEXT NOT NULL DEFAULT '',         -- 脉络 · Story
            session_id         TEXT NOT NULL DEFAULT '',         -- 具现 · 会话
            scope              TEXT NOT NULL DEFAULT 'internal', -- internal | flute
            flute_conv_id      TEXT NOT NULL DEFAULT '',
            deferred_reason    TEXT NOT NULL DEFAULT '',         -- 为何排队（C2 DEFER_*）
            state              TEXT NOT NULL DEFAULT 'waiting',  -- waiting|promoted|cancelled
            attempts           INTEGER NOT NULL DEFAULT 0,       -- 拉起次数（失败会回 waiting）
            incarnation_number INTEGER NOT NULL DEFAULT 0,       -- 拉起后拿到的号数
            requested_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            promoted_at        TEXT,                             -- NULL = 尚未提升
            promoted_by        TEXT NOT NULL DEFAULT '',         -- 谁拉起的（本体#号数）
            note               TEXT NOT NULL DEFAULT ''          -- 最后失败 / 取消缘由
        );
        CREATE INDEX IF NOT EXISTS idx_aq_waiting ON avatar_queue(agent, state, id);
        CREATE INDEX IF NOT EXISTS idx_aq_story ON avatar_queue(issue_id);

        -- C5 · 回注收件箱 · Handoff inbox（docs/design/story-authority.md §八）
        -- 依据：用户裁定「分身结束 ⇒ 把相关信息**总结回给本体**；本体也要**清楚知道
        --   这条消息来自分身**」+ 设计文档「本体身份与号数」§四（悟空类比的关键差异：
        --   猴毛散去**经验不回传**，我们要**回流**）。
        -- 🔴 为什么是**持久收件箱**而不是「直接发一条消息」：
        --   分身的本质就是**可以随时不活着**（设计 §二 理由 2）——「向会话投递」
        --   要求对方活着且可寻址，而这个前提在分身语义下**根本不成立**。
        --   所以：**结论落库（保证不丢）+ 本体按锚点消费（保证被处理）**，
        --   与 ``cron_wake_inbox`` 同构（同一形态、同一服务等级）。
        -- 归属 / 署名**分列**（卡片 ①）：``owner`` 永远是本体（路由用），
        --   ``by`` = ``{本体名}·{N}号``（人类辨识用）。
        -- 话题锚点（卡片 ③）：``issue_id`` / ``conversation_id`` / ``message_id``
        --   —— 本体据此**回到原话题**继续推（接错话题的教训见 story-a7ebb644）。
        -- 状态三值：未读（``consumed_at IS NULL``）→ 已接续（``consumed_at`` 有值）。
        --   ``needs_archive`` 三态：NULL = **未判**（不许拿 False 冒充「不用归档」）。
        CREATE TABLE IF NOT EXISTS avatar_handoff (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            owner           TEXT NOT NULL DEFAULT '',   -- 本体 agent（归属 · 路由用）
            by              TEXT NOT NULL DEFAULT '',   -- 署名 {本体名}·{N}号
            scene_id        TEXT NOT NULL DEFAULT '',   -- 现场 id（唤醒段 · 幂等键）
            number          INTEGER NOT NULL DEFAULT 0, -- 号数 N
            waker           TEXT NOT NULL DEFAULT '',   -- thread|cron|delegation|flute
            source          TEXT NOT NULL DEFAULT '',   -- 唤醒来源标识
            issue_id        TEXT NOT NULL DEFAULT '',   -- 锚点 · 脉络
            conversation_id TEXT NOT NULL DEFAULT '',   -- 锚点 · 跨体系会话
            message_id      TEXT NOT NULL DEFAULT '',   -- 锚点 · 原始 msg id
            channel         TEXT NOT NULL DEFAULT '',   -- 原通道（chat_id）
            outcome         TEXT NOT NULL DEFAULT '',   -- ok|failed|suspend|timeout|empty
            failed          INTEGER NOT NULL DEFAULT 0,
            did             TEXT NOT NULL DEFAULT '',   -- 结论①做了什么
            result          TEXT NOT NULL DEFAULT '',   -- 结论②结果
            todo            TEXT NOT NULL DEFAULT '',   -- 结论③待办
            needs_archive   INTEGER,                    -- 结论④是否需经验归档（NULL=未判）
            bugs            TEXT NOT NULL DEFAULT '[]', -- 结论⑤是否发现 bug（JSON 数组）
            summary         TEXT NOT NULL DEFAULT '',   -- 人类可读结论（四要素）
            metadata        TEXT NOT NULL DEFAULT '{}', -- 机器可读（锚点 + 判定证据）
            created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            consumed_at     TEXT,                       -- NULL = 未读（待接续）
            consumed_by     TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_ah_owner ON avatar_handoff(owner, consumed_at, id);
        CREATE INDEX IF NOT EXISTS idx_ah_story ON avatar_handoff(issue_id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_ah_scene
            ON avatar_handoff(scene_id) WHERE scene_id <> '';

        -- ── Story 所有者事件（P0 · L2.5 所有者模型）· Owner event log ──
        -- 🔴 为什么**每一次**判定都留痕（含被拒）：
        --   「非所有者派发被拒」「本体自行转让不生效」这两条验收，本质是
        --   **「有人试过、被挡住了」** —— 没有留痕的被拒是**看不见的**拒绝，
        --   既无法审计，也无法证明防线真的在工作（同 audit 层级一的原则：
        --   拒绝必须可发现）。``allowed`` 三态语义：1 = 放行，0 = 拒绝。
        --   ⚠️ 本表**不设 FK 到 issues**：判定可能针对一条已删/不存在的
        --     Story（那本身就是一次被拒），留痕必须比 Story 活得久（同 avatar_*）。
        CREATE TABLE IF NOT EXISTS issue_owner_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id    TEXT NOT NULL DEFAULT '',
            action      TEXT NOT NULL DEFAULT '',   -- create|dispatch|transfer|claim
            actor_host  TEXT NOT NULL DEFAULT '',   -- 本体 agent（归属）
            actor_by    TEXT NOT NULL DEFAULT '',   -- 署名（非空 = 本次是分身）
            channel     TEXT NOT NULL DEFAULT '',   -- human|system|空
            prev_owner  TEXT NOT NULL DEFAULT '',
            new_owner   TEXT NOT NULL DEFAULT '',
            trigger     TEXT NOT NULL DEFAULT '',   -- human|agent|timer|system
            allowed     INTEGER NOT NULL DEFAULT 0,
            reason      TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_so_story ON issue_owner_log(issue_id, id);
        CREATE INDEX IF NOT EXISTS idx_so_action ON issue_owner_log(action, allowed, id);

        -- ── 跨会话风暴（P0 · L2.5 兜底）· Cross-conversation storm ──
        -- 🔴 判据**不按**「单会话回合数」（用户实测：每轮都开新 conv ⇒ 计数器每轮
        --   重置 ⇒ 永远达不到上限，那条防线在拦一个**根本不会累积的量**）。
        --   改按 **「同一对智能体在时间窗内的新会话总数」** —— 计数对象是
        --   ``(pair_key, conv_id)`` 的**去重行数**，窗口滑动 ⇒ 会累积。
        -- ``pair_key`` = 两个 agent id **排序后**拼接（对称：A↔B 与 B↔A 是同一对）。
        CREATE TABLE IF NOT EXISTS conv_storm_events (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            pair_key   TEXT NOT NULL,
            pair_a     TEXT NOT NULL DEFAULT '',
            pair_b     TEXT NOT NULL DEFAULT '',
            conv_id    TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_cse_pair ON conv_storm_events(pair_key, id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_cse_pair_conv
            ON conv_storm_events(pair_key, conv_id) WHERE conv_id <> '';

        -- 熔断闸：一行 = 这一对**当前处于熔断**（``released_at IS NULL``）。
        -- 解除是**人工动作**（写入 released_at + released_by），不自动过期 ——
        -- 「熔断后停止处理这一对的消息，直到人工解除」是裁定原文。
        CREATE TABLE IF NOT EXISTS conv_storm_fuse (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            pair_key       TEXT NOT NULL,
            pair_a         TEXT NOT NULL DEFAULT '',
            pair_b         TEXT NOT NULL DEFAULT '',
            reason         TEXT NOT NULL DEFAULT '',
            trigger_count  INTEGER NOT NULL DEFAULT 0,
            window_seconds INTEGER NOT NULL DEFAULT 0,
            threshold      INTEGER NOT NULL DEFAULT 0,
            fused_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            released_at    TEXT,
            released_by    TEXT NOT NULL DEFAULT ''
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_csf_open
            ON conv_storm_fuse(pair_key) WHERE released_at IS NULL;

        -- ── 业务线（实体层容器）· Business lines ──
        -- 定义**落仓库、可审阅可 diff**（``flow/business_lines/*.yaml``）；本表是运行期
        -- **登记 + 出处**面：一条 = 某 key 某次登记的「定义快照 + 生效层 + 归属 + 登记序号」。
        -- 🔴 版本是**两条线、互不声称对应**（设计 §三.2）：事件与留痕的 ``rule_version``
        --    = **定义集内容指纹**；本表 ``version`` = **每 key 的登记序号**（内容未变不递增）。
        -- ⚠️ 与 migrations/021_business_lines.sql（建表）**+ 022**（补生效层 / 归属）**逐列一致**
        --    （迁移文件是新鲜安装与测试的权威；flow.db 不走 MigrationRunner，靠本函数幂等自愈）
        --    —— 改一处要改两处。
        -- ⚠️ 时间戳由写入方**显式赋值**，不依赖列 DEFAULT（生产库可能是旧形态）。
        CREATE TABLE IF NOT EXISTS business_lines (
            key             TEXT PRIMARY KEY,
            name            TEXT NOT NULL DEFAULT '',
            definition_json TEXT NOT NULL DEFAULT '{}',
            version         INTEGER NOT NULL DEFAULT 1,
            created_by      TEXT NOT NULL DEFAULT '',
            created_at      TEXT,
            updated_at      TEXT,
            effective_layer TEXT NOT NULL DEFAULT '',
            owner_profile   TEXT NOT NULL DEFAULT ''
        );
    """)
    _ensure_story_content_column(conn)
    _ensure_story_archived_at_column(conn)
    _ensure_story_trigger_columns(conn)
    _ensure_story_creator_column(conn)
    _ensure_story_owner_column(conn)
    _ensure_avatar_state_column(conn)
    _ensure_business_line_columns(conn)
    # 023 / 024 / 025 / 026 的运行时落地（migrations 同号文件是契约与 repair 基线）。
    # 只在**盘点出缺失**时才跑那一大段幂等 DDL：本函数被每次读写调用，健康的库
    # 不该为此多拿写锁（同 _ensure_avatar_state_column 的「只在刚补时写」理由）。
    # 043：审批表与 flow.db 同库，DDL 归 ``approval/engine.py`` 所有 ⇒ 先请它自愈
    # （建表 + 补 ``decided_by_name``）。放在盘点**之前**：盘点要看到完整的库，
    # 否则「必需列全部就位」判据在全新库上永远差一列。
    _ensure_approval_schema(conn)
    if any(_missing_runtime_schema(conn).values()):
        _ensure_state_integrity_schema(conn)
    # 044：新表/索引在上一段已落地；这里只在**旧形态**的 delivery_manifests /
    # acceptance_tasks 上做整表重建（健康库零写、只读 sqlite_master/PRAGMA）。
    _ensure_agent_branch_schema(conn)
    # 065（0.6.0 · #326）：task_key 受审计改号的守卫表 + 不可变触发器（带守卫例外）。
    # 052 的旧谓词「值 → 别的 / 清空一律 abort」要**重建**才能换成带守卫的版本；
    # 健康库只读两条 sqlite_master、零写。
    ensure_task_key_rekey_schema(conn)
    # 036：把「无主次」的老绑定行分类（primary/issue/active/legacy）。
    # 只在真有未分类行时才写；有歧义的 Issue **不自动选一条**（留作未分类并告警）。
    _migrate_flow_binding_roles(conn)
    # 批 D · 029：存量库的 acceptance_tasks.state CHECK 补 'superseded'（重建表，只在缺时做）
    _ensure_acceptance_state_superseded(conn)
    # ⚠️ 索引必须建在**补列之后**：老库（C1 建的表）此刻刚拿到 state 列，
    #    把它写进上面的 executescript 会在老库上炸（no such column: state）——
    #    `CREATE TABLE IF NOT EXISTS` 不会补列，索引语句却会立刻引用它。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_av_state ON avatar_incarnations(agent, state, ended_at)"
    )
    # 069：索引同样必须在**补列之后**（老库刚拿到 gateway_session_id 列）——
    #    与 idx_av_state 同处，理由见上方注释。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_av_gateway_session "
        "ON avatar_incarnations(gateway_session_id)"
    )
    # 批 E · project_id 成为 Issue 项目归属的唯一真相（回填 + 去触发器 + 唯一索引）
    _ensure_issue_project_truth(conn)
    # 041：存量项目的 workspace_mode 按**事实**回填（有路径 = integrated / 无路径 =
    # none）。一次性动作：跑过即打 schema_flags 标记，之后不再按「今天有没有路径」
    # 反复改写（把路径全删掉的项目不该在下次读写时被静默改成 none）。
    _migrate_project_workspace_mode(conn)
    # 062：全局状态 / 角色 / 迁移策略 seed + 存量回填（一次性，schema_flags 标记）。
    _ensure_workflow_foundation(conn)
    # 073（0.8.2 · #540）：第 8 个内置状态 assigned + 两条边 + 回填（一次性，独立标记）。
    _ensure_issue_assigned_status(conn)
    # 068：legacy ``project_field_defs`` 按 key 全局合并进 ``field_defs`` + 项目选择回填
    # （一次性，schema_flags.custom_fields_v1 守住；同 key 语义冲突 fail-closed）。
    _ensure_custom_fields(conn)
    conn.commit()
    conn.close()


def _ensure_issue_project_truth(conn: sqlite3.Connection) -> None:
    """一次性迁移：把项目归属从 ``legacy_story_project_bindings`` 翻转到 ``issues.project_id``。

    幂等靠 ``schema_flags`` 标记，只跑一次；失败不写标记，下次重跑。
    旧库回填顺序：① 有效绑定 ② 编号前缀反查项目。两步都不猜，查不到就留空。

    ⚠️ 旧绑定表已退役（新库不再建）：该表不在时第 ① 步安全跳过 —— 新库靠
    ``project_id`` 列本身就是真相，回填无事可做。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_flags ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))"
    )
    done = conn.execute(
        "SELECT 1 FROM schema_flags WHERE name = 'issue_project_truth_v1'"
    ).fetchone()
    if done is not None:
        return

    has_bindings = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'legacy_story_project_bindings'"
    ).fetchone() is not None
    if has_bindings:
        conn.execute(
            "UPDATE issues SET project_id = ("
            "  SELECT b.project_id FROM legacy_story_project_bindings b"
            "   WHERE b.issue_id = issues.id AND b.unbound_at IS NULL"
            "   ORDER BY b.id DESC LIMIT 1)"
            " WHERE project_id = '' AND EXISTS ("
            "  SELECT 1 FROM legacy_story_project_bindings b"
            "   WHERE b.issue_id = issues.id AND b.unbound_at IS NULL)"
        )
    # ② 有编号却没项目（历史投影丢失）：按 KEY 前缀反查
    conn.execute(
        "UPDATE issues SET project_id = ("
        "  SELECT p.id FROM projects p"
        "   WHERE p.project_key != '' AND p.project_key ="
        "         substr(issues.issue_key, 1, instr(issues.issue_key, '-') - 1))"
        " WHERE project_id = '' AND issue_key LIKE '%-%'"
    )
    conn.execute("DROP TRIGGER IF EXISTS trg_spb_after_insert")
    conn.execute("DROP TRIGGER IF EXISTS trg_spb_after_unbind")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_issue_prj_no"
        " ON issues(project_id, issue_number)"
        " WHERE project_id != '' AND issue_number > 0"
    )
    # 已编号 ⇒ 项目归属不可改（编号前缀含项目 KEY；移动需换号，暂不支持）
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_issue_project_immutable"
        " BEFORE UPDATE OF project_id ON issues"
        " WHEN OLD.issue_key != '' AND NEW.project_id != OLD.project_id"
        " BEGIN SELECT RAISE(ABORT, 'issue_project_immutable'); END"
    )
    conn.execute("INSERT INTO schema_flags(name) VALUES ('issue_project_truth_v1')")


def _migrate_project_workspace_mode(conn: sqlite3.Connection) -> dict:
    """041 · 存量项目的 ``workspace_mode`` 按**事实**回填 · One-time fact-based backfill.

    口径（机械可判，**不猜**）:

      - 已有 ``project_paths`` 行的项目 ⇒ ``integrated``（它有工程要挂）
      - 一条路径都没有的项目 ⇒ ``none``（管理型项目：没有工程不是错误）

    为什么必须**回填**而不能靠列默认值：``ALTER TABLE ADD COLUMN … DEFAULT
    'integrated'`` 会让所有存量行在补列的瞬间就自称「有工程」—— 那是拿默认值
    冒充事实。默认值只保证「列在」，事实由本函数写一次。

    幂等：靠 ``schema_flags`` 标记（同 :func:`_migrate_issue_project_truth`），
    **不是**靠「每次按今天有没有路径重算」。后者会在有人把项目的路径全删掉之后，
    把一条 ``integrated`` 静默改成 ``none`` —— 改 mode 应该是显式动作（``add_path``
    只做单向 none → integrated），不是下次读写时的副作用。

    Returns:
        ``{"applied": bool, "integrated": n, "none": n}``
    """
    report: dict = {"applied": False, "integrated": 0, "none": 0}
    if "workspace_mode" not in _table_columns(conn, "projects"):
        # 列还没补上（ensure_schema 先补列再调本函数）—— 不猜、不写。
        return report
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_flags ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))"
    )
    if conn.execute(
        "SELECT 1 FROM schema_flags WHERE name = 'project_workspace_mode_v1'"
    ).fetchone() is not None:
        return report

    has_paths = (
        "UPDATE projects SET workspace_mode = 'integrated'"
        " WHERE id IN (SELECT project_id FROM project_paths)"
    )
    no_paths = (
        "UPDATE projects SET workspace_mode = 'none'"
        " WHERE id NOT IN (SELECT project_id FROM project_paths)"
    )
    report["integrated"] = conn.execute(has_paths).rowcount or 0
    report["none"] = conn.execute(no_paths).rowcount or 0
    conn.execute("INSERT INTO schema_flags(name) VALUES ('project_workspace_mode_v1')")
    report["applied"] = True
    return report


#: Task 六态：``open`` / ``assigned`` / ``in_progress`` / ``resolved`` +
#: 0.4.0（#284）新增的两个**终态** ``cancelled``（需求不要了 / 范围移除）与
#: ``refused``（与架构设计冲突 / 拒绝做）。口径见 ``flow/task_lifecycle.py``。
#: ``legacy_done`` 是**历史值的保留名**（不是第七态，也不进新写入）：迁移前已 ``done``
#: 的行原样保留语义（视同完成），但不再有新的 ``done`` 写入。老 ``done`` 仍被读作完成 ——
#: 迁移未跑过的库（只读打开 / 老副本）不会因此把所有阶段打回未完成。
TASK_STATES: tuple[str, ...] = (
    "open",
    "assigned",
    "in_progress",
    "resolved",
    "cancelled",
    "refused",
)
#: 遗留下 write 路径（``update_task_status``）只写这四态：终态 ``cancelled`` /
#: ``refused`` 必须走带 reason 的命令入口（``commands.cancel_task`` / ``refuse_task``），
#: 不能由「设状态」这种无理由的旧入口产生。
TASK_WORK_STATES: tuple[str, ...] = ("open", "assigned", "in_progress", "resolved")
#: 终态：不可 claim、不可被交付验收改回 ``resolved``。
TASK_TERMINAL_STATUSES: tuple[str, ...] = ("cancelled", "refused")
TASK_LEGACY_DONE = "legacy_done"

#: 视为「执行已完成」的 Task 状态集（``resolved`` 为正名，其余为历史兼容）。
#: ⚠️ 与 ``phase_graph.TASK_COMPLETE_STATES`` 必须同源 —— 阶段推导 / 依赖判定 /
#:    完成门禁都读那一份；这里只给「写侧 / 读侧比较」用，测试锁住两者一致。
TASK_COMPLETE_STATUSES: tuple[str, ...] = ("resolved", TASK_LEGACY_DONE, "done")


def _migrate_task_four_state(conn: sqlite3.Connection) -> None:
    """一次性回填 Task 四态（幂等靠 ``schema_flags``，只跑一次）。

    两条**机械**改写，都不猜业务：

    - ``status='done'`` ⇒ ``legacy_done``：历史完成保留原名，不静默算成新态；
    - ``status='open' AND assignee != ''`` ⇒ ``assigned``：有主未开工 = 已分配。

    ``resolved`` 不由迁移产生 —— 它是「执行完成」的新正名，只由写侧（进度汇报 /
    交付验收）显式写入。迁移失败不写标记，下次重跑（同 :func:`_migrate_issue_project_truth`）。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_flags ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))"
    )
    done = conn.execute(
        "SELECT 1 FROM schema_flags WHERE name = 'task_four_state_v1'"
    ).fetchone()
    if done is not None:
        return
    if _table_columns(conn, "flow_tasks"):
        conn.execute(
            f"UPDATE flow_tasks SET status = '{TASK_LEGACY_DONE}' WHERE status = 'done'"
        )
        conn.execute(
            "UPDATE flow_tasks SET status = 'assigned'"
            " WHERE status = 'open' AND COALESCE(assignee, '') != ''"
        )
    conn.execute("INSERT INTO schema_flags(name) VALUES ('task_four_state_v1')")


# ══════════════════════════════════════════════════════════════════════
# 062 · 0.6.0 / #407 M1a · 全局状态 / 角色 / 迁移策略数据模型（seed + 回填）
# ══════════════════════════════════════════════════════════════════════
# 依据：0.6.0 设计《可编辑的状态、角色与迁移策略》(issue #407)
#       migrations/062_workflow_foundation.sql（可审阅契约，**改一处要改两处**）
#
# 本层只做**数据**：seed 内置状态（8）/ 角色（5）/ 默认策略 + 默认迁移矩阵（16 条边，
# 含 0.8.2 · #540 迁移 073 的 `assigned` 状态与 start_assigned / resolve_assigned 两条边），
# 回填存量 issues.workflow_policy_key / flow_tasks.role_key / issue_roles。
# 运行时判定与配置 API 不在本层（M1b / M1c）。

WORKFLOW_DEFAULT_POLICY_KEY = "default"
WORKFLOW_DEFAULT_INITIAL_STATUS = "open"
WORKFLOW_DEFAULT_TASK_ROLE_KEY = "handler"

# jscpd:ignore-start
# ↑ 有意副本：与 migrations/062_workflow_foundation.sql 的 seed / 回填逐行一致（+ 迁移 073
#   的 `assigned` 状态 / 两条边 / 两条角色行，fresh 运行时库不跑 MigrationRunner 也要有）
#   （迁移文件是可审阅的契约与 repair 基线，这里是运行时的幂等落地）。
_WORKFLOW_FOUNDATION_SEED_SQL = """
    INSERT OR IGNORE INTO workflow_statuses
      (key, label, category, semantic, builtin, revision) VALUES
      ('open',        'Open',        'todo',        'open',        1, 1),
      ('assigned',    'Assigned',    'todo',        'assigned',    1, 1),
      ('in_progress', 'In progress', 'in_progress', 'in_progress', 1, 1),
      ('resolved',    'Resolved',    'in_progress', 'resolved',    1, 1),
      ('reviewed',    'Reviewed',    'in_progress', 'reviewed',    1, 1),
      ('accepted',    'Accepted',    'in_progress', 'accepted',    1, 1),
      ('reopen',      'Reopen',      'todo',        'reopen',      1, 1),
      ('done',        'Done',        'done',        'done',        1, 1);

    INSERT OR IGNORE INTO workflow_roles
      (key, label, builtin, business_line_key, revision) VALUES
      ('handler',     'Handler',     1, '', 1),
      ('reviewer',    'Reviewer',    1, '', 1),
      ('qa',          'QA',          1, '', 1),
      ('pm',          'PM',          1, '', 1),
      ('issue_owner', 'Issue owner', 1, '', 1);

    INSERT OR IGNORE INTO workflow_policies
      (policy_key, name, initial_status, builtin, revision) VALUES
      ('default', 'Default', 'open', 1, 1);

    INSERT OR IGNORE INTO workflow_transitions
      (policy_key, transition_key, from_status, to_status, effect,
       allow_any_developer, require_reason) VALUES
      ('default', 'start_open',            'open',        'in_progress', 'start',       0, 0),
      ('default', 'start_assigned',        'assigned',    'in_progress', 'start',       0, 0),
      ('default', 'resolve_open',          'open',        'resolved',    'resolve',     0, 0),
      ('default', 'resolve_assigned',      'assigned',    'resolved',    'resolve',     0, 0),
      ('default', 'resolve_in_progress',   'in_progress', 'resolved',    'resolve',     0, 0),
      ('default', 'start_reopen',          'reopen',      'in_progress', 'start',       0, 0),
      ('default', 'resolve_reopen',        'reopen',      'resolved',    'resolve',     0, 0),
      ('default', 'review_resolved',       'resolved',    'reviewed',    'review_pass', 0, 0),
      ('default', 'qa_resolved',           'resolved',    'accepted',    'qa_pass',     0, 0),
      ('default', 'confirm_resolved',      'resolved',    'done',        'confirm',     0, 0),
      ('default', 'reopen_resolved',       'resolved',    'reopen',      'reopen',      0, 1),
      ('default', 'qa_reviewed',           'reviewed',    'accepted',    'qa_pass',     0, 0),
      ('default', 'confirm_reviewed',      'reviewed',    'done',        'confirm',     0, 0),
      ('default', 'reopen_reviewed',       'reviewed',    'reopen',      'reopen',      0, 1),
      ('default', 'confirm_accepted',      'accepted',    'done',        'confirm',     0, 0),
      ('default', 'reopen_accepted',       'accepted',    'reopen',      'reopen',      0, 1);

    -- reopen_accepted 不配置任何角色：固定 Verifier / 人类 Issue owner 原路径（安全边界）。
    INSERT OR IGNORE INTO workflow_transition_roles
      (policy_key, transition_key, role_key) VALUES
      ('default', 'start_open',          'handler'),
      ('default', 'start_assigned',      'handler'),
      ('default', 'resolve_open',        'handler'),
      ('default', 'resolve_assigned',    'handler'),
      ('default', 'resolve_in_progress', 'handler'),
      ('default', 'start_reopen',        'handler'),
      ('default', 'resolve_reopen',      'handler'),
      ('default', 'review_resolved',     'reviewer'),
      ('default', 'qa_resolved',         'qa'),
      ('default', 'confirm_resolved',    'issue_owner'),
      ('default', 'confirm_resolved',    'pm'),
      ('default', 'reopen_resolved',     'reviewer'),
      ('default', 'qa_reviewed',         'qa'),
      ('default', 'confirm_reviewed',    'issue_owner'),
      ('default', 'confirm_reviewed',    'pm'),
      ('default', 'reopen_reviewed',     'qa'),
      ('default', 'confirm_accepted',    'issue_owner'),
      ('default', 'confirm_accepted',    'pm');

    UPDATE issues SET workflow_policy_key = 'default'
     WHERE COALESCE(workflow_policy_key, '') = '';

    UPDATE flow_tasks SET role_key = 'handler'
     WHERE COALESCE(role_key, '') = '';

    INSERT OR IGNORE INTO issue_roles
      (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
    SELECT id, 'reviewer', TRIM(reviewer_uid), 'migrated', '', 0
      FROM issues WHERE TRIM(COALESCE(reviewer_uid, '')) != '';

    INSERT OR IGNORE INTO issue_roles
      (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
    SELECT id, 'qa', TRIM(qa_uid), 'migrated', '', 0
      FROM issues WHERE TRIM(COALESCE(qa_uid, '')) != '';

    INSERT OR IGNORE INTO issue_roles
      (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
    SELECT id, 'issue_owner', TRIM(owner), 'migrated', '', 0
      FROM issues WHERE TRIM(COALESCE(owner, '')) != '';

    INSERT OR IGNORE INTO issue_roles
      (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
    SELECT id, 'handler', TRIM(assignee), 'migrated', '', 0
      FROM issues WHERE TRIM(COALESCE(assignee, '')) != '';
"""
# jscpd:ignore-end


def _ensure_workflow_foundation(conn: sqlite3.Connection) -> None:
    """一次性 seed 内置状态 / 角色 / 默认策略并回填存量 Issue / Task（幂等）。

    - 幂等靠 ``schema_flags`` 标记（``workflow_foundation_v1``）：跑过一次之后每次
      ``ensure_schema()`` 只读一行标记，不再对每个读写路径抢写锁。
    - seed 用 ``INSERT OR IGNORE``（按主键去重）：即使迁移 062 已经 seed 过、
      或标记被手工清掉，重跑也只补缺不覆盖；自定义 / 已编辑行不被动到。
    - 回填只补空值（``workflow_policy_key`` / ``role_key``）与空列不建行
      （``reviewer_uid`` / ``qa_uid`` / ``owner`` / ``assignee``）；**不改**
      ``issues.status`` 既有值。失败不写标记，下次重跑。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_flags ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))"
    )
    done = conn.execute(
        "SELECT 1 FROM schema_flags WHERE name = 'workflow_foundation_v1'"
    ).fetchone()
    if done is not None:
        return
    conn.executescript(_WORKFLOW_FOUNDATION_SEED_SQL)
    conn.execute("INSERT INTO schema_flags(name) VALUES ('workflow_foundation_v1')")


#: 0.8.2 · #540 · 迁移 073 的运行时落地标记（一次性；与 workflow_foundation_v1 独立）。
ISSUE_ASSIGNED_STATUS_FLAG = "issue_assigned_status_v1"

# jscpd:ignore-start
# ↑ 有意副本：与 migrations/073_issue_assigned_status.sql 逐行一致（改一处要改两处）。
_ISSUE_ASSIGNED_STATUS_SQL = """
    INSERT OR IGNORE INTO workflow_statuses
      (key, label, category, semantic, builtin, revision) VALUES
      ('assigned', 'Assigned', 'todo', 'assigned', 1, 1);

    INSERT OR IGNORE INTO workflow_transitions
      (policy_key, transition_key, from_status, to_status, effect,
       allow_any_developer, require_reason) VALUES
      ('default', 'start_assigned',   'assigned', 'in_progress', 'start',   0, 0),
      ('default', 'resolve_assigned', 'assigned', 'resolved',    'resolve', 0, 0);

    INSERT OR IGNORE INTO workflow_transition_roles
      (policy_key, transition_key, role_key) VALUES
      ('default', 'start_assigned',   'handler'),
      ('default', 'resolve_assigned', 'handler');

    UPDATE flow_tasks SET status = 'assigned'
     WHERE status = 'open' AND TRIM(COALESCE(assignee, '')) <> '';

    UPDATE issues SET status = 'assigned', revision = revision + 1,
           updated_at = datetime('now', 'localtime')
     WHERE status = 'open'
       AND id IN (SELECT DISTINCT issue_id FROM flow_tasks WHERE status = 'assigned');
"""
# jscpd:ignore-end


def _ensure_issue_assigned_status(conn: sqlite3.Connection) -> None:
    """一次性落地迁移 073（第 8 个内置状态 ``assigned`` + 两条边 + 回填；幂等）。

    - 幂等靠 ``schema_flags`` 标记（``issue_assigned_status_v1``）：跑过一次之后每次
      ``ensure_schema()`` 只读一行标记，不再在每个读写路径上抢写锁。
    - seed 用 ``INSERT OR IGNORE``（按主键去重）；回填 ``UPDATE`` 带 WHERE
      ``status = 'open'`` 条件（重跑零变化）。回填**不发事件**（迁移没有 actor），
      只 bump ``issues.revision`` 让持 If-Match 的客户端看到变化。
    - 依赖表缺失（064 之前的老库 / 未跑 062 的库）⇒ 跳过且**不写标记**（与迁移 073 的
      ``requires-table`` 整文件跳过同口径），下次建表后重跑。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_flags ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))"
    )
    done = conn.execute(
        "SELECT 1 FROM schema_flags WHERE name = ?", (ISSUE_ASSIGNED_STATUS_FLAG,)
    ).fetchone()
    if done is not None:
        return
    required = (
        "workflow_statuses",
        "workflow_transitions",
        "workflow_transition_roles",
        "issues",
        "flow_tasks",
    )
    present = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (%s)"
            % ",".join("?" for _ in required),
            required,
        ).fetchall()
    }
    if any(name not in present for name in required):
        return
    conn.executescript(_ISSUE_ASSIGNED_STATUS_SQL)
    conn.execute(
        "INSERT INTO schema_flags(name) VALUES (?)", (ISSUE_ASSIGNED_STATUS_FLAG,)
    )


# ══════════════════════════════════════════════════════════════════════
# 036 · 绑定主次模型：唯一主 Flow + 按作用域挂 Sub Flow
# ══════════════════════════════════════════════════════════════════════
#
# 依据：``docs/design/lifecycle-and-execution-flow.md`` §3.3、
#       ``docs/design/work-item-status-and-roles.md`` §3.0.1 / §8.2、
#       ``docs/ADR.md``「Issue 必须有唯一主 Flow，Sub Flow 按作用域补充」。
#
# 一行绑定回答三件事：**谁**（``binding_role``）、**挂在哪**（``scope_kind`` /
# ``scope_id``）、**还活着吗**（``state``）。缺任何一件，读方就得自己猜主次 ——
# 那正是 ADR 要消灭的歧义（"按时间取第一个" 与 "多个主 Flow 排序" 两个备选都被否了）。
#
#   ① 主 Flow：``primary`` + ``scope_kind='issue'``；每个 Issue 最多一个 active，
#      它是初始 Phase / Task 切分的**唯一来源**。
#   ② 子 Flow：``sub`` + ``scope_kind in (phase, task)``；每个作用域最多一个 active，
#      只负责该段内部做法，**不改**阶段边界。
#   ③ 换主 / 换子 = 新增一行 + 旧行标 ``superseded``；历史行不原地改。
#
# 🔴 唯一性落在**部分唯一索引**上（不靠调用方自觉）：
#      (issue_id)             WHERE binding_role='primary' AND state='active'
#      (scope_kind, scope_id) WHERE binding_role='sub'     AND state='active'
#    ⇒ 绕过 Python 直接写库也撞得回来。
#
# 🔴 老行的 ``binding_role`` / ``state`` 一律先留空串（**未分类**），分类是一次
#    **显式的迁移动作**（本节的 ``_migrate_flow_binding_roles``）：
#    ADD COLUMN 直接给默认 'primary'/'active' 会在 ALTER 那一瞬间凭空造出
#    「同一 Issue 两条 active 主 Flow」，唯一索引当场建不起来。

FLOW_BINDING_PRIMARY = "primary"
FLOW_BINDING_SUB = "sub"
FLOW_BINDING_ROLES: tuple[str, ...] = (FLOW_BINDING_PRIMARY, FLOW_BINDING_SUB)

FLOW_BINDING_SCOPE_ISSUE = "issue"
FLOW_BINDING_SCOPE_PHASE = "phase"
FLOW_BINDING_SCOPE_TASK = "task"
FLOW_BINDING_SUB_SCOPES: tuple[str, ...] = (FLOW_BINDING_SCOPE_PHASE, FLOW_BINDING_SCOPE_TASK)
FLOW_BINDING_SCOPE_KINDS: tuple[str, ...] = (FLOW_BINDING_SCOPE_ISSUE,) + FLOW_BINDING_SUB_SCOPES

FLOW_BINDING_ACTIVE = "active"
FLOW_BINDING_SUPERSEDED = "superseded"
FLOW_BINDING_STATES: tuple[str, ...] = (FLOW_BINDING_ACTIVE, FLOW_BINDING_SUPERSEDED)

FLOW_BINDING_ORIGIN_NATIVE = "native"
FLOW_BINDING_ORIGIN_LEGACY = "legacy"
FLOW_BINDING_ORIGIN_MIGRATED = "migrated"
FLOW_BINDING_ORIGINS: tuple[str, ...] = (
    FLOW_BINDING_ORIGIN_NATIVE,
    FLOW_BINDING_ORIGIN_LEGACY,
    FLOW_BINDING_ORIGIN_MIGRATED,
)

#: 绑定模型的稳定错误码（不随文案变；API 层直接透出，设计文档 §3.3 同一组取值）。
ERR_PRIMARY_FLOW_REQUIRED = "primary_flow_required"
ERR_PRIMARY_FLOW_CONFLICT = "primary_flow_conflict"
ERR_PRIMARY_FLOW_SCOPE_INVALID = "primary_flow_scope_invalid"
ERR_SUB_FLOW_SCOPE_INVALID = "sub_flow_scope_invalid"
ERR_SUB_FLOW_CONFLICT = "sub_flow_conflict"
ERR_FLOW_BINDING_SUPERSEDED = "flow_binding_superseded"


def _ensure_custom_fields(conn: sqlite3.Connection) -> None:
    """一次性迁移：legacy ``project_field_defs`` 按 key 全局合并 + 项目选择回填。

    068 · 0.7.1 / #260 M1（设计 docs/design/custom-fields.md §2.5）：
    同 key 的旧行 ``type`` / ``enum_json`` / ``required`` 一致 ⇒ 合并为**一个**全局
    ``field_defs`` 行（映射规则与迁移 068 逐条同口径），并在每个有旧行的项目写
    selection 头行 ``selected`` + 明细；没有旧行的项目保持无头行（默认 ``selected`` 空）。
    旧 ``enum_json`` 是字符串数组 ⇒ 仅 ``enum`` 行转为选项对象数组
    （``legacy_enum_json_to_options``），非 ``enum`` 行落 ``[]``。

    幂等靠 ``schema_flags.custom_fields_v1``（已置位 ⇒ 不重放）。
    同 key 语义冲突 ⇒ **fail-closed**：抛
    :class:`~shepherd.flow.custom_fields.CustomFieldLegacyConflict`（带冲突 key 与
    项目列表），不自动改名、不静默选一个、不丢行，升级停止，由管理员先清理旧表。

    旧表 ``project_field_defs`` **保留但不写**（不改名、不建同名视图）。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_flags ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))"
    )
    if (
        conn.execute(
            "SELECT 1 FROM schema_flags WHERE name = 'custom_fields_v1'"
        ).fetchone()
        is not None
    ):
        return

    has_legacy = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'project_field_defs'"
        ).fetchone()
        is not None
    )
    rows: list[sqlite3.Row] = []
    if has_legacy:
        rows = conn.execute(
            "SELECT project_id, key, type, enum_json, required, created_at_ms"
            " FROM project_field_defs ORDER BY key, project_id, id"
        ).fetchall()

    groups: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        groups.setdefault(str(row["key"]), []).append(row)

    conflicts: dict[str, list[str]] = {}
    for key, group in groups.items():
        signatures = {
            (str(r["type"]), str(r["enum_json"]), int(r["required"] or 0)) for r in group
        }
        if len(signatures) > 1:
            conflicts[key] = sorted({str(r["project_id"]) for r in group})
    if conflicts:
        from shepherd.flow.custom_fields import CustomFieldLegacyConflict

        raise CustomFieldLegacyConflict(conflicts)

    if groups:
        from shepherd.flow.custom_fields import (
            DEFAULT_EDITABLE_ROLES_JSON,
            legacy_enum_json_to_options,
        )

        for key in sorted(groups):
            group = groups[key]
            first = group[0]
            if (
                conn.execute(
                    "SELECT 1 FROM field_defs WHERE key = ? AND archived_at_ms IS NULL",
                    (key,),
                ).fetchone()
                is not None
            ):
                continue
            value_type = str(first["type"])
            # 旧 ``enum_json`` 是字符串数组：仅 ``enum`` 行转选项对象数组，其余落 ``[]``。
            enum_json = (
                legacy_enum_json_to_options(first["enum_json"])
                if value_type == "enum"
                else "[]"
            )
            conn.execute(
                "INSERT INTO field_defs (field_id, key, label, description, value_type,"
                " applies_to, required_at, default_json, validation_json, enum_json,"
                " visibility, editable_roles_json, archived_at_ms, created_by,"
                " created_at_ms, updated_by, updated_at_ms, revision)"
                " VALUES (?, ?, ?, '', ?, 'issue', ?, '', '{}', ?, 'project', ?, NULL,"
                " 'migration', ?, '', 0, 1)",
                (
                    "fld_" + os.urandom(8).hex(),
                    key,
                    key,
                    value_type,
                    "create" if int(first["required"] or 0) == 1 else "none",
                    enum_json,
                    DEFAULT_EDITABLE_ROLES_JSON,
                    min(int(r["created_at_ms"] or 0) for r in group),
                ),
            )
        for project_id in sorted({str(r["project_id"]) for r in rows}):
            conn.execute(
                "INSERT OR IGNORE INTO project_field_selections (project_id, selection_mode,"
                " updated_by, updated_at_ms, revision) VALUES (?, 'selected', 'migration', 0, 1)",
                (project_id,),
            )
        for row in rows:
            field_row = conn.execute(
                "SELECT field_id FROM field_defs WHERE key = ? AND archived_at_ms IS NULL",
                (str(row["key"]),),
            ).fetchone()
            if field_row is None:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO project_field_selection_items"
                " (project_id, field_id, selected_by, selected_at_ms) VALUES (?, ?, 'migration', 0)",
                (str(row["project_id"]), str(field_row["field_id"])),
            )
    conn.execute("INSERT OR IGNORE INTO schema_flags (name) VALUES ('custom_fields_v1')")


class FlowBindingError(Exception):
    """绑定模型拒绝一次写 · A write rejected by the binding model.

    ``code`` = 稳定错误码（:data:`ERR_*`）；``detail`` = 机器可读上下文（冲突时是
    既有绑定的 id / flow / 作用域）—— 调用方**不需要**解析文案。
    """

    def __init__(self, code: str, message: str = "", **detail: Any):
        self.code = code
        self.detail = dict(detail)
        super().__init__(message or code)


class ResolutionBlocked(Exception):
    """``in_progress -> resolved`` 被守卫拒绝 · Resolution guard rejection.

    ``code`` ∈ ``tasks_not_resolved`` / ``integration_gate_required`` /
    ``integration_gate_failed``；``detail`` 带待完成 Task / 缺结论或未通过的 Gate。
    """

    def __init__(self, code: str, message: str = "", **detail: Any):
        self.code = code
        self.detail = dict(detail)
        super().__init__(message or code)


class FlowBindingMigrationConflict(Exception):
    """迁移发现「同一 Issue 有多条候选主 Flow」—— **必须人工消歧**，不自动选一条。

    为什么不能自动选：候选之间没有可靠优先级。按时间取最新 = 把「谁最后写过」当成
    「谁是对的」；按 flow 名排序 = 凭空造语义。两种都会静默把一条 Issue 绑到不该绑的
    Flow 上，而阶段树一旦生成就跟着错（且下游读到的是「有主 Flow」这个假事实）。

    Attributes:
        conflicts: ``[{"issue_id", "reason", "candidates": [{id, flow, source, ...}]}]``
    """

    def __init__(self, conflicts: list[dict]):
        self.conflicts = conflicts
        lines = [
            f"{c.get('issue_id')} ({c.get('reason')}): "
            + ", ".join(
                f"binding#{b.get('id')}={b.get('flow')}" for b in c.get("candidates", [])
            )
            for c in conflicts
        ]
        super().__init__("flow_binding_primary_ambiguous: " + "; ".join(lines))


#: 已告警过的冲突集（进程内去重）—— ``ensure_schema`` 会被每次读写调用，
#: 同一批冲突不应把日志刷成噪声；换进程/换库会重新告警一次。
_WARNED_BINDING_CONFLICTS: set[str] = set()


def _flow_binding_uniqueness_violations(conn: sqlite3.Connection) -> list[dict]:
    """**只读**：盘点已分类行里违反唯一性的组（主 Flow／Sub Flow 作用域）。"""
    conflicts: list[dict] = []
    for row in conn.execute(
        "SELECT issue_id, COUNT(*) AS n FROM issue_flow_bindings"
        " WHERE binding_role = 'primary' AND state = 'active'"
        " GROUP BY issue_id HAVING n > 1"
    ).fetchall():
        issue_id = str(row["issue_id"])
        candidates = [
            dict(r)
            for r in conn.execute(
                "SELECT id, issue_id AS story_id, flow, bound_by, reason, source, created_at"
                " FROM issue_flow_bindings"
                " WHERE issue_id = ? AND binding_role = 'primary' AND state = 'active'"
                " ORDER BY id",
                (issue_id,),
            ).fetchall()
        ]
        conflicts.append(
            {"issue_id": issue_id, "reason": "duplicate_active_primary", "candidates": candidates}
        )
    for row in conn.execute(
        "SELECT scope_kind, scope_id, COUNT(*) AS n FROM issue_flow_bindings"
        " WHERE binding_role = 'sub' AND state = 'active'"
        " GROUP BY scope_kind, scope_id HAVING n > 1"
    ).fetchall():
        scope_kind, scope_id = str(row["scope_kind"]), str(row["scope_id"])
        candidates = [
            dict(r)
            for r in conn.execute(
                "SELECT id, issue_id AS story_id, flow, bound_by, reason, source, created_at"
                " FROM issue_flow_bindings"
                " WHERE binding_role = 'sub' AND state = 'active'"
                "   AND scope_kind = ? AND scope_id = ?"
                " ORDER BY id",
                (scope_kind, scope_id),
            ).fetchall()
        ]
        conflicts.append(
            {
                "issue_id": str(candidates[0]["story_id"]) if candidates else "",
                "reason": "duplicate_active_sub",
                "scope_kind": scope_kind,
                "scope_id": scope_id,
                "candidates": candidates,
            }
        )
    return conflicts


def _warn_binding_conflicts(conflicts: list[dict]) -> None:
    """把「待人工消歧」的候选打到 stderr 同款的标准输出（进程内只告警一次）。"""
    key = ";".join(
        sorted(f"{c.get('issue_id')}:{c.get('reason')}" for c in conflicts)
    )
    if key in _WARNED_BINDING_CONFLICTS:
        return
    _WARNED_BINDING_CONFLICTS.add(key)
    print(
        "[flow.db] 036 绑定迁移：以下 Issue 有多条候选主 Flow，**保持未分类**（未自动选择）。"
        " 消歧步骤见 db.migrate_flow_binding_roles 的文档。",
        flush=True,
    )
    for c in conflicts:
        picked = "; ".join(
            f"binding#{b.get('id')} flow={b.get('flow')!r} source={b.get('source')!r}"
            f" bound_by={b.get('bound_by')!r} at={b.get('created_at')}"
            for b in c.get("candidates", [])
        )
        print(f"  - {c.get('issue_id')} [{c.get('reason')}] {picked}", flush=True)


def _migrate_flow_binding_roles(conn: sqlite3.Connection, *, strict: bool = False) -> dict:
    """把 036 之前的老绑定行分类 —— **唯一实现点** · The single backfill point.

    口径（机械可判，**不猜**）：

      - ``binding_role='primary'``、``scope_kind='issue'``、``scope_id=issue_id``、
        ``state='active'``、``origin='legacy'``
      - ``flow_version`` / ``flow_digest`` **一个字都不动**：老行没有版本事实，
        保持空串就是如实取值（读侧标 legacy），拿今天的模板回填 = 伪造当时的事实。
      - 未绑定任何 Flow 的 Issue 本来就没有行 ⇒ 保持 ``unbound``（本函数不造行）。

    幂等：判据是「``binding_role`` 为空串」这一**数据条件**，不是一次性标记 ——
    回填过即无候选行；重复执行不新增行、不改已分类行。

    Args:
        strict: ``True`` = 有歧义就**抛** :class:`FlowBindingMigrationConflict`
            （运维 / 测试用，明确报错并列出候选）；
            ``False`` = 只回填无歧义的行，歧义行**留作未分类**并告警
            （``ensure_schema()`` 用这条：一条脏数据不该让整个库读不了）。

    Returns:
        ``{"pending": n, "backfilled": n, "conflicts": [...]}``
    """
    columns = _table_columns(conn, "issue_flow_bindings")
    report: dict[str, Any] = {"pending": 0, "backfilled": 0, "conflicts": []}
    if "binding_role" not in columns:
        # 列还没补上（正常不会到这：ensure_schema 先补列再调本函数）——不猜、不写。
        return report

    pending = conn.execute(
        "SELECT id, issue_id, flow, bound_by, reason, source, created_at"
        " FROM issue_flow_bindings WHERE COALESCE(binding_role, '') = ''"
        " ORDER BY issue_id, id"
    ).fetchall()
    report["pending"] = len(pending)

    if pending:
        has_primary = {
            str(r[0])
            for r in conn.execute(
                "SELECT issue_id FROM issue_flow_bindings"
                " WHERE binding_role = 'primary' AND state = 'active'"
            ).fetchall()
        }
        by_issue: dict[str, list[dict]] = {}
        for row in pending:
            by_issue.setdefault(str(row["issue_id"]), []).append(dict(row))

        clean_issues: list[str] = []
        for issue_id, rows in by_issue.items():
            # 两种情况都算歧义：
            #  ① 同一 Issue 有多条未分类候选 —— 选哪条都是猜；
            #  ② 它已经有一个 active 主 Flow，同时还有未分类老行 —— 老行是不是
            #     「被换掉的前一版主 Flow」？没有 superseded 记录就无从判断。
            if len(rows) > 1:
                reason = "multiple_candidates"
            elif issue_id in has_primary:
                reason = "already_has_active_primary"
            else:
                clean_issues.append(issue_id)
                continue
            report["conflicts"].append(
                {"issue_id": issue_id, "reason": reason, "candidates": rows}
            )

        if report["conflicts"]:
            if strict:
                raise FlowBindingMigrationConflict(report["conflicts"])
            _warn_binding_conflicts(report["conflicts"])

        if clean_issues:
            marks = ",".join("?" * len(clean_issues))
            cur = conn.execute(
                "UPDATE issue_flow_bindings"
                "   SET binding_role = 'primary', scope_kind = 'issue',"
                "       scope_id = issue_id, state = 'active', origin = 'legacy'"
                f" WHERE COALESCE(binding_role, '') = '' AND issue_id IN ({marks})",
                tuple(clean_issues),
            )
            report["backfilled"] = cur.rowcount

    # 索引在回填**之后**建：歧义行仍是未分类 ⇒ 不参与部分唯一索引，索引建得起来。
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ifb_primary_active"
            " ON issue_flow_bindings(issue_id)"
            " WHERE binding_role = 'primary' AND state = 'active'"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ifb_sub_scope_active"
            " ON issue_flow_bindings(scope_kind, scope_id)"
            " WHERE binding_role = 'sub' AND state = 'active'"
        )
    except sqlite3.IntegrityError as exc:
        # 已分类行自身就重复（索引缺失期间被写坏）⇒ 无法自动修，按冲突上报。
        raise FlowBindingMigrationConflict(_flow_binding_uniqueness_violations(conn)) from exc
    return report


def migrate_flow_binding_roles(*, strict: bool = True) -> dict:
    """手动执行 / 复核 036 的绑定分类迁移 · Operator entry point.

    人工消歧步骤（同一 Issue 多条候选主 Flow）:

    1. ``sqlite3 ~/.shepherd/data/flow.db`` 查候选（本函数抛出的 ``conflicts`` 已列出
       ``binding#id / flow / source / created_at``）。
    2. 决定哪一条是主 Flow；**不是**它选中的那些行显式判为历史：
       ``UPDATE issue_flow_bindings SET binding_role='primary', scope_kind='issue',
       scope_id=issue_id, state='superseded', origin='legacy',
       superseded_at_ms=<epoch_ms> WHERE id=<要停用的行>;``
    3. 选中的行按 ``strict`` 的口径分类（或让本函数再跑一次自动回填剩下的唯一候选）。
    4. 备份后按需把 ``issues.flow`` 对齐到新的主 Flow（读面以绑定行为准，
       这一步只修投影，不造历史）。
    5. 再跑一次本函数（``strict=True``）确认 ``conflicts == []``。

    ``ensure_schema()`` 走 ``strict=False``：读路径不因一条脏数据起不来。
    """
    ensure_schema()  # 补列 + 非严格回填 + 建索引（幂等）
    conn = _connect()
    try:
        report = _migrate_flow_binding_roles(conn, strict=strict)
        conn.commit()
    finally:
        conn.close()
    return report


def _ensure_avatar_state_column(conn: sqlite3.Connection) -> None:
    """幂等迁移：为 avatar_incarnations 补 ``state`` 生命周期列（C2）。

    与 ``_ensure_story_content_column`` 同模式：新库由 CREATE TABLE 直接带列；
    旧库（C1 建的表）PRAGMA table_info 检测后 ALTER TABLE ADD COLUMN 补齐。

    ⚠️ 补列同时**回填终态**：C1 的行没有 state 列，ADD COLUMN 会把它们一律置为
    默认 'active' —— 那些**已经记了「止」**（``ended_at`` 非空）的历史行因此会被
    误算成「活跃」，把并发额度凭空占满。回填把这类行的 state 纠正为 'released'，
    使 ``state='released' ⟺ ended_at IS NOT NULL`` 这条不变式在迁移后立即成立。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(avatar_incarnations)")}
    if not cols:
        return  # 表尚未创建（CREATE TABLE IF NOT EXISTS 在前，正常不会走到这里）
    if "state" not in cols:
        conn.execute(
            "ALTER TABLE avatar_incarnations ADD COLUMN state TEXT NOT NULL DEFAULT 'active'"
        )
        # 回填**只在刚补列时**做：ADD COLUMN 把这批老行一律置成 'active'，
        # 其中有「止」的那些必须纠正回 'released'。
        # （不回填老库的既有 state 列：ensure_schema 会被**每次读**调用，
        #   无条件 UPDATE 等于让只读路径每次都抢写锁 —— 不必要，也有风险。）
        conn.execute(
            "UPDATE avatar_incarnations SET state = 'released' "
            "WHERE ended_at IS NOT NULL AND state != 'released'"
        )


def _ensure_business_line_columns(conn: sqlite3.Connection) -> None:
    """幂等迁移：为旧 ``business_lines`` 表补「生效层 / 归属」列。

    与 ``_ensure_avatar_state_column`` 同模式：新库由 CREATE TABLE 直接带列；
    旧库（021 建的表，只有 7 列）PRAGMA table_info 检测后 ALTER TABLE ADD COLUMN 补齐。
    **列不存在时补、存在时跳过**（``ensure_schema`` 被每次读写调用，必须幂等且不报错）。

    ⚠️ 迁移侧同列声明在 ``migrations/022_business_line_effective_layer.sql`` ——
    两处 DDL **逐列一致**（列名 + 声明），改一处要改两处。

    两列都**不回填**：老库的历史行没有「生效层」这个事实，ADD COLUMN 的默认空串
    正是如实取值（「未登记过层」）。拿今天的分层结果回填历史行 = 编造当时的事实。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(business_lines)")}
    if not cols:
        return  # 表尚未创建（CREATE TABLE IF NOT EXISTS 在前，正常不会走到这里）
    for name, ddl in (
        ("effective_layer", "TEXT NOT NULL DEFAULT ''"),
        ("owner_profile", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE business_lines ADD COLUMN {name} {ddl}")


def _ensure_acceptance_state_superseded(conn: sqlite3.Connection) -> None:
    """幂等迁移：给 ``acceptance_tasks.state`` 的 CHECK 补 ``'superseded'``（批 D · 029）。

    **为什么需要重建表**：SQLite 改不了 ``CHECK``，只能「建新表 → 搬数据 → 删旧表 →
    改名 → 重建索引与触发器」。所以判断条件读的是 ``sqlite_master.sql`` 里有没有这个值，
    而不是列是否存在（列一直都在）。

    **为什么必须在运行时自愈**：本仓约定 ``flow.db`` 的表由 ``ensure_schema()`` 幂等
    自愈、**不跑** MigrationRunner（见 migrations/020 头注释与 install.sh 的 doctor
    说明）。只写进 ``migrations/029_*.sql`` 的老问题就是「测试绿、生产炸」：
    存量库的 CHECK 还是四个值，命令服务写 ``superseded`` 会撞约束。
    ``migrations/029_acceptance_superseded.sql`` 是同一件事的可审阅副本 —— **改一处要改两处**。

    ``ensure_schema()`` 被每次读写调用 ⇒ 健康库上只多一条 ``sqlite_master`` 查询，
    不拿写锁；重建只在「真的缺这个值」时发生一次。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'acceptance_tasks'"
    ).fetchone()
    if row is None or "'superseded'" in str(row[0] or ""):
        return  # 表还没建（上面的 CREATE 会带新值）/ 已经带新值（重建过即返回）

    # 先把前面几步已补的 DDL 落地，再显式拿写锁；拿到锁后**重查一次**，
    # 避免两个进程同时自愈时后者按过期快照再重建一遍（重建本身也无损，但没必要）。
    conn.commit()
    # 重建期间关掉 FK 校验（SQLite 官方建议的做法）：这里**只搬不改**，
    # 不该因为存量的孤儿行让整个自愈失败（那会把「能起的库」变成「起不来」）。
    # PRAGMA 在事务内是空操作 ⇒ 必须在 BEGIN 之前发。
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        fresh = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'acceptance_tasks'"
        ).fetchone()
        if fresh is None or "'superseded'" in str(fresh[0] or ""):
            conn.commit()
            return
        conn.execute("DROP TABLE IF EXISTS acceptance_tasks__new")
        conn.execute(
            """
            CREATE TABLE acceptance_tasks__new (
              acceptance_id    TEXT PRIMARY KEY,
              delivery_id      TEXT NOT NULL,
              criteria_version TEXT NOT NULL,
              assignee_uid     TEXT NOT NULL,
              state            TEXT NOT NULL DEFAULT 'open'
                               CHECK (state IN ('open','in_review','done','cancelled','superseded')),
              verdict          TEXT CHECK (verdict IN ('pass','reject','undecidable')),
              self_review      INTEGER NOT NULL DEFAULT 0,
              evidence_json    TEXT NOT NULL DEFAULT '{}',
              created_at_ms    INTEGER NOT NULL,
              decided_at_ms    INTEGER,
              FOREIGN KEY (delivery_id) REFERENCES delivery_manifests(delivery_id) ON DELETE CASCADE
            )
            """
        )
        # 按列名搬（不写 SELECT *）—— 列顺序变了也不会错位。
        conn.execute(
            "INSERT INTO acceptance_tasks__new "
            "(acceptance_id, delivery_id, criteria_version, assignee_uid, state, verdict,"
            " self_review, evidence_json, created_at_ms, decided_at_ms) "
            "SELECT acceptance_id, delivery_id, criteria_version, assignee_uid, state, verdict,"
            " self_review, evidence_json, created_at_ms, decided_at_ms FROM acceptance_tasks"
        )
        conn.execute("DROP TABLE acceptance_tasks")  # 连带丢掉旧索引与触发器（下面重建）
        conn.execute("ALTER TABLE acceptance_tasks__new RENAME TO acceptance_tasks")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_at_open "
            "ON acceptance_tasks(delivery_id) WHERE state IN ('open','in_review')"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_at_assignee ON acceptance_tasks(assignee_uid, state)"
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_verdict_immutable
            BEFORE UPDATE OF verdict ON acceptance_tasks
            WHEN OLD.verdict IS NOT NULL AND NEW.verdict IS NOT NULL AND NEW.verdict != OLD.verdict
            BEGIN SELECT RAISE(ABORT, 'verdict is immutable; create a new acceptance attempt'); END
            """
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


_AGENT_BRANCH_DELIVERY_REBUILD_COLUMNS: tuple[str, ...] = (
    "delivery_id", "task_id", "run_id", "claim_id", "fence", "artifacts_json",
    "env_json", "commands_json", "manifest_digest", "evidence_level",
    "submitted_by_uid", "submitted_at_ms", "state",
    "source_kind", "agent_run_id", "branch_id", "base_commit", "snapshot_commit",
    "head_commit", "patch_digest", "env_fingerprint_json", "context_delta_ref",
    "manifest_json",
)

_AGENT_BRANCH_ACCEPTANCE_REBUILD_COLUMNS: tuple[str, ...] = (
    "acceptance_id", "delivery_id", "criteria_version", "assignee_uid", "state",
    "verdict", "self_review", "evidence_json", "created_at_ms", "decided_at_ms",
    "assignee_kind", "assignee_ref", "grant_json",
)

_DELIVERY_MANIFESTS_CREATE_SQL: str = """
    CREATE TABLE delivery_manifests__new (
      delivery_id      TEXT PRIMARY KEY,
      source_kind      TEXT NOT NULL DEFAULT 'task_delivery'
                       CHECK (source_kind IN ('task_delivery','agent_run')),
      task_id          TEXT,
      run_id           TEXT NOT NULL DEFAULT '',
      claim_id         TEXT NOT NULL DEFAULT '',
      fence            INTEGER NOT NULL DEFAULT 0,
      artifacts_json   TEXT NOT NULL,
      env_json         TEXT NOT NULL DEFAULT '{}',
      commands_json    TEXT NOT NULL DEFAULT '[]',
      manifest_digest  TEXT NOT NULL,
      evidence_level   TEXT NOT NULL DEFAULT 'verified'
                       CHECK (evidence_level IN ('verified','declared')),
      submitted_by_uid TEXT NOT NULL,
      submitted_at_ms  INTEGER NOT NULL,
      state            TEXT NOT NULL DEFAULT 'submitted'
                       CHECK (state IN ('submitted','accepted','rejected','undecidable','superseded')),
      agent_run_id     TEXT,
      branch_id        TEXT,
      base_commit      TEXT NOT NULL DEFAULT '',
      snapshot_commit  TEXT NOT NULL DEFAULT '',
      head_commit      TEXT NOT NULL DEFAULT '',
      patch_digest     TEXT NOT NULL DEFAULT '',
      env_fingerprint_json TEXT NOT NULL DEFAULT '{}',
      context_delta_ref    TEXT NOT NULL DEFAULT '',
      manifest_json        TEXT NOT NULL DEFAULT '{}',
      FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE,
      FOREIGN KEY (agent_run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
    )
"""

#: 050 · agent_runs 的 cron 反查索引（Cron ↔ agent_runs 链接）。
#: 与 ``_AGENT_BRANCH_GENERALIZED_INDEXES`` 一起参与索引缺失盘点 —— 否则在健康的
#: 老 flow.db 上（表/列都齐）``ensure_schema()`` 不会重跑 044 的 DDL 段，新索引
#: 永远落不下去。
_AGENT_RUN_EXTRA_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "idx_ar_source_job",
        "CREATE INDEX IF NOT EXISTS idx_ar_source_job"
        " ON agent_runs(source_job_id, created_at_ms)",
    ),
)

#: 044 泛化键的索引（表形态到位之后才能建；旧形态上 CREATE INDEX 会 no such column）。
_AGENT_BRANCH_GENERALIZED_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "idx_dm_digest",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_digest"
        " ON delivery_manifests(task_id, manifest_digest)"
        " WHERE state NOT IN ('superseded')",
    ),
    (
        "idx_dm_agent_run_digest",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_agent_run_digest"
        " ON delivery_manifests(agent_run_id, manifest_digest)"
        " WHERE agent_run_id IS NOT NULL AND agent_run_id != ''"
        " AND state NOT IN ('superseded')",
    ),
    (
        "idx_dm_task",
        "CREATE INDEX IF NOT EXISTS idx_dm_task"
        " ON delivery_manifests(task_id, submitted_at_ms)",
    ),
    (
        "idx_dm_agent_run",
        "CREATE INDEX IF NOT EXISTS idx_dm_agent_run"
        " ON delivery_manifests(agent_run_id, submitted_at_ms)",
    ),
    (
        "idx_at_open",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_at_open"
        " ON acceptance_tasks(delivery_id) WHERE state IN ('open','in_review')",
    ),
    (
        "idx_at_assignee",
        "CREATE INDEX IF NOT EXISTS idx_at_assignee ON acceptance_tasks(assignee_uid, state)",
    ),
    (
        "idx_at_assignee_ref",
        "CREATE INDEX IF NOT EXISTS idx_at_assignee_ref"
        " ON acceptance_tasks(assignee_kind, assignee_ref, state)",
    ),
)

_ACCEPTANCE_TASKS_CREATE_SQL: str = """
    CREATE TABLE acceptance_tasks__new (
      acceptance_id    TEXT PRIMARY KEY,
      delivery_id      TEXT NOT NULL,
      criteria_version TEXT NOT NULL,
      assignee_uid     TEXT NOT NULL DEFAULT '',
      assignee_kind    TEXT NOT NULL DEFAULT ''
                       CHECK (assignee_kind IN ('','human','agent')),
      assignee_ref     TEXT NOT NULL DEFAULT '',
      grant_json       TEXT NOT NULL DEFAULT '{}',
      state            TEXT NOT NULL DEFAULT 'open'
                       CHECK (state IN ('open','in_review','done','cancelled','superseded')),
      verdict          TEXT CHECK (verdict IN ('pass','reject','undecidable')),
      self_review      INTEGER NOT NULL DEFAULT 0,
      evidence_json    TEXT NOT NULL DEFAULT '{}',
      created_at_ms    INTEGER NOT NULL,
      decided_at_ms    INTEGER,
      FOREIGN KEY (delivery_id) REFERENCES delivery_manifests(delivery_id) ON DELETE CASCADE
    )
"""


def _agent_branch_rebuild_needed(conn: sqlite3.Connection) -> list[str]:
    """返回需要按 044 形态整表重建的表名（空列表 = 健康库，只读两条查询）。"""
    needed: list[str] = []
    dm = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'delivery_manifests'"
    ).fetchone()
    if dm is not None:
        cols = {row["name"]: row for row in conn.execute("PRAGMA table_info(delivery_manifests)")}
        if "source_kind" not in cols or int(cols["task_id"]["notnull"]) == 1:
            needed.append("delivery_manifests")
    at = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'acceptance_tasks'"
    ).fetchone()
    if at is not None:
        cols_at = {row["name"] for row in conn.execute("PRAGMA table_info(acceptance_tasks)")}
        if "assignee_kind" not in cols_at or "'superseded'" not in str(at[0] or ""):
            needed.append("acceptance_tasks")
    return needed


def _ensure_agent_branch_schema(conn: sqlite3.Connection) -> None:
    """幂等迁移 · 044：子智能体分支 / 可恢复运行表 + 交付与验收两表泛化。

    **新表**（agent_branches / agent_runs / agent_branch_merges / agent_attempts /
    agent_checkpoints / agent_effects / agent_events）由
    :func:`_ensure_state_integrity_schema` 的 ``CREATE TABLE IF NOT EXISTS`` 落地，
    这里只负责**整表重建** ``delivery_manifests`` 与 ``acceptance_tasks``：

    - ``delivery_manifests.task_id`` 从 ``NOT NULL`` 改为可空（agent run handoff 没有
      task）+ 新增 ``source_kind`` / ``agent_run_id`` / 分支提交字段；
    - ``acceptance_tasks`` 新增 ``assignee_kind`` / ``assignee_ref`` / ``grant_json``
      （并顺带补齐 029 的 ``'superseded'``）。
    SQLite 改不了列可空性与表级 CHECK ⇒ 只能「建新表 → 按列名搬 → 删旧表 → 改名 →
    重建索引/触发器」。``migrations/044_agent_branches.sql`` 是同一件事的可审阅副本
    —— **改一处要改两处**。

    ``ensure_schema()`` 被每次读写调用 ⇒ 健康库上只多两次 ``sqlite_master`` /
    ``PRAGMA`` 查询，不拿写锁；重建只在「真的还是旧形态」时发生一次。
    """
    def _missing_indexes() -> list[str]:
        present = {
            str(row[0] or "")
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        return [
            name
            for name, _ in (*_AGENT_BRANCH_GENERALIZED_INDEXES, *_AGENT_RUN_EXTRA_INDEXES)
            if name not in present
        ]

    if not _agent_branch_rebuild_needed(conn) and not _missing_indexes():
        return

    # 先把前面几步已补的 DDL 落地，再显式拿写锁；拿到锁后**重查一次**，
    # 避免两个进程同时自愈时后者按过期快照再重建一遍（重建本身也无损，但没必要）。
    conn.commit()
    # 重建期间关掉 FK 校验（SQLite 官方建议）：这里**只搬不改**，不该因为存量孤儿行
    # 让自愈失败。PRAGMA 在事务内是空操作 ⇒ 必须在 BEGIN 之前发。
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        needed = _agent_branch_rebuild_needed(conn)
        if "delivery_manifests" in needed:
            conn.execute("DROP TABLE IF EXISTS delivery_manifests__new")
            conn.execute(_DELIVERY_MANIFESTS_CREATE_SQL)
            old_cols = {row["name"] for row in conn.execute("PRAGMA table_info(delivery_manifests)")}
            common = [c for c in _AGENT_BRANCH_DELIVERY_REBUILD_COLUMNS if c in old_cols]
            names = ", ".join(common)
            conn.execute(
                f"INSERT INTO delivery_manifests__new ({names}) SELECT {names} FROM delivery_manifests"
            )
            # SQLite 不允许 DROP 被别的表触发器体引用着的表（flow_tasks 上的
            # trg_task_no_delete_with_delivery 会读 delivery_manifests）⇒ 先卸下再装回。
            conn.execute("DROP TRIGGER IF EXISTS trg_task_no_delete_with_delivery")
            conn.execute("DROP TABLE delivery_manifests")  # 连带丢掉旧索引
            conn.execute("ALTER TABLE delivery_manifests__new RENAME TO delivery_manifests")
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_task_no_delete_with_delivery
                BEFORE DELETE ON flow_tasks
                WHEN EXISTS (
                  SELECT 1 FROM delivery_manifests d
                   WHERE d.task_id = OLD.id AND d.state != 'superseded'
                )
                BEGIN
                  SELECT RAISE(ABORT, 'task_has_delivery: archive instead of delete');
                END
                """
            )
        if "acceptance_tasks" in needed:
            conn.execute("DROP TABLE IF EXISTS acceptance_tasks__new")
            conn.execute(_ACCEPTANCE_TASKS_CREATE_SQL)
            old_cols = {row["name"] for row in conn.execute("PRAGMA table_info(acceptance_tasks)")}
            common = [c for c in _AGENT_BRANCH_ACCEPTANCE_REBUILD_COLUMNS if c in old_cols]
            names = ", ".join(common)
            conn.execute(
                f"INSERT INTO acceptance_tasks__new ({names}) SELECT {names} FROM acceptance_tasks"
            )
            conn.execute("DROP TABLE acceptance_tasks")  # 连带丢掉旧索引与触发器（下面重建）
            conn.execute("ALTER TABLE acceptance_tasks__new RENAME TO acceptance_tasks")
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_verdict_immutable
                BEFORE UPDATE OF verdict ON acceptance_tasks
                WHEN OLD.verdict IS NOT NULL AND NEW.verdict IS NOT NULL AND NEW.verdict != OLD.verdict
                BEGIN SELECT RAISE(ABORT, 'verdict is immutable; create a new acceptance attempt'); END
                """
            )
        # 泛化键索引统一补齐：重建后两表已是新形态；新形态缺索引（只补过表没补索引）
        # 也在这里补。IF NOT EXISTS 幂等。
        for _, ddl in (*_AGENT_BRANCH_GENERALIZED_INDEXES, *_AGENT_RUN_EXTRA_INDEXES):
            conn.execute(ddl)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _ensure_approval_schema(conn: sqlite3.Connection) -> None:
    """审批表 + 增量列 + 授权表 · Let the approval engine land its own schema.

    ``approval_requests`` 与 flow.db **同库**（:func:`shepherd.paths.get_flow_db_path`），
    但 DDL 住在 ``approval/engine.py`` —— 那里是唯一真源。本函数只**请引擎自愈**
    （``CREATE TABLE IF NOT EXISTS`` + 补 ``decided_by_name`` / ``decided_by_uid`` /
    ``scope`` + ``approval_grants`` 表 · #213），不在这里抄第二份
    ``CREATE TABLE``：抄一份就多一个漂移面，且漂移只在生产暴露。

    为什么 flow.db 要管这件事：``RUNTIME_REQUIRED_COLUMNS`` 里有
    ``approval_requests.decided_by_name``。若全新库上这张表不由 ``ensure_schema()``
    建出来，doctor 的「必需列全部就位」判据就永远差一列；把这一列从清单里删掉又会
    让**老库**（表在、列缺）的缺口看不见 —— 两头都不能要。

    幂等：引擎侧先查 ``PRAGMA table_info`` 再 ``ALTER``；导入只在首次付一次代价。
    """
    from shepherd.approval.engine import ensure_schema_on as _approval_schema_on

    _approval_schema_on(conn)


def _ensure_state_integrity_schema(conn: sqlite3.Connection) -> None:
    """幂等落地 023 / 024 / 025 / 026 的运行时 schema · Runtime schema for the integrity layer.

    **为什么在这里而不是只留在 migrations/**：本仓约定 ``flow.db`` 的表由各模块
    ``ensure_schema()`` 自愈（见 migrations/020 头注释、``scripts/install.sh`` 的
    doctor 说明）—— 迁移文件是新鲜安装与 repair 的基线，**生产库不跑 MigrationRunner**
    （``run_all()`` 会 ALTER 本库没有的表）。之前这一层的 DDL 只写进了迁移文件，
    结果是：``api/`` 在任何真实安装上都起不来（认证要 ``agent_keys``、读模型要
    ``project_members``），``flow/commands.py`` 一调就 ``no such table``。

    三条纪律（与迁移文件逐条一致，**不改语义**）:

    1. 列：``PRAGMA table_info`` 检测后再 ``ALTER TABLE ADD COLUMN``（幂等）。
    2. 表 / 索引 / 触发器：一律 ``CREATE … IF NOT EXISTS``。
    3. **024 只建表与触发器，绝不插入 ``gate_policy`` 行** —— 空表 = 全关；
       触发器的 ``WHEN EXISTS(enforce=1)`` 在空表上恒假，装完对现有行为零影响。

    ⚠️ 触发器与 ``idx_fs_*_page`` 索引引用 023 / 026 新增的列（``project_id`` /
    ``deleted_at_ms``）⇒ 必须先补列、后跑这段脚本（本函数内就是这个顺序）。
    ⚠️ 与 migrations/023·024·025·026 的 DDL **逐条一致**（列名、约束、索引、触发器
    body），改一处要改两处。
    """
    added: set[str] = set()
    for table, column, ddl in _RUNTIME_COLUMN_DDL:
        columns = _table_columns(conn, table)
        if columns and column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            added.add(f"{table}.{column}")
    # 034：项目 KEY / Issue 编号（索引与序号表；列在上面已补）
    conn.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prj_key ON projects(project_key)
            WHERE project_key != '';
        CREATE UNIQUE INDEX IF NOT EXISTS idx_issue_key ON issues(issue_key)
            WHERE issue_key != '';
        CREATE TABLE IF NOT EXISTS project_issue_seq (
            project_id  TEXT PRIMARY KEY,
            next_value  INTEGER NOT NULL DEFAULT 1
        );

        -- 项目归属唯一真相的约束：同一项目内编号不重复
        CREATE UNIQUE INDEX IF NOT EXISTS idx_issue_prj_no
            ON issues(project_id, issue_number)
            WHERE project_id != '' AND issue_number > 0;

        -- 编号一经分配不可改（空 ⇒ 尚未分配，允许首次写入）。
        -- 用触发器而不是只靠调用方自觉：UPDATE 语句绕过任何服务层也拦得住。
        CREATE TRIGGER IF NOT EXISTS trg_issue_key_immutable
        BEFORE UPDATE OF issue_key ON issues
        WHEN OLD.issue_key != '' AND NEW.issue_key != OLD.issue_key
        BEGIN
            SELECT RAISE(ABORT, 'issue_key_immutable');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_project_key_immutable
        BEFORE UPDATE OF project_key ON projects
        WHEN OLD.project_key != '' AND NEW.project_key != OLD.project_key
        BEGIN
            SELECT RAISE(ABORT, 'project_key_immutable');
        END;

        -- 052（0.4.0 · #246/#283）：项目级 Task 序列 + task_key 唯一 / 不可变。
        -- 号一经写入不可改（NULL = 尚未发号，允许首次写入）；同一项目内不重复。
        CREATE TABLE IF NOT EXISTS project_task_seq (
            project_id  TEXT PRIMARY KEY,
            next_value  INTEGER NOT NULL DEFAULT 1
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_ft_task_key
            ON flow_tasks(project_id, task_key)
            WHERE task_key IS NOT NULL;
        -- 065（0.6.0 · #326）：task_key 受审计改号的**瞬时**守卫表（正常恒为空）。
        -- 守卫表 + 触发器由 ``ensure_task_key_rekey_schema`` 落地（触发器要按现状重建，
        -- 不能靠 IF NOT EXISTS，否则 052 的旧谓词会静默留着）。
        CREATE TABLE IF NOT EXISTS task_key_rekey_guard (
            task_id       TEXT PRIMARY KEY,
            actor_uid     TEXT NOT NULL DEFAULT '',
            reason        TEXT NOT NULL DEFAULT '',
            created_at_ms INTEGER NOT NULL DEFAULT 0
        );
        """
    )

    # jscpd:ignore-start
    # ↑ 有意副本：这段 DDL 与 ``migrations/023·024·025`` 逐条一致 —— 迁移文件是
    #   可审阅的契约与 repair 基线，这里是**运行时落地**（flow.db 不跑
    #   MigrationRunner）。两处必须同步改，重复是设计的一部分，不是抄写失误。
    conn.executescript(
        """
        -- ═════ 023_state_integrity.sql · 核心层 ═════

        -- 一、项目成员与角色（四档：reporter / developer / maintainer / owner）
        CREATE TABLE IF NOT EXISTS project_members (
          id            INTEGER PRIMARY KEY AUTOINCREMENT,
          project_id    TEXT NOT NULL,
          uid           TEXT NOT NULL,
          role          TEXT NOT NULL CHECK (role IN ('reporter','developer','maintainer','owner')),
          granted_by    TEXT NOT NULL,
          granted_at_ms INTEGER NOT NULL,
          revoked_at_ms INTEGER,
          revoked_by    TEXT NOT NULL DEFAULT '',
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pm_active
          ON project_members(project_id, uid) WHERE revoked_at_ms IS NULL;
        CREATE INDEX IF NOT EXISTS idx_pm_uid ON project_members(uid, revoked_at_ms);

        -- Owner 授予必须人类二次确认：AI 只能提议
        CREATE TABLE IF NOT EXISTS pending_grants (
          id             TEXT PRIMARY KEY,
          project_id     TEXT NOT NULL,
          subject_uid    TEXT NOT NULL,
          target_role    TEXT NOT NULL CHECK (target_role IN ('reporter','developer','maintainer','owner')),
          proposed_by    TEXT NOT NULL,
          reason         TEXT NOT NULL DEFAULT '',
          state          TEXT NOT NULL DEFAULT 'pending'
                         CHECK (state IN ('pending','approved','rejected','expired')),
          created_at_ms  INTEGER NOT NULL,
          decided_at_ms  INTEGER,
          decided_by     TEXT NOT NULL DEFAULT '',
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_pg_pending ON pending_grants(state, created_at_ms);

        -- 上层应用的扩展字段定义（Owner 维护）
        CREATE TABLE IF NOT EXISTS project_field_defs (
          id           INTEGER PRIMARY KEY AUTOINCREMENT,
          project_id   TEXT NOT NULL,
          key          TEXT NOT NULL,
          type         TEXT NOT NULL CHECK (type IN ('string','number','bool','enum','date')),
          required     INTEGER NOT NULL DEFAULT 0,
          enum_json    TEXT NOT NULL DEFAULT '[]',
          created_at_ms INTEGER NOT NULL,
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pfd_key ON project_field_defs(project_id, key);

        -- 二、任务依赖（领取时校验）
        CREATE TABLE IF NOT EXISTS task_dependencies (
          task_id     TEXT NOT NULL,
          depends_on  TEXT NOT NULL,
          created_at_ms INTEGER NOT NULL,
          PRIMARY KEY (task_id, depends_on),
          FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE,
          FOREIGN KEY (depends_on) REFERENCES flow_tasks(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_td_dep ON task_dependencies(depends_on);

        -- 三、任务领取（唯一有效领取由部分唯一索引保证）
        CREATE TABLE IF NOT EXISTS task_claims (
          claim_id             TEXT PRIMARY KEY,
          task_id              TEXT NOT NULL,
          uid                  TEXT NOT NULL,
          agent_id             TEXT NOT NULL DEFAULT '',
          fence                INTEGER NOT NULL,
          state                TEXT NOT NULL
                               CHECK (state IN ('active','released','expired','revoked','revoked_no_artifact')),
          lease_expires_at_ms  INTEGER NOT NULL,
          created_at_ms        INTEGER NOT NULL,
          released_at_ms       INTEGER,
          release_reason       TEXT NOT NULL DEFAULT '',
          handoff_commit       TEXT NOT NULL DEFAULT '',
          on_behalf_uid        TEXT NOT NULL DEFAULT '',
          FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tc_active
          ON task_claims(task_id) WHERE state = 'active';
        CREATE INDEX IF NOT EXISTS idx_tc_uid ON task_claims(uid, state);
        CREATE INDEX IF NOT EXISTS idx_tc_lease ON task_claims(state, lease_expires_at_ms);

        -- 四、Run（执行实例）与接管
        CREATE TABLE IF NOT EXISTS runs (
          run_id               TEXT PRIMARY KEY,
          task_id              TEXT NOT NULL,
          claim_id             TEXT NOT NULL,
          fence                INTEGER NOT NULL,
          uid                  TEXT NOT NULL,
          agent_id             TEXT NOT NULL DEFAULT '',
          device_label         TEXT NOT NULL DEFAULT '',
          branch               TEXT NOT NULL DEFAULT '',
          -- 执行侧自报的工作区标识（迁移 032）：平台不分配、不校验，
          -- 只用来在接管时告诉下一个人「上一个人可能还占着这个目录」。
          workspace_id         TEXT NOT NULL DEFAULT '',
          state                TEXT NOT NULL
                               CHECK (state IN ('running','blocked','cancel_requested','stopped','orphaned','expired')),
          started_at_ms        INTEGER NOT NULL,
          heartbeat_at_ms      INTEGER NOT NULL,
          stop_requested_at_ms INTEGER,
          stop_confirmed_at_ms INTEGER,
          ended_at_ms          INTEGER,
          note                 TEXT NOT NULL DEFAULT '',
          -- 058（0.5.0 · #314 / #315）：stop-confirm 一次写入的结果三元组。
          -- 🔴 与 _RUNTIME_COLUMN_DDL 里的同名条目逐列一致（列序放在表尾：老库是由
          --   ALTER 追加到表尾的，新鲜库也必须同序，升级窗口比对才成立）。
          outcome              TEXT NOT NULL DEFAULT 'unknown',
          result_summary       TEXT NOT NULL DEFAULT '',
          error_code           TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_run_task ON runs(task_id, state);
        CREATE INDEX IF NOT EXISTS idx_run_claim ON runs(claim_id);
        CREATE INDEX IF NOT EXISTS idx_run_hb ON runs(state, heartbeat_at_ms);

        -- 五、Git 身份绑定（人类持有 Git 账号；agent 借用）
        CREATE TABLE IF NOT EXISTS git_identities (
          id               INTEGER PRIMARY KEY AUTOINCREMENT,
          gitlab_user      TEXT NOT NULL,
          human_uid        TEXT NOT NULL,
          email            TEXT NOT NULL DEFAULT '',
          ssh_fingerprint   TEXT NOT NULL DEFAULT '',
          bound_at_ms      INTEGER NOT NULL,
          bound_by         TEXT NOT NULL,
          revoked_at_ms    INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_gi_user
          ON git_identities(gitlab_user) WHERE revoked_at_ms IS NULL;
        CREATE INDEX IF NOT EXISTS idx_gi_human ON git_identities(human_uid);

        -- 被钩子放行的提交。append-only，只增不删。
        CREATE TABLE IF NOT EXISTS pushed_commits (
          id             INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id         TEXT NOT NULL,
          task_id        TEXT NOT NULL,
          ref            TEXT NOT NULL,
          commit_sha     TEXT NOT NULL,
          parent_sha     TEXT NOT NULL DEFAULT '',
          author_name    TEXT NOT NULL DEFAULT '',
          author_email   TEXT NOT NULL DEFAULT '',
          pusher_uid     TEXT NOT NULL,
          pusher_gitlab  TEXT NOT NULL DEFAULT '',
          fence          INTEGER NOT NULL,
          accepted_at_ms INTEGER NOT NULL,
          hook_version   TEXT NOT NULL DEFAULT '',
          author_mismatch INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pc_run_sha ON pushed_commits(run_id, commit_sha);
        CREATE INDEX IF NOT EXISTS idx_pc_task ON pushed_commits(task_id, accepted_at_ms);

        -- 五、交付与独立验收（044 泛化：task 交付 + agent run handoff 共用本表）

        -- ═════ 044_agent_branches.sql · 新表（分支 / run / 尝试 / 检查点 / 副作用 / 事件）═════
        -- 🔴 与 migrations/044_agent_branches.sql 逐列一致（改一处要改两处）。
        CREATE TABLE IF NOT EXISTS agent_branches (
          branch_id              TEXT PRIMARY KEY,
          name                   TEXT NOT NULL DEFAULT '',
          project_id             TEXT,
          base_branch_id         TEXT,
          base_commit            TEXT NOT NULL DEFAULT '',
          base_snapshot_commit   TEXT NOT NULL DEFAULT '',
          base_checkpoint_id     TEXT,
          base_context_digest    TEXT NOT NULL DEFAULT '',
          base_preset_id         TEXT NOT NULL DEFAULT '',
          preset_generation      INTEGER NOT NULL DEFAULT 0,
          profile_id             TEXT,
          file_scope_json        TEXT NOT NULL DEFAULT '[]',
          workspace_ref          TEXT NOT NULL DEFAULT '',
          state                  TEXT NOT NULL DEFAULT 'open'
                                 CHECK (state IN ('open','submitted','changes_requested','accepted',
                                                  'conflicted','merged','discarded')),
          current_run_id         TEXT,
          head_commit            TEXT NOT NULL DEFAULT '',
          acceptance_state       TEXT NOT NULL DEFAULT 'not_required'
                                 CHECK (acceptance_state IN ('not_required','pending','accepted',
                                                             'rejected','superseded')),
          accepted_head_commit   TEXT NOT NULL DEFAULT '',
          accepted_patch_digest  TEXT NOT NULL DEFAULT '',
          merged_head_commit     TEXT NOT NULL DEFAULT '',
          merge_target_ref       TEXT NOT NULL DEFAULT '',
          coordination_mode      TEXT NOT NULL DEFAULT 'solo'
                                 CHECK (coordination_mode IN ('solo','team')),
          issue_id               TEXT,
          task_id                TEXT,
          env_recipe_ref         TEXT NOT NULL DEFAULT '',
          env_state              TEXT NOT NULL DEFAULT 'baseline'
                                 CHECK (env_state IN ('baseline','pending','verified','failed','drift')),
          env_fingerprint_json   TEXT NOT NULL DEFAULT '{}',
          env_verified_at_ms     INTEGER,
          created_by_uid         TEXT NOT NULL DEFAULT '',
          created_by_run_id      TEXT,
          created_at_ms          INTEGER NOT NULL,
          updated_at_ms          INTEGER NOT NULL,
          version                INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_ab_state_project ON agent_branches(state, project_id);
        CREATE INDEX IF NOT EXISTS idx_ab_created_page ON agent_branches(created_at_ms, branch_id);
        CREATE INDEX IF NOT EXISTS idx_ab_creator ON agent_branches(created_by_uid, created_at_ms);
        CREATE INDEX IF NOT EXISTS idx_ab_base ON agent_branches(base_branch_id);

        CREATE TABLE IF NOT EXISTS agent_runs (
          run_id                 TEXT PRIMARY KEY,
          kind                   TEXT NOT NULL
                                 CHECK (kind IN ('cron','subagent','manual')),
          trigger_kind           TEXT NOT NULL
                                 CHECK (trigger_kind IN ('scheduled','manual','subagent','retry','resume')),
          mode                   TEXT NOT NULL DEFAULT 'live'
                                 CHECK (mode IN ('live','dry_run')),
          parent_run_id          TEXT,
          root_run_id            TEXT NOT NULL,
          depth                  INTEGER NOT NULL DEFAULT 0,
          spawn_key              TEXT,
          owner_profile          TEXT NOT NULL DEFAULT '',
          owner_uid              TEXT NOT NULL DEFAULT '',
          project_id             TEXT,
          source_job_id          TEXT,
          source_task_id         TEXT,
          source_run_id          TEXT,
          status                 TEXT NOT NULL DEFAULT 'queued'
                                 CHECK (status IN ('queued','running','waiting','interrupted',
                                                   'succeeded','failed','cancelled')),
          version                INTEGER NOT NULL DEFAULT 1,
          active_attempt_id      TEXT,
          current_checkpoint_id  TEXT,
          definition_digest      TEXT NOT NULL DEFAULT '',
          budget_json            TEXT NOT NULL DEFAULT '{}',
          used_json              TEXT NOT NULL DEFAULT '{}',
          acceptance_state       TEXT NOT NULL DEFAULT 'not_required'
                                 CHECK (acceptance_state IN ('not_required','pending','accepted',
                                                             'rejected','superseded')),
          acceptance_ref         TEXT NOT NULL DEFAULT '',
          escalation_state       TEXT NOT NULL DEFAULT 'off'
                                 CHECK (escalation_state IN ('off','open','resolved','suppressed')),
          escalation_issue_id    TEXT NOT NULL DEFAULT '',
          cancel_requested_at_ms INTEGER,
          paused_at_ms           INTEGER,
          waiting_reason         TEXT NOT NULL DEFAULT ''
                                 CHECK (waiting_reason IN ('','needs_input','approval','budget_exhausted')),
          last_heartbeat_at_ms   INTEGER,
          error_code             TEXT NOT NULL DEFAULT '',
          error_summary          TEXT NOT NULL DEFAULT '',
          created_at_ms          INTEGER NOT NULL,
          started_at_ms          INTEGER,
          ended_at_ms            INTEGER,
          created_by_uid         TEXT NOT NULL DEFAULT '',
          request_id             TEXT NOT NULL DEFAULT '',
          branch_id              TEXT,
          role                   TEXT NOT NULL DEFAULT 'executor',
          review_of_branch_id    TEXT,
          route_id               TEXT NOT NULL DEFAULT '',
          route_kind             TEXT NOT NULL DEFAULT ''
                                 CHECK (route_kind IN ('','builtin','profile','adhoc')),
          route_snapshot_json    TEXT NOT NULL DEFAULT '{}',
          overrides_json         TEXT NOT NULL DEFAULT '{}',
          llm_provider           TEXT NOT NULL DEFAULT '',
          llm_model              TEXT NOT NULL DEFAULT '',
          context_mode           TEXT NOT NULL DEFAULT ''
                                 CHECK (context_mode IN ('','spawn','fork')),
          context_manifest_json  TEXT NOT NULL DEFAULT '{}',
          FOREIGN KEY (branch_id) REFERENCES agent_branches(branch_id) ON DELETE SET NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_ar_spawn_key
          ON agent_runs(parent_run_id, spawn_key)
          WHERE parent_run_id IS NOT NULL AND spawn_key IS NOT NULL AND spawn_key != '';
        CREATE INDEX IF NOT EXISTS idx_ar_parent ON agent_runs(parent_run_id, created_at_ms);
        CREATE INDEX IF NOT EXISTS idx_ar_branch ON agent_runs(branch_id, created_at_ms);
        CREATE INDEX IF NOT EXISTS idx_ar_owner ON agent_runs(owner_uid, created_at_ms);

        CREATE TABLE IF NOT EXISTS agent_branch_merges (
          merge_id               TEXT PRIMARY KEY,
          branch_id              TEXT NOT NULL,
          target_ref             TEXT NOT NULL DEFAULT '',
          target_old_commit      TEXT NOT NULL DEFAULT '',
          target_new_commit      TEXT NOT NULL DEFAULT '',
          base_commit            TEXT NOT NULL DEFAULT '',
          pre_rebase_head        TEXT NOT NULL DEFAULT '',
          rebased_head           TEXT NOT NULL DEFAULT '',
          strategy               TEXT NOT NULL DEFAULT 'rebase' CHECK (strategy IN ('rebase')),
          status                 TEXT NOT NULL
                                 CHECK (status IN ('applied','conflict','failed','revalidation_required')),
          conflict_files_json    TEXT NOT NULL DEFAULT '[]',
          post_rebase_verify_ref TEXT NOT NULL DEFAULT '',
          acceptance_id          TEXT NOT NULL DEFAULT '',
          actor_uid              TEXT NOT NULL DEFAULT '',
          request_id             TEXT NOT NULL DEFAULT '',
          created_at_ms          INTEGER NOT NULL,
          FOREIGN KEY (branch_id) REFERENCES agent_branches(branch_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_abm_branch ON agent_branch_merges(branch_id, created_at_ms);

        CREATE TABLE IF NOT EXISTS agent_attempts (
          attempt_id             TEXT PRIMARY KEY,
          run_id                 TEXT NOT NULL,
          attempt_no             INTEGER NOT NULL,
          status                 TEXT NOT NULL DEFAULT 'active'
                                 CHECK (status IN ('active','succeeded','failed','interrupted',
                                                   'stale','cancelled')),
          trigger_kind           TEXT NOT NULL DEFAULT 'start'
                                 CHECK (trigger_kind IN ('start','resume','reclaim')),
          worker_id              TEXT NOT NULL DEFAULT '',
          lease_expires_at_ms    INTEGER,
          heartbeat_at_ms        INTEGER,
          started_at_ms          INTEGER NOT NULL,
          ended_at_ms            INTEGER,
          resume_from_checkpoint_id TEXT,
          resume_request_id      TEXT,
          error_code             TEXT NOT NULL DEFAULT '',
          error_summary          TEXT NOT NULL DEFAULT '',
          UNIQUE (run_id, attempt_no),
          FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_aa_active
          ON agent_attempts(run_id) WHERE status = 'active';
        CREATE INDEX IF NOT EXISTS idx_aa_run_status ON agent_attempts(run_id, status);
        CREATE INDEX IF NOT EXISTS idx_aa_lease ON agent_attempts(status, lease_expires_at_ms);

        CREATE TABLE IF NOT EXISTS agent_checkpoints (
          checkpoint_id          TEXT PRIMARY KEY,
          run_id                 TEXT NOT NULL,
          attempt_id             TEXT NOT NULL DEFAULT '',
          seq                    INTEGER NOT NULL,
          step_key               TEXT NOT NULL DEFAULT '',
          kind                   TEXT NOT NULL CHECK (kind IN ('step','effect','manual','dry_run')),
          status                 TEXT NOT NULL DEFAULT 'prepared'
                                 CHECK (status IN ('prepared','verified','invalid')),
          state_json             TEXT NOT NULL DEFAULT '{}',
          state_ref              TEXT NOT NULL DEFAULT '',
          state_digest           TEXT NOT NULL DEFAULT '',
          definition_digest      TEXT NOT NULL DEFAULT '',
          idempotency_key        TEXT NOT NULL DEFAULT '',
          created_at_ms          INTEGER NOT NULL,
          verified_at_ms         INTEGER,
          verified_by_uid        TEXT NOT NULL DEFAULT '',
          UNIQUE (run_id, seq),
          FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_acp_run_idem
          ON agent_checkpoints(run_id, idempotency_key) WHERE idempotency_key != '';
        CREATE INDEX IF NOT EXISTS idx_acp_run_status ON agent_checkpoints(run_id, status, seq);

        CREATE TABLE IF NOT EXISTS agent_effects (
          effect_id              TEXT PRIMARY KEY,
          run_id                 TEXT NOT NULL,
          checkpoint_id          TEXT,
          step_key               TEXT NOT NULL DEFAULT '',
          effect_key             TEXT NOT NULL,
          kind                   TEXT NOT NULL DEFAULT '',
          target_ref             TEXT NOT NULL DEFAULT '',
          status                 TEXT NOT NULL DEFAULT 'intent'
                                 CHECK (status IN ('intent','confirmed','not_applied','unknown')),
          idempotency_key        TEXT NOT NULL DEFAULT '',
          evidence_ref           TEXT NOT NULL DEFAULT '',
          reconciled_by_uid      TEXT NOT NULL DEFAULT '',
          reconciled_at_ms       INTEGER,
          created_at_ms          INTEGER NOT NULL,
          updated_at_ms          INTEGER NOT NULL,
          UNIQUE (run_id, effect_key),
          FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_aef_run_state ON agent_effects(run_id, status);

        CREATE TABLE IF NOT EXISTS agent_events (
          event_id               TEXT PRIMARY KEY,
          run_id                 TEXT NOT NULL,
          seq                    INTEGER NOT NULL,
          event_type             TEXT NOT NULL,
          actor_uid              TEXT NOT NULL DEFAULT '',
          payload_json           TEXT NOT NULL DEFAULT '{}',
          created_at_ms          INTEGER NOT NULL,
          UNIQUE (run_id, seq),
          FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_aev_run ON agent_events(run_id, seq);
        CREATE TRIGGER IF NOT EXISTS trg_agent_events_no_update
        BEFORE UPDATE ON agent_events
        BEGIN SELECT RAISE(ABORT, 'agent_events is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS trg_agent_events_no_delete
        BEFORE DELETE ON agent_events
        BEGIN SELECT RAISE(ABORT, 'agent_events is append-only'); END;

        -- ═════ 046_agent_wake_inbox.sql · 唤醒收件箱（父 run 接收子 run 终态 / waiting）═════
        -- 🔴 与 migrations/046_agent_wake_inbox.sql 逐列一致（改一处要改两处）。
        CREATE TABLE IF NOT EXISTS agent_wake_inbox (
          wake_id        TEXT PRIMARY KEY,
          run_id         TEXT NOT NULL,
          source_run_id  TEXT NOT NULL,
          event_id       TEXT NOT NULL,
          kind           TEXT NOT NULL,
          payload_json   TEXT NOT NULL DEFAULT '{}',
          created_at_ms  INTEGER NOT NULL,
          consumed_at_ms INTEGER,
          acked_at_ms    INTEGER,
          UNIQUE (run_id, source_run_id, event_id),
          FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_awi_run_created
          ON agent_wake_inbox(run_id, created_at_ms);
        CREATE INDEX IF NOT EXISTS idx_awi_run_acked
          ON agent_wake_inbox(run_id, acked_at_ms);
        CREATE INDEX IF NOT EXISTS idx_awi_source
          ON agent_wake_inbox(source_run_id);

        -- ═════ 047_agent_run_messages.sql · run 指令消息（checkpoint 边界投递 + worker ack）═════
        -- 🔴 与 migrations/047_agent_run_messages.sql 逐列一致（改一处要改两处）。
        CREATE TABLE IF NOT EXISTS agent_run_messages (
          message_id              TEXT PRIMARY KEY,
          run_id                  TEXT NOT NULL,
          sender_uid              TEXT NOT NULL DEFAULT '',
          kind                    TEXT NOT NULL DEFAULT 'instruction'
                                  CHECK (kind IN ('instruction', 'note')),
          body                    TEXT NOT NULL,
          status                  TEXT NOT NULL DEFAULT 'queued'
                                  CHECK (status IN ('queued', 'delivered', 'acked')),
          request_id              TEXT NOT NULL DEFAULT '',
          created_at_ms           INTEGER NOT NULL,
          delivered_at_ms         INTEGER,
          delivered_checkpoint_id TEXT,
          acked_at_ms             INTEGER,
          FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_arm_run_request
          ON agent_run_messages(run_id, request_id) WHERE request_id != '';
        CREATE INDEX IF NOT EXISTS idx_arm_run_status
          ON agent_run_messages(run_id, status, created_at_ms);

        CREATE TABLE IF NOT EXISTS delivery_manifests (
          delivery_id      TEXT PRIMARY KEY,
          source_kind      TEXT NOT NULL DEFAULT 'task_delivery'
                           CHECK (source_kind IN ('task_delivery','agent_run')),
          task_id          TEXT,
          run_id           TEXT NOT NULL DEFAULT '',
          claim_id         TEXT NOT NULL DEFAULT '',
          fence            INTEGER NOT NULL DEFAULT 0,
          artifacts_json   TEXT NOT NULL,
          env_json         TEXT NOT NULL DEFAULT '{}',
          commands_json    TEXT NOT NULL DEFAULT '[]',
          manifest_digest  TEXT NOT NULL,
          evidence_level   TEXT NOT NULL DEFAULT 'verified'
                           CHECK (evidence_level IN ('verified','declared')),
          submitted_by_uid TEXT NOT NULL,
          submitted_at_ms  INTEGER NOT NULL,
          state            TEXT NOT NULL DEFAULT 'submitted'
                           CHECK (state IN ('submitted','accepted','rejected','undecidable','superseded')),
          agent_run_id     TEXT,
          branch_id        TEXT,
          base_commit      TEXT NOT NULL DEFAULT '',
          snapshot_commit  TEXT NOT NULL DEFAULT '',
          head_commit      TEXT NOT NULL DEFAULT '',
          patch_digest     TEXT NOT NULL DEFAULT '',
          env_fingerprint_json TEXT NOT NULL DEFAULT '{}',
          context_delta_ref    TEXT NOT NULL DEFAULT '',
          manifest_json        TEXT NOT NULL DEFAULT '{}',
          FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE,
          FOREIGN KEY (agent_run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_digest
          ON delivery_manifests(task_id, manifest_digest) WHERE state NOT IN ('superseded');
        CREATE INDEX IF NOT EXISTS idx_dm_task ON delivery_manifests(task_id, submitted_at_ms);
        -- 🔴 只索引**泛化列**的两条（idx_dm_agent_run_digest / idx_dm_agent_run）
        -- 不在这里：旧库上这两张表还是老形态（没有 agent_run_id 列），CREATE INDEX
        -- 会 "no such column" 把 ensure_schema 整段打挂。它们由
        -- `_ensure_agent_branch_schema()` 在重建之后（或新形态确认后）补齐。

        CREATE TABLE IF NOT EXISTS acceptance_tasks (
          acceptance_id    TEXT PRIMARY KEY,
          delivery_id      TEXT NOT NULL,
          criteria_version TEXT NOT NULL,
          assignee_uid     TEXT NOT NULL DEFAULT '',
          assignee_kind    TEXT NOT NULL DEFAULT ''
                           CHECK (assignee_kind IN ('','human','agent')),
          assignee_ref     TEXT NOT NULL DEFAULT '',
          grant_json       TEXT NOT NULL DEFAULT '{}',
          state            TEXT NOT NULL DEFAULT 'open'
                           CHECK (state IN ('open','in_review','done','cancelled','superseded')),
          verdict          TEXT CHECK (verdict IN ('pass','reject','undecidable')),
          self_review      INTEGER NOT NULL DEFAULT 0,
          evidence_json    TEXT NOT NULL DEFAULT '{}',
          created_at_ms    INTEGER NOT NULL,
          decided_at_ms    INTEGER,
          FOREIGN KEY (delivery_id) REFERENCES delivery_manifests(delivery_id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_at_open
          ON acceptance_tasks(delivery_id) WHERE state IN ('open','in_review');
        CREATE INDEX IF NOT EXISTS idx_at_assignee ON acceptance_tasks(assignee_uid, state);
        -- idx_at_assignee_ref（assignee_kind）同理由 `_ensure_agent_branch_schema()` 补：
        -- 旧库这张表还没有 assignee_kind 列。

        -- 七、审计与幂等
        CREATE TABLE IF NOT EXISTS domain_events (
          id              INTEGER PRIMARY KEY AUTOINCREMENT,
          occurred_at_ms  INTEGER NOT NULL,
          actor_uid       TEXT NOT NULL DEFAULT '',
          actor_agent     TEXT NOT NULL DEFAULT '',
          on_behalf       TEXT NOT NULL DEFAULT '',
          action          TEXT NOT NULL,
          resource_type   TEXT NOT NULL,
          resource_id     TEXT NOT NULL,
          project_id      TEXT NOT NULL DEFAULT '',
          before_rev      INTEGER,
          after_rev       INTEGER,
          fence           INTEGER,
          request_id      TEXT NOT NULL DEFAULT '',
          idempotency_key TEXT NOT NULL DEFAULT '',
          payload_json    TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_de_resource ON domain_events(resource_type, resource_id, id);
        CREATE INDEX IF NOT EXISTS idx_de_project ON domain_events(project_id, id);

        CREATE TRIGGER IF NOT EXISTS trg_de_no_update
        BEFORE UPDATE ON domain_events
        BEGIN SELECT RAISE(ABORT, 'domain_events is append-only'); END;

        CREATE TRIGGER IF NOT EXISTS trg_de_no_delete
        BEFORE DELETE ON domain_events
        BEGIN SELECT RAISE(ABORT, 'domain_events is append-only'); END;

        CREATE TABLE IF NOT EXISTS idempotency_keys (
          key            TEXT NOT NULL,
          subject_uid    TEXT NOT NULL,
          method         TEXT NOT NULL,
          path           TEXT NOT NULL,
          body_hash      TEXT NOT NULL,
          status_code    INTEGER NOT NULL DEFAULT 0,
          response_json  TEXT NOT NULL DEFAULT '',
          created_at_ms  INTEGER NOT NULL,
          expires_at_ms  INTEGER NOT NULL,
          PRIMARY KEY (key, subject_uid)
        );
        CREATE INDEX IF NOT EXISTS idx_ik_expiry ON idempotency_keys(expires_at_ms);

        -- 验收结论不可覆盖：退回后再验是**新一行**，不是改旧行
        CREATE TRIGGER IF NOT EXISTS trg_verdict_immutable
        BEFORE UPDATE OF verdict ON acceptance_tasks
        WHEN OLD.verdict IS NOT NULL AND NEW.verdict IS NOT NULL AND NEW.verdict != OLD.verdict
        BEGIN SELECT RAISE(ABORT, 'verdict is immutable; create a new acceptance attempt'); END;

        -- 八、project_id 已是唯一真相：删除旧的投影同步触发器（存量库可能还有）
        DROP TRIGGER IF EXISTS trg_spb_after_insert;
        DROP TRIGGER IF EXISTS trg_spb_after_unbind;

        -- 九、分页索引
        CREATE INDEX IF NOT EXISTS idx_fs_project_page
          ON issues(project_id, updated_at, id);
        CREATE INDEX IF NOT EXISTS idx_ft_story_page
          ON flow_tasks(issue_id, sequence, id);

        -- 十、有交付记录的任务禁止物理删除（数据条件触发器，不依赖任何开关）
        CREATE TRIGGER IF NOT EXISTS trg_task_no_delete_with_delivery
        BEFORE DELETE ON flow_tasks
        WHEN EXISTS (
          SELECT 1 FROM delivery_manifests d
           WHERE d.task_id = OLD.id AND d.state != 'superseded'
        )
        BEGIN
          SELECT RAISE(ABORT, 'task_has_delivery: archive instead of delete');
        END;

        -- ═════ 024_release_gate.sql · 可选层（**空表 = 全关**）═════

        -- 一、开关：按项目生效，project_id = '' 表示全局
        CREATE TABLE IF NOT EXISTS gate_policy (
          project_id    TEXT PRIMARY KEY,
          enforce       INTEGER NOT NULL DEFAULT 0 CHECK (enforce IN (0,1)),
          updated_at_ms INTEGER NOT NULL,
          updated_by    TEXT NOT NULL
        );
        -- 刻意**不插入默认行**：空表 = 全关。

        -- 二、门禁凭证
        CREATE TABLE IF NOT EXISTS gate_tokens (
          token           TEXT PRIMARY KEY,
          issue_id        TEXT NOT NULL,
          action          TEXT NOT NULL CHECK (action IN ('complete','archive')),
          issued_by       TEXT NOT NULL,
          issued_at_ms    INTEGER NOT NULL,
          expires_at_ms   INTEGER NOT NULL,
          consumed_at_ms  INTEGER,
          override_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_gt_story ON gate_tokens(issue_id, action);
        CREATE INDEX IF NOT EXISTS idx_gt_open
          ON gate_tokens(issue_id, action, expires_at_ms)
          WHERE consumed_at_ms IS NULL;

        -- 三、触发器：只在对应项目启用时拦截
        CREATE TRIGGER IF NOT EXISTS trg_story_archive_gate
        BEFORE UPDATE OF status ON issues
        WHEN NEW.status = 'archived'
         AND COALESCE(OLD.status,'') != 'archived'
         AND EXISTS (
           SELECT 1 FROM gate_policy p
            WHERE p.enforce = 1 AND p.project_id IN (NEW.project_id, '')
         )
        BEGIN
          SELECT RAISE(ABORT, 'gate_blocked: archive requires gate_token')
          WHERE NOT EXISTS (
            SELECT 1 FROM gate_tokens
             WHERE issue_id = NEW.id
               AND action = 'archive'
               AND consumed_at_ms IS NULL
               AND expires_at_ms > CAST(strftime('%s','now') AS INTEGER) * 1000
          );
          UPDATE gate_tokens SET consumed_at_ms = CAST(strftime('%s','now') AS INTEGER) * 1000
           WHERE issue_id = NEW.id AND action = 'archive' AND consumed_at_ms IS NULL;
        END;

        CREATE TRIGGER IF NOT EXISTS trg_story_complete_gate
        BEFORE UPDATE OF status ON issues
        WHEN NEW.status = 'done'
         AND COALESCE(OLD.status,'') != 'done'
         AND EXISTS (
           SELECT 1 FROM gate_policy p
            WHERE p.enforce = 1 AND p.project_id IN (NEW.project_id, '')
         )
        BEGIN
          SELECT RAISE(ABORT, 'gate_blocked: complete requires gate_token')
          WHERE NOT EXISTS (
            SELECT 1 FROM gate_tokens
             WHERE issue_id = NEW.id
               AND action = 'complete'
               AND consumed_at_ms IS NULL
               AND expires_at_ms > CAST(strftime('%s','now') AS INTEGER) * 1000
          );
          UPDATE gate_tokens SET consumed_at_ms = CAST(strftime('%s','now') AS INTEGER) * 1000
           WHERE issue_id = NEW.id AND action = 'complete' AND consumed_at_ms IS NULL;
        END;

        -- ═════ 025_api_keys.sql · 对外 API 凭据（一机一把、只存哈希）═════

        CREATE TABLE IF NOT EXISTS agent_keys (
          key_hash      TEXT PRIMARY KEY,
          uid           TEXT NOT NULL,
          label         TEXT NOT NULL DEFAULT '',
          owner_uid     TEXT NOT NULL DEFAULT '',
          aud           TEXT NOT NULL,
          status        TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active','revoked')),
          authz_epoch   INTEGER NOT NULL DEFAULT 0,
          created_at_ms INTEGER NOT NULL,
          expires_at_ms INTEGER,
          revoked_at_ms INTEGER,
          -- 040：签发时读到的 agent_ownership.revision（运行时 gate 的判据，见
          -- docs/design/agent-ownership.md §三）。存量行 0 = 本列存在之前签发。
          -- 🔴 只能由 credentials.mint_key() 写；放在表尾与 ALTER 追加位置一致。
          authz_revision INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_agent_keys_uid ON agent_keys(uid, status);

        -- ═════ 026_soft_delete_and_override.sql · 软删与人类覆盖留痕 ═════

        CREATE INDEX IF NOT EXISTS idx_fs_alive_page
          ON issues(project_id, updated_at, id) WHERE deleted_at_ms IS NULL;
        CREATE INDEX IF NOT EXISTS idx_fs_deleted
          ON issues(deleted_at_ms) WHERE deleted_at_ms IS NOT NULL;
        -- ═════ 037/038 · 036 阶段 4 · 联调 Gate 结论（**只追加**）═════
        -- 依据：docs/design/lifecycle-and-execution-flow.md §3.5 / §八
        --       migrations/038_flow_gate_results.sql（可审阅契约，**改一处要改两处**）
        --
        -- 一行 = 一次判定（pass / rework）。历史不可覆盖：同一
        -- (binding_id, gate_key) 读**最新一行**为有效结论；库层两只触发器
        -- 拒 UPDATE / DELETE —— 应用层不假设触发器在，触发器也不假设应用层先查过。
        CREATE TABLE IF NOT EXISTS flow_gate_results (
          gate_result_id    TEXT PRIMARY KEY,
          issue_id          TEXT NOT NULL,
          binding_id        INTEGER NOT NULL,
          phase_id          TEXT NOT NULL DEFAULT '',
          gate_key          TEXT NOT NULL,
          gate_kind         TEXT NOT NULL DEFAULT 'integration_acceptance'
                            CHECK (gate_kind IN ('integration_acceptance','review')),
          decision          TEXT NOT NULL CHECK (decision IN ('pass','rework')),
          decided_by        TEXT NOT NULL DEFAULT '',
          reason            TEXT NOT NULL DEFAULT '',
          evidence_json     TEXT NOT NULL DEFAULT '{}',
          rework_targets_json TEXT NOT NULL DEFAULT '[]',
          created_at_ms     INTEGER NOT NULL,
          FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_fgr_lookup
          ON flow_gate_results(issue_id, binding_id, gate_key, created_at_ms);
        CREATE INDEX IF NOT EXISTS idx_fgr_binding
          ON flow_gate_results(binding_id, gate_key);
        CREATE TRIGGER IF NOT EXISTS trg_fgr_append_only_update
        BEFORE UPDATE ON flow_gate_results
        BEGIN
          SELECT RAISE(ABORT, 'flow_gate_results is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_fgr_append_only_delete
        BEFORE DELETE ON flow_gate_results
        BEGIN
          SELECT RAISE(ABORT, 'flow_gate_results is append-only');
        END;
        -- ═════ 054 · 0.4.0 · Issue 级 Review / QA 门禁结论（**只追加**）═════
        -- 依据：docs/design/work-item-status-and-roles.md §8.7
        --       migrations/054_issue_review_qa_gates.sql（可审阅契约，**改一处要改两处**）
        --
        -- 与 flow_gate_results 的分工：那张是 Flow 层（联调验收，按 binding_id +
        -- gate_key）；这张是**生命周期层**（Issue 级 review / qa），两者不合并。
        -- 一行 = 一次判定；结论绑定 snapshot_ref（交付轮次），快照前进即旧 pass
        -- 失效（不删行）。库层两只触发器拒 UPDATE / DELETE。
        CREATE TABLE IF NOT EXISTS issue_gate_results (
          gate_result_id    TEXT PRIMARY KEY,
          issue_id          TEXT NOT NULL,
          gate_key          TEXT NOT NULL CHECK (gate_key IN ('review','qa')),
          decision          TEXT NOT NULL CHECK (decision IN ('pass','rework','skipped')),
          decided_by        TEXT NOT NULL DEFAULT '',
          reason            TEXT NOT NULL DEFAULT '',
          evidence_json     TEXT NOT NULL DEFAULT '{}',
          snapshot_ref      TEXT NOT NULL DEFAULT '',
          created_at_ms     INTEGER NOT NULL,
          FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_igr_lookup
          ON issue_gate_results(issue_id, gate_key, created_at_ms);
        CREATE TRIGGER IF NOT EXISTS trg_igr_append_only_update
        BEFORE UPDATE ON issue_gate_results
        BEGIN
          SELECT RAISE(ABORT, 'issue_gate_results is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_igr_append_only_delete
        BEFORE DELETE ON issue_gate_results
        BEGIN
          SELECT RAISE(ABORT, 'issue_gate_results is append-only');
        END;
        -- ═════ 059 · 0.5.0 · 内核事件订阅定义（#317 4B）═════════════════
        -- 依据：docs/design/api-and-state-integrity.md §10.2
        --       migrations/059_event_subscriptions.sql（可审阅契约，**改一处要改两处**）
        --
        -- 只存策略：谁订阅 / 订阅什么 / 过滤 / mode / state / epoch。投递游标、
        -- 已发记录、通道目标都在 notify 桥（notify.db），内核一行都不存。
        CREATE TABLE IF NOT EXISTS event_subscriptions (
          id TEXT PRIMARY KEY,
          project_id TEXT NOT NULL,
          subscriber_uid TEXT NOT NULL,
          event_types TEXT NOT NULL,
          filters_json TEXT NOT NULL DEFAULT '{}',
          mode TEXT NOT NULL DEFAULT 'notify'
               CHECK (mode IN ('notify','wake')),
          state TEXT NOT NULL DEFAULT 'active'
               CHECK (state IN ('active','paused')),
          epoch INTEGER NOT NULL DEFAULT 1,
          created_by TEXT NOT NULL,
          created_at_ms INTEGER NOT NULL,
          updated_at_ms INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_event_sub_project
          ON event_subscriptions(project_id, state, mode);
        CREATE INDEX IF NOT EXISTS idx_event_sub_subscriber
          ON event_subscriptions(project_id, subscriber_uid);
        -- ═════ 062 · 0.6.0 / #407 M1a · 全局状态 / 角色 / 迁移策略数据模型 ═════
        -- 依据：0.6.0 设计《可编辑的状态、角色与迁移策略》(issue #407)
        --       migrations/062_workflow_foundation.sql（可审阅契约，**改一处要改两处**）
        --
        -- 只建表 + 索引：seed 与存量回填在 ``_ensure_workflow_foundation()``（schema_flags
        -- 一次性标记，避免只读路径每次抢写锁）。枚举无 CHECK（写侧校验、读侧 fail closed）。
        CREATE TABLE IF NOT EXISTS workflow_statuses (
          key            TEXT PRIMARY KEY,
          label          TEXT NOT NULL DEFAULT '',
          category       TEXT NOT NULL DEFAULT 'todo',
          semantic       TEXT NOT NULL DEFAULT '',
          builtin        INTEGER NOT NULL DEFAULT 0,
          deleted_at_ms  INTEGER,
          revision       INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS workflow_roles (
          key                TEXT PRIMARY KEY,
          label              TEXT NOT NULL DEFAULT '',
          builtin            INTEGER NOT NULL DEFAULT 0,
          business_line_key  TEXT NOT NULL DEFAULT '',
          deleted_at_ms      INTEGER,
          revision           INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS workflow_role_presets (
          business_line_key  TEXT NOT NULL DEFAULT '',
          role_key           TEXT NOT NULL,
          assignee_uid       TEXT NOT NULL DEFAULT '',
          assigned_by        TEXT NOT NULL DEFAULT '',
          assigned_at_ms     INTEGER NOT NULL DEFAULT 0,
          revision           INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY (business_line_key, role_key),
          FOREIGN KEY (role_key) REFERENCES workflow_roles(key) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS workflow_policies (
          policy_key      TEXT PRIMARY KEY,
          name            TEXT NOT NULL DEFAULT '',
          initial_status  TEXT NOT NULL DEFAULT 'open',
          builtin         INTEGER NOT NULL DEFAULT 0,
          revision        INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS workflow_transitions (
          policy_key           TEXT NOT NULL,
          transition_key       TEXT NOT NULL,
          from_status          TEXT NOT NULL,
          to_status            TEXT NOT NULL,
          effect               TEXT NOT NULL DEFAULT 'normal',
          allow_any_developer  INTEGER NOT NULL DEFAULT 0,
          require_reason       INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (policy_key, transition_key),
          FOREIGN KEY (policy_key) REFERENCES workflow_policies(policy_key) ON DELETE CASCADE,
          FOREIGN KEY (from_status) REFERENCES workflow_statuses(key),
          FOREIGN KEY (to_status) REFERENCES workflow_statuses(key)
        );
        CREATE TABLE IF NOT EXISTS workflow_transition_roles (
          policy_key      TEXT NOT NULL,
          transition_key  TEXT NOT NULL,
          role_key        TEXT NOT NULL,
          PRIMARY KEY (policy_key, transition_key, role_key),
          FOREIGN KEY (policy_key, transition_key)
            REFERENCES workflow_transitions(policy_key, transition_key) ON DELETE CASCADE,
          FOREIGN KEY (role_key) REFERENCES workflow_roles(key)
        );
        CREATE TABLE IF NOT EXISTS project_workflow_bindings (
          project_id         TEXT NOT NULL,
          issue_type         TEXT NOT NULL DEFAULT '*',
          business_line_key  TEXT NOT NULL DEFAULT '*',
          policy_key         TEXT NOT NULL,
          bound_by           TEXT NOT NULL DEFAULT '',
          bound_at_ms        INTEGER NOT NULL DEFAULT 0,
          revision           INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY (project_id, issue_type, business_line_key),
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
          FOREIGN KEY (policy_key) REFERENCES workflow_policies(policy_key)
        );
        CREATE TABLE IF NOT EXISTS issue_roles (
          issue_id        TEXT NOT NULL,
          role_key        TEXT NOT NULL,
          assignee_uid    TEXT NOT NULL DEFAULT '',
          source          TEXT NOT NULL DEFAULT 'explicit',
          assigned_by     TEXT NOT NULL DEFAULT '',
          assigned_at_ms  INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (issue_id, role_key),
          FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE,
          FOREIGN KEY (role_key) REFERENCES workflow_roles(key)
        );
        CREATE INDEX IF NOT EXISTS idx_wf_trans_from
          ON workflow_transitions(policy_key, from_status);
        CREATE INDEX IF NOT EXISTS idx_issue_roles_role
          ON issue_roles(role_key);
        CREATE INDEX IF NOT EXISTS idx_pwb_policy
          ON project_workflow_bindings(policy_key);
        -- 066 · 0.6.0 / #419 · 项目 × 全局自定义角色启用选择（与迁移 066 逐字同构）
        CREATE TABLE IF NOT EXISTS project_role_selections (
          project_id      TEXT PRIMARY KEY,
          selection_mode  TEXT NOT NULL DEFAULT 'all' CHECK (selection_mode IN ('all', 'selected')),
          updated_by      TEXT NOT NULL DEFAULT '',
          updated_at_ms   INTEGER NOT NULL DEFAULT 0,
          revision        INTEGER NOT NULL DEFAULT 1,
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS project_role_selection_items (
          project_id      TEXT NOT NULL,
          role_key        TEXT NOT NULL,
          selected_by     TEXT NOT NULL DEFAULT '',
          selected_at_ms  INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (project_id, role_key),
          FOREIGN KEY (project_id) REFERENCES project_role_selections(project_id) ON DELETE CASCADE,
          FOREIGN KEY (role_key) REFERENCES workflow_roles(key) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_prsi_role
          ON project_role_selection_items(role_key);
        -- 067 · 0.7.0 / #432 M0 · 事件自动化基础层（与迁移 067 逐字同构）
        CREATE TABLE IF NOT EXISTS automation_rules (
          id                    TEXT PRIMARY KEY,
          project_id            TEXT NOT NULL,
          name                  TEXT NOT NULL DEFAULT '',
          description           TEXT NOT NULL DEFAULT '',
          enabled               INTEGER NOT NULL DEFAULT 1,
          rule_revision         INTEGER NOT NULL DEFAULT 1,
          trigger_json          TEXT NOT NULL DEFAULT '{}',
          condition_json        TEXT NOT NULL DEFAULT '{}',
          actions_json          TEXT NOT NULL DEFAULT '[]',
          start_after_event_id  INTEGER NOT NULL DEFAULT 0,
          disabled_reason       TEXT NOT NULL DEFAULT '',
          consecutive_failures  INTEGER NOT NULL DEFAULT 0,
          created_by            TEXT NOT NULL DEFAULT '',
          created_at_ms         INTEGER NOT NULL DEFAULT 0,
          updated_by            TEXT NOT NULL DEFAULT '',
          updated_at_ms         INTEGER NOT NULL DEFAULT 0,
          deleted_at_ms         INTEGER,
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_automation_rules_project
          ON automation_rules(project_id, created_at_ms, id);
        CREATE TABLE IF NOT EXISTS automation_runs (
          id                 TEXT PRIMARY KEY,
          project_id         TEXT NOT NULL DEFAULT '',
          rule_id            TEXT NOT NULL,
          rule_revision      INTEGER NOT NULL DEFAULT 0,
          rule_name          TEXT NOT NULL DEFAULT '',
          event_id           INTEGER NOT NULL,
          event_action       TEXT NOT NULL DEFAULT '',
          trigger_actor_uid  TEXT NOT NULL DEFAULT '',
          resource_type      TEXT NOT NULL DEFAULT '',
          resource_id        TEXT NOT NULL DEFAULT '',
          issue_id           TEXT NOT NULL DEFAULT '',
          status             TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')),
          actions_json       TEXT NOT NULL DEFAULT '[]',
          error_code         TEXT NOT NULL DEFAULT '',
          error_message      TEXT NOT NULL DEFAULT '',
          started_at_ms      INTEGER NOT NULL DEFAULT 0,
          finished_at_ms     INTEGER NOT NULL DEFAULT 0,
          duration_ms        INTEGER NOT NULL DEFAULT 0,
          UNIQUE (rule_id, event_id)
        );
        CREATE INDEX IF NOT EXISTS idx_automation_runs_project
          ON automation_runs(project_id, event_id);
        CREATE TABLE IF NOT EXISTS automation_runner_state (
          runner_name      TEXT PRIMARY KEY,
          last_event_id    INTEGER NOT NULL DEFAULT 0,
          last_tick_at_ms  INTEGER NOT NULL DEFAULT 0,
          last_error       TEXT NOT NULL DEFAULT '',
          updated_at_ms    INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS automation_runner_lease (
          lease_name     TEXT PRIMARY KEY,
          owner          TEXT NOT NULL DEFAULT '',
          expires_at_ms  INTEGER NOT NULL DEFAULT 0,
          acquired_at_ms INTEGER NOT NULL DEFAULT 0,
          renewed_at_ms  INTEGER NOT NULL DEFAULT 0
        );
        -- 068 · 0.7.1 / #260 M1 · 自定义字段 v3：全局定义 + 项目选择 + 值 + 事件（与迁移 068 逐字同构）
        -- ── 全局定义层 · field_defs（一份词表；没有 project_id）───────────────
        CREATE TABLE IF NOT EXISTS field_defs (
          field_id            TEXT PRIMARY KEY,
          key                 TEXT NOT NULL,
          label               TEXT NOT NULL CHECK (trim(label) <> ''),
          description         TEXT NOT NULL DEFAULT '',
          value_type          TEXT NOT NULL CHECK (value_type IN ('string','text','integer','number','bool','date','datetime','enum','multi_enum','user','url')),
          applies_to          TEXT NOT NULL DEFAULT 'issue' CHECK (applies_to IN ('issue','task','both','identity')),
          required_at         TEXT NOT NULL DEFAULT 'none' CHECK (required_at IN ('none','create','start','resolve','confirm')),
          default_json        TEXT NOT NULL DEFAULT '',
          validation_json     TEXT NOT NULL DEFAULT '{}',
          enum_json           TEXT NOT NULL DEFAULT '[]',
          visibility          TEXT NOT NULL DEFAULT 'project' CHECK (visibility IN ('project','managers','public')),
          editable_roles_json TEXT NOT NULL DEFAULT '["owner","maintainer","developer"]',
          archived_at_ms      INTEGER,
          created_by          TEXT NOT NULL DEFAULT '',
          created_at_ms       INTEGER NOT NULL DEFAULT 0,
          updated_by          TEXT NOT NULL DEFAULT '',
          updated_at_ms       INTEGER NOT NULL DEFAULT 0,
          revision            INTEGER NOT NULL DEFAULT 1
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_field_defs_key_active
          ON field_defs(key) WHERE archived_at_ms IS NULL;
        -- 活跃字段 label 全局唯一（大小写 / 首尾空白变体视为同一个 label；归档后同名可重建）
        CREATE UNIQUE INDEX IF NOT EXISTS idx_field_defs_label_active
          ON field_defs(lower(trim(label))) WHERE archived_at_ms IS NULL;

        -- ── 值层 · field_values（类型化索引 + source）─────────────────────────
        CREATE TABLE IF NOT EXISTS field_values (
          field_id      TEXT NOT NULL,
          entity_type   TEXT NOT NULL CHECK (entity_type IN ('issue','task','identity')),
          entity_id     TEXT NOT NULL,
          value_json    TEXT NOT NULL,
          value_num     NUMERIC,
          value_text    TEXT,
          source        TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','automation','api','idp-sync')),
          revision      INTEGER NOT NULL DEFAULT 1,
          updated_by    TEXT NOT NULL DEFAULT '',
          updated_at_ms INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (field_id, entity_type, entity_id),
          FOREIGN KEY (field_id) REFERENCES field_defs(field_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_field_values_num
          ON field_values(field_id, value_num);
        CREATE INDEX IF NOT EXISTS idx_field_values_text
          ON field_values(field_id, value_text);
        CREATE INDEX IF NOT EXISTS idx_field_values_entity
          ON field_values(entity_type, entity_id);

        -- ── 事件层 · field_events（append-only）───────────────────────────────
        CREATE TABLE IF NOT EXISTS field_events (
          event_id       INTEGER PRIMARY KEY AUTOINCREMENT,
          field_id       TEXT NOT NULL,
          entity_type    TEXT NOT NULL CHECK (entity_type IN ('issue','task','identity','field')),
          entity_id      TEXT NOT NULL,
          action         TEXT NOT NULL CHECK (action IN ('def_create','def_update','def_archive','set','clear')),
          old_value_json TEXT NOT NULL DEFAULT '',
          new_value_json TEXT NOT NULL DEFAULT '',
          source         TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','automation','api','idp-sync')),
          actor_uid      TEXT NOT NULL DEFAULT '',
          actor_kind     TEXT NOT NULL DEFAULT '',
          request_id     TEXT NOT NULL DEFAULT '',
          created_at_ms  INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_field_events_entity
          ON field_events(entity_type, entity_id, created_at_ms);
        CREATE INDEX IF NOT EXISTS idx_field_events_field
          ON field_events(field_id, created_at_ms);
        CREATE TRIGGER IF NOT EXISTS trg_field_events_append_only_update
          BEFORE UPDATE ON field_events
        BEGIN
          SELECT RAISE(ABORT, 'field_events is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_field_events_append_only_delete
          BEFORE DELETE ON field_events
        BEGIN
          SELECT RAISE(ABORT, 'field_events is append-only');
        END;

        -- ── 项目选择层 · 头行（一项目一行；默认 selected 空 = opt-in）──────────
        CREATE TABLE IF NOT EXISTS project_field_selections (
          project_id      TEXT PRIMARY KEY,
          selection_mode  TEXT NOT NULL DEFAULT 'selected' CHECK (selection_mode IN ('all','selected')),
          updated_by      TEXT NOT NULL DEFAULT '',
          updated_at_ms   INTEGER NOT NULL DEFAULT 0,
          revision        INTEGER NOT NULL DEFAULT 1,
          FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );

        -- ── 项目选择层 · 明细（(project_id, field_id) 主键）───────────────────
        CREATE TABLE IF NOT EXISTS project_field_selection_items (
          project_id     TEXT NOT NULL,
          field_id       TEXT NOT NULL,
          selected_by    TEXT NOT NULL DEFAULT '',
          selected_at_ms INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (project_id, field_id),
          FOREIGN KEY (project_id) REFERENCES project_field_selections(project_id) ON DELETE CASCADE,
          FOREIGN KEY (field_id) REFERENCES field_defs(field_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_pfsi_field
          ON project_field_selection_items(field_id);
        """
    )
    # jscpd:ignore-end

    # 第二轮补列：上面的 executescript 会首次创建一部分表（``issue_gate_results`` 等）——
    # 第一轮循环跑在这些表存在之前会被 ``if columns`` 闸门跳过（074 起新增的
    # ``issue_gate_results`` 三列就靠这一轮补上）。只补仍缺的列，幂等。
    for table, column, ddl in _RUNTIME_COLUMN_DDL:
        columns = _table_columns(conn, table)
        if columns and column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            added.add(f"{table}.{column}")

    # 036 阶段 4：Task 四态的一次性数据回填（``done`` → ``legacy_done``、
    # ``open+assignee`` → ``assigned``）。由 schema_flags 保证只跑一次 ——
    # ensure_schema 会被每次读调用，无条件 UPDATE 等于让只读路径每次抢写锁。
    _migrate_task_four_state(conn)

    # 投影列**只在刚补上**时回填（同 _ensure_story_creator_column 的理由：
    # ensure_schema 被每次读调用，无条件 UPDATE 等于让只读路径每次抢写锁）。
    # 023 的触发器只保证**此后**的绑定同步 project_id；存量绑定行的投影得补一次，
    # 否则 api 的 stories 列表读出来是空串 —— 真相（绑定表）明明在。
    # ⚠️ 旧绑定表已退役：表不存在（新库 / 已 DROP 的库）时安全跳过，不报 no such table。
    if "issues.project_id" in added and _table_columns(conn, "legacy_story_project_bindings"):
        conn.execute(
            "UPDATE issues SET project_id = COALESCE(("
            "  SELECT b.project_id FROM legacy_story_project_bindings b"
            "   WHERE b.issue_id = issues.id AND b.unbound_at IS NULL"
            "   ORDER BY b.id DESC LIMIT 1), '')"
            " WHERE project_id = ''"
        )


def _ensure_story_trigger_columns(conn: sqlite3.Connection) -> None:
    """幂等迁移：为旧 issues 表补统一触发源 / flow 绑定列。

    与 _ensure_story_content_column 同模式：新库由 CREATE TABLE 直接带列，
    旧库 PRAGMA table_info 检测后 ALTER TABLE ADD COLUMN 补齐（不重复、不报错）。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(issues)")}
    for name, ddl in (
        ("source_type", "TEXT NOT NULL DEFAULT ''"),
        ("source_ref", "TEXT NOT NULL DEFAULT ''"),
        ("reply_channel", "TEXT NOT NULL DEFAULT 'none'"),
        ("flow", "TEXT NOT NULL DEFAULT ''"),
        ("flow_status", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE issues ADD COLUMN {name} {ddl}")


def _ensure_story_archived_at_column(conn: sqlite3.Connection) -> None:
    """幂等迁移：为旧 issues 表补 archived_at 列（Story 生命周期 · archived 状态）。

    与 _ensure_story_content_column 同模式：新库由 CREATE TABLE 直接带列，
    旧库 PRAGMA table_info 检测后 ALTER TABLE ADD COLUMN 补齐。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(issues)")}
    if "archived_at" not in cols:
        conn.execute("ALTER TABLE issues ADD COLUMN archived_at TEXT")


def _ensure_story_creator_column(conn: sqlite3.Connection) -> None:
    """幂等迁移：为旧 issues 表补 created_by_incarnation 列（创建归属）。

    与 :func:`_ensure_story_archived_at_column` 同模式：新库由 ``CREATE TABLE``
    直接带列；旧库 ``PRAGMA table_info`` 检测后 ``ALTER TABLE ADD COLUMN`` 补齐
    （可重复执行 —— 补过即返回，不报错、不重复迁移）。

    ⚠️ 补列时**机械回填历史行**（只在「刚补上」那一次做 —— 同
    :func:`_ensure_avatar_state_column` 的理由：``ensure_schema`` 会被**每次读**
    调用，无条件 UPDATE 等于让只读路径每次都抢写锁）。

    为什么必须回填：既有行**已经有** ``source_type``，能确定归属的不回填的话，
    「人类创建 → 不自动归档」（D4）会把历史人类 Story 当成「未登记」误伤。

      - ``source_type='human'`` → ``human``
      - ``source_type='cron'``  → ``timer``
      - 其余（``agent-tool`` / ``flute-request``）→ 留空 = **未登记**
        （那时还没有具现编号可言 —— **不猜**，由归档规则走保守分支）
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(issues)")}
    if "created_by_incarnation" in cols:
        return
    conn.execute(
        "ALTER TABLE issues ADD COLUMN created_by_incarnation "
        "TEXT NOT NULL DEFAULT ''"
    )
    # 字面量与 flow.trigger 的 SOURCE_HUMAN / SOURCE_CRON 同值（db 是下层，
    # 不能反向 import trigger —— 那里写着同样的两个字面量）。
    conn.execute(
        "UPDATE issues SET created_by_incarnation = ? "
        "WHERE source_type = 'human' AND created_by_incarnation = ''",
        (CREATOR_HUMAN,),
    )
    conn.execute(
        "UPDATE issues SET created_by_incarnation = ? "
        "WHERE source_type = 'cron' AND created_by_incarnation = ''",
        (CREATOR_TIMER,),
    )


def _ensure_story_owner_column(conn: sqlite3.Connection) -> None:
    """幂等迁移：为旧 issues 表补 ``owner`` 列（Story 所有者 · P0 · L2.5）。

    与 :func:`_ensure_story_creator_column` 同模式：新库由 ``CREATE TABLE`` 直接
    带列；旧库 ``PRAGMA table_info`` 检测后 ``ALTER TABLE ADD COLUMN`` 补齐
    （可重复执行 —— 补过即返回）。

    ⚠️ 补列时**机械回填**（只在「刚补上」那一次做 —— 同
    :func:`_ensure_avatar_state_column` 的理由：``ensure_schema`` 会被**每次读**
    调用，无条件 UPDATE 等于让只读路径每次抢写锁）。

    回填规则（**机械可判，不猜**）：

      - ``created_by_incarnation`` 是具现形态（``<agent>#<N>``）⇒ 所有者 = **本体**
        ``<agent>``（分身不得担任所有者 ⇒ 只取号数之前的那一段，这是**机械**截取，
        不是语义判断）
      - ``human`` / ``timer`` / 空 ⇒ 留空 = **未登记** —— 这两类创建者的**本体**
        已经无从考证（历史行里没人记过是哪个网关进程建的）⇒ **不猜**。
        读方对空串走保守分支（本体放行 / 分身一律拒），见 ``flow/issue_owner.py``。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(issues)")}
    if not cols or "owner" in cols:
        return
    conn.execute(
        "ALTER TABLE issues ADD COLUMN owner TEXT NOT NULL DEFAULT ''"
    )
    rows = conn.execute(
        "SELECT id, created_by_incarnation FROM issues "
        "WHERE created_by_incarnation LIKE '%#%' AND owner = ''"
    ).fetchall()
    for row in rows:
        host = (row["created_by_incarnation"] or "").split("#", 1)[0].strip()
        if host:
            conn.execute(
                "UPDATE issues SET owner = ? WHERE id = ?", (host, row["id"])
            )


def _ensure_story_content_column(conn: sqlite3.Connection) -> None:
    """幂等迁移：为已存在的旧 issues 表补 content 列（Title/Content 分离）。

    新库由 CREATE TABLE 直接带 content 列；旧库（2026-08 之前创建）无该列，
    此处用 PRAGMA table_info 检测后 ALTER TABLE ADD COLUMN 补齐。
    参考 MigrationRunner 的幂等设计（不重复执行、不报错）。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(issues)")}
    if "content" not in cols:
        conn.execute(
            "ALTER TABLE issues ADD COLUMN content TEXT NOT NULL DEFAULT ''"
        )


# ── Story CRUD ──

def _is_word_char(ch: str) -> bool:
    """ASCII 词字符（字母/数字/``-``/``_``）—— 用于词边界截断（R6）。

    CJK 每字独立成词（``"需".isalnum()`` 为真但非 ASCII）⇒ 不算「词内」，
    所以中文标题仍按 ``max_len`` 字数截断，与旧行为一致。
    """
    return ch.isascii() and (ch.isalnum() or ch in "-_")


# 回退到词首的距离上限：更长的「词」视为 URL / hash / 长无空格串，
# 不为它把标题砍掉一半（词边界修正的作用域是**正常单词**）。
_WORD_TAIL_MAX_LOOKBACK = 20


def truncate_title(text: str, max_len: int = 50) -> tuple[str, bool]:
    """截断文本为摘要标题（Title/Content 分离：title = 一句话摘要 ≤50 字）。

    **词边界**（R6）：截断点落在 ASCII 词内部时回退到该词词首 ——
    避免 ``…1. flow\\n2. fl`` 这种半截单词（中英混排：中文按字、英文按词）。
    回退距离上限 :data:`_WORD_TAIL_MAX_LOOKBACK`：更长的「词」不是词
    （URL / hash / 长无空格串）⇒ 保留硬截断，别为它丢掉半个标题
    （否则「这是中文 + 40 个 x + WordBoundary…」会缩成 4 个字，
    「保持 max_len=50 语义」就没了）。

    Returns:
        (截断后文本, 是否发生截断)
    """
    text = text.strip()
    if not text:
        return "未命名需求", False
    if len(text) <= max_len:
        return text, False
    cut = text[:max_len]
    if _is_word_char(text[max_len - 1]) and _is_word_char(text[max_len]):
        # 截断点两侧都是词字符 ⇒ 切在词中间 → 回退到词首
        i = max_len
        while i > 0 and _is_word_char(cut[i - 1]):
            i -= 1
        if i > 0 and (max_len - i) <= _WORD_TAIL_MAX_LOOKBACK:
            cut = cut[:i]
        # i == 0（整段就是一个词）或回退过远 ⇒ 保留原截断（硬切）
    cut = cut.rstrip()
    return (cut or text[:max_len]), True


def create_issue(
    title: str,
    content: str = "",
    assignee: str = "",
    user_id: str = "",
    source_type: str = "",
    source_ref: str = "",
    reply_channel: str = "none",
    flow: str = "",
    flow_status: str = "",
    created_by_incarnation: str = "",
    owner: str = "",
    type: str = "story",
    operating_mode: str = "",
    lifecycle_version_id: str = "",
    business_line_key: str = "",
    business_line_digest: str = "",
) -> Issue:
    """创建 Story：title（摘要）与 content（完整需求）分开落库。

    统一触发源字段（source_type / source_ref / reply_channel）、flow 绑定字段
    与**创建归属**（created_by_incarnation）由 ``trigger_issue`` 机械写入；
    本函数仍是**底层落库原语**（不判断幂等、不做候选匹配、不解析归属），
    既有调用点保持兼容（新参数有默认值 = 未登记）。

    ``created_by_incarnation`` 取值见模块头「创建归属」一节
    （``human`` / ``timer`` / ``<agent>#<N>`` / 空 = 未登记）。本函数**只落库、
    不解析**归属 —— 机械解析在唯一入口 :func:`trigger.trigger_issue`
    （:func:`normalize_creator` 也在那里）。

    ``owner`` = **Story 所有者**（P0 · L2.5）：**永远是本体 agent id**（无号）。
    本函数同样**只落库、不归一化** —— 归一化与「分身不得担任所有者」的判定在
    ``flow/issue_owner.py``（``normalize_owner`` / ``claim_owner``），
    因为那两件事要读**运行身份**，不是本层能知道的。

    ``operating_mode`` = 创建时**项目**的运行模式，只用来解析一次完成策略快照
    （``flow/lifecycle_policy.resolve_completion_policy``）：``team`` ⇒
    ``independent``，其余（含空串 = 还没绑定项目 / 调用方不知道）⇒
    ``human_confirm``。写进 ``completion_policy`` 之后**不再重算** —— 项目模式
    后续怎么改都不动这一行（设计 §3.0 / §8.1）。
    ``lifecycle_version_id`` 同样是创建时快照：``lifecycle_versions`` 表族尚未落地，
    调用方传什么落什么，空串 = 未版本化，读面如实返回。

    ``business_line_key`` / ``business_line_digest``（0.4.0 · 056）= Issue 的业务线分类与
    绑定时刻的定义摘要快照。与 ``operating_mode`` 同一条纪律：**本函数只落库、不解析** ——
    key 是否有效、摘要怎么算都在上层（``flow/commands.py`` 校验并算好传入）；空串 = 未分类。
    """
    import uuid
    story_id = f"story-{uuid.uuid4().hex[:8]}"
    created_by = (created_by_incarnation or "").strip()
    owner_clean = (owner or "").strip()
    policy = lifecycle_policy.resolve_completion_policy(operating_mode)
    conn = _connect()
    conn.execute(
        "INSERT INTO issues "
        "(id, title, content, assignee, user_id, source_type, source_ref,"
        " created_by_incarnation, owner, reply_channel, flow, flow_status, type,"
        " lifecycle_version_id, completion_policy,"
        " business_line_key, business_line_digest) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            story_id, title, content, assignee, user_id,
            source_type, source_ref, created_by, owner_clean,
            reply_channel or "none", flow, flow_status,
            (type or "story").strip() or "story",
            str(lifecycle_version_id or "").strip(), policy,
            str(business_line_key or "").strip(),
            str(business_line_digest or "").strip(),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM issues WHERE id = ?", (story_id,)).fetchone()
    conn.close()
    return _row_to_issue(row)


def set_story_owner(story_id: str, owner: str) -> bool:
    """写入 Story 所有者（**单值覆盖** ⇒ 同一时刻有且仅有一个）· Set the owner.

    🔴 覆盖语义是「转让」的落点：A → B 之后 A 不再是所有者（不是并存两个）。
    调用方必须先过 ``flow/story_owner`` 的判定（谁能转、由什么触发）；
    本函数只负责**唯一性**那一半（单列单值）。

    Returns:
        True = 有行被更新；False = Story 不存在（**不静默造行**）。
    """
    conn = _connect()
    cur = conn.execute(
        "UPDATE issues SET owner = ?, "
        "updated_at = datetime('now', 'localtime') WHERE id = ?",
        ((owner or "").strip(), story_id),
    )
    changed = cur.rowcount > 0
    if changed:
        # 0.6.0 · #407 M1b：``issue_owner`` 角色双写（转让 = 单值覆盖）
        from . import _sqlite_guard as _guard
        from . import status_policy as _status_policy

        _status_policy.set_role(
            conn,
            str(story_id),
            _status_policy.ROLE_ISSUE_OWNER,
            str(owner or "").strip(),
            source="explicit",
            assigned_by=str(owner or "").strip(),
            assigned_at_ms=_guard.now_ms(),
        )
    conn.commit()
    conn.close()
    return changed


def set_story_flow(story_id: str, flow: str, flow_status: str = "bound") -> None:
    """写入 Story 的 flow 绑定（**创建后仍可写** —— 两阶段绑定的阶段 2）。"""
    conn = _connect()
    conn.execute(
        "UPDATE issues SET flow = ?, flow_status = ?, "
        "updated_at = datetime('now', 'localtime') WHERE id = ?",
        (flow, flow_status, story_id),
    )
    conn.commit()
    conn.close()


def set_issue_business_line(
    story_id: str,
    business_line_key: str,
    business_line_digest: str = "",
) -> bool:
    """写入 Issue 的业务线分类（**单值覆盖**）+ 绑定时刻的定义摘要 · Set the business line key.

    🔴 单值语义（0.4.0 · 卡片口径）：同一时刻至多一条（不是关联表）。覆盖是「换分类」的
    落点 —— 写 B 之后 A 不再是它的分类；``business_line_key=""`` = 清回未分类。

    🔴 **不改** ``updated_at`` / ``revision`` / 事件：这是**来源留痕**（消息命中自动归类，
    或命令层的显式写），不是「编辑正文」那个动作 —— 跟着涨版本会让并发编辑（If-Match）
    无端 409，也会让列表 keyset 排序无端漂移（列表按 ``updated_at`` 翻页）。
    需要事件留痕的入口（``PATCH /v1/issues/{id}``）自己在命令层写。

    调用方负责校验 key 合法、算好摘要（本函数只落库，与 :func:`create_issue` 同一分层）。
    幂等：同值不写库（仍返回 ``False`` = 没有行被改）。

    Returns:
        True = 该行**确实被改**（key 或摘要变了）；False = 同值 / 行不存在（**不静默造行**）。
    """
    key = str(business_line_key or "").strip()
    digest = str(business_line_digest or "").strip()
    conn = _connect()
    cur = conn.execute(
        "UPDATE issues SET business_line_key = ?, business_line_digest = ? "
        "WHERE id = ? AND (business_line_key IS NOT ? OR business_line_digest IS NOT ?)",
        (key, digest, story_id, key, digest),
    )
    changed = cur.rowcount > 0
    conn.commit()
    conn.close()
    return changed


#: 绑定行的输出外形（输出键, 列名）—— 读侧**一处**定义，写侧与读侧不各写一份。
#: ``story_id`` 是历史沿用名（列名早就是 ``issue_id``），``issue_id`` 是新读面用名 ——
#: 两个键同值，旧调用按 ``story_id`` 读、新调用按 ``issue_id`` 读，不必记历史。
_FLOW_BINDING_FIELDS: tuple[tuple[str, str], ...] = (
    ("binding_id", "id"),
    ("story_id", "issue_id"),
    ("issue_id", "issue_id"),
    ("flow", "flow"),
    ("bound_by", "bound_by"),
    ("reason", "reason"),
    ("source", "source"),
    ("flow_version", "flow_version"),
    ("flow_digest", "flow_digest"),
    ("flow_gates_json", "flow_gates_json"),
    ("binding_role", "binding_role"),
    ("scope_kind", "scope_kind"),
    ("scope_id", "scope_id"),
    ("state", "state"),
    ("origin", "origin"),
    ("created_at", "created_at"),
    ("superseded_at_ms", "superseded_at_ms"),
)


def _flow_binding_select(columns: set[str]) -> str:
    """按**库里实际有的列**拼 SELECT（036 之前的库没有新列 ⇒ 如实给空值，不报错）。

    读侧纪律与 031 的快照读法一致：缺列就给空串 / NULL，**不现算、不猜**语义。
    """
    parts: list[str] = []
    for out, col in _FLOW_BINDING_FIELDS:
        if col in columns:
            parts.append(f"{col} AS {out}")
        elif out == "superseded_at_ms" or out == "binding_id":
            parts.append(f"NULL AS {out}")
        else:
            parts.append(f"'' AS {out}")
    return ", ".join(parts)


def record_flow_binding(
    story_id: str,
    flow: str,
    *,
    bound_by: str = "",
    reason: str = "",
    source: str = "",
    flow_version: str | None = None,
    flow_digest: str | None = None,
    flow_gates_json: str | None = None,
    binding_role: str | None = None,
    scope_kind: str | None = None,
    scope_id: str | None = None,
    state: str = FLOW_BINDING_ACTIVE,
    origin: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """记录一次 flow 绑定历史（谁绑的 / 何时 / 为什么 · 主次 · 作用域 · 状态）。

    ``flow_version`` / ``flow_digest`` = **绑定时刻的模板快照**（迁移 031）：

    - 默认（``None``）在**写入这一刻**从模板文件现算：version = 模板声明的版本，
      digest = 模板文件规范化内容的 sha256。算完就落成行上的一级事实。
    - 🔴 读侧**绝不**现算 —— 模板事后更新，老 Story 的快照不变（这正是需求要的
      「实例固定模板版本」；读时现算 = 语义静默跟着模板漂移）。
    - 显式传空串 = 明确写「无快照」（只用于构造/校验收到的老行形态）。
    - ``flow_gates_json`` 同法快照 Gate 声明集合（读侧据此判定，不再按 Flow 名读磁盘模板）。

    绑定主次（036 · 设计 §3.3）：

    - ``binding_role`` 默认 **``primary``** —— 旧调用点（trigger 唯一命中 / 工具显式
      绑定）写的就是「这条 Issue 的主 Flow」。**默认 ≠ 放行**：同一 Issue 已有
      active 主 Flow 时照样抛 ``primary_flow_conflict``。
    - 主 Flow 只能是 ``scope_kind='issue'``（且 ``scope_id`` = Issue 本身）；
      子 Flow 只能是 ``phase`` / ``task``，且 ``scope_id`` 必填。
    - ``state`` / ``origin`` 随行落库；``superseded`` 的行由 ``supersede`` 显式写入
      （交换主 Flow 是**新增一行 + 旧行停用**，不原地改历史）。

    Args:
        binding_role: ``primary``（默认）| ``sub``
        scope_kind: ``issue`` | ``phase`` | ``task``
        scope_id: 作用域 id；主 Flow 省略 = Issue 自己，子 Flow **必填**
        state: ``active``（默认）| ``superseded``
        origin: ``native``（默认）| ``legacy`` | ``migrated``
        conn: 复用**调用方事务**里的连接（``commands.create_issue`` 用它把主绑定与
            Issue 写进同一个事务）。给了 ``conn`` ⇒ 本函数**不** commit / close，
            也不做迁移（缺列直接报错，调用方先 ``ensure_schema()``）。

    Returns:
        落库后的绑定行（:data:`_FLOW_BINDING_FIELDS` 的键集）。

    Raises:
        FlowBindingError: 作用域非法（``primary_flow_scope_invalid`` /
            ``sub_flow_scope_invalid``）或唯一性冲突（``primary_flow_conflict`` /
            ``sub_flow_conflict``）—— 都不写库。
    """
    sid = (story_id or "").strip()
    if not sid:
        raise ValueError("record_flow_binding: story_id 不能为空")
    owned = conn is None
    if owned:
        conn = _connect()
    try:
        columns = _table_columns(conn, "issue_flow_bindings")
        if "binding_role" not in columns or "flow_gates_json" not in columns:
            if not owned:
                # 调用方事务内**不**做迁移：补列 + 回填必须自成事务，混进别人的
                # 事务会把判定上下文一起锁住。要求调用方先 ``ensure_schema()``。
                raise RuntimeError(
                    "issue_flow_bindings 缺少绑定模型列：写绑定前先 ensure_schema()"
                )
            # 老库：先自愈（补列 + 分类老行），再按新模型写 —— 不写半套数据。
            conn.close()
            ensure_schema()
            conn = _connect()
        row = _record_flow_binding_body(
            conn,
            sid,
            flow,
            bound_by=bound_by,
            reason=reason,
            source=source,
            flow_version=flow_version,
            flow_digest=flow_digest,
            flow_gates_json=flow_gates_json,
            binding_role=binding_role,
            scope_kind=scope_kind,
            scope_id=scope_id,
            state=state,
            origin=origin,
        )
        if owned:
            conn.commit()
        return row
    finally:
        if owned:
            conn.close()


def _record_flow_binding_body(
    conn: sqlite3.Connection,
    sid: str,
    flow: str,
    *,
    bound_by: str,
    reason: str,
    source: str,
    flow_version: str | None,
    flow_digest: str | None,
    flow_gates_json: str | None,
    binding_role: str | None,
    scope_kind: str | None,
    scope_id: str | None,
    state: str,
    origin: str | None,
) -> dict:
    """落库主体（**不拥有连接**：提交 / 关闭由 :func:`record_flow_binding` 决定）。

    拆出来的唯一理由：``commands.create_issue`` 要在**自己的事务里**原子写主绑定 ——
    连接归调用方所有 ⇒ 这里一行都不许 ``commit`` / ``close``。
    """
    role = (binding_role or "").strip().lower() or FLOW_BINDING_PRIMARY
    if role not in FLOW_BINDING_ROLES:
        raise ValueError(f"record_flow_binding: 未知 binding_role={binding_role!r}")
    state_v = (state or "").strip().lower() or FLOW_BINDING_ACTIVE
    if state_v not in FLOW_BINDING_STATES:
        raise ValueError(f"record_flow_binding: 未知 state={state!r}")
    origin_v = (origin or "").strip().lower() or FLOW_BINDING_ORIGIN_NATIVE
    if origin_v not in FLOW_BINDING_ORIGINS:
        raise ValueError(f"record_flow_binding: 未知 origin={origin!r}")

    scope_v = (scope_kind or "").strip().lower()
    scope_id_v = (scope_id or "").strip()
    if role == FLOW_BINDING_PRIMARY:
        if scope_v and scope_v != FLOW_BINDING_SCOPE_ISSUE:
            raise FlowBindingError(
                ERR_PRIMARY_FLOW_SCOPE_INVALID,
                f"主 Flow 的作用域必须是 issue（收到 {scope_v!r}）",
                binding_role=role,
                scope_kind=scope_v,
            )
        scope_v = FLOW_BINDING_SCOPE_ISSUE
        if scope_id_v and scope_id_v != sid:
            raise FlowBindingError(
                ERR_PRIMARY_FLOW_SCOPE_INVALID,
                f"主 Flow 的 scope_id 必须是 Issue 本身（收到 {scope_id_v!r}）",
                binding_role=role,
                scope_kind=scope_v,
                scope_id=scope_id_v,
            )
        scope_id_v = sid
    else:
        if scope_v not in FLOW_BINDING_SUB_SCOPES:
            raise FlowBindingError(
                ERR_SUB_FLOW_SCOPE_INVALID,
                f"子 Flow 的作用域必须是 phase / task（收到 {scope_v!r}）",
                binding_role=role,
                scope_kind=scope_v,
            )
        if not scope_id_v:
            raise FlowBindingError(
                ERR_SUB_FLOW_SCOPE_INVALID,
                "子 Flow 必须给出 scope_id（phase / task 的 id）",
                binding_role=role,
                scope_kind=scope_v,
            )

    # 唯一性预检（给得出可读错误码）；最终兜底是部分唯一索引（并发下仍拦得住）。
    if state_v == FLOW_BINDING_ACTIVE:
        if role == FLOW_BINDING_PRIMARY:
            clash = conn.execute(
                "SELECT id, flow FROM issue_flow_bindings"
                " WHERE issue_id = ? AND binding_role = 'primary' AND state = 'active'"
                " ORDER BY id DESC LIMIT 1",
                (sid,),
            ).fetchone()
            if clash is not None:
                raise FlowBindingError(
                    ERR_PRIMARY_FLOW_CONFLICT,
                    f"Issue {sid} 已有 active 主 Flow（binding#{clash['id']}={clash['flow']}）",
                    issue_id=sid,
                    existing_binding_id=clash["id"],
                    existing_flow=clash["flow"],
                )
        else:
            clash = conn.execute(
                "SELECT id, issue_id, flow FROM issue_flow_bindings"
                " WHERE binding_role = 'sub' AND state = 'active'"
                "   AND scope_kind = ? AND scope_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (scope_v, scope_id_v),
            ).fetchone()
            if clash is not None:
                raise FlowBindingError(
                    ERR_SUB_FLOW_CONFLICT,
                    f"{scope_v} {scope_id_v} 已有 active 子 Flow"
                    f"（binding#{clash['id']}={clash['flow']}）",
                    scope_kind=scope_v,
                    scope_id=scope_id_v,
                    existing_binding_id=clash["id"],
                    existing_flow=clash["flow"],
                    existing_issue_id=clash["issue_id"],
                )

    if flow_version is None or flow_digest is None or flow_gates_json is None:
        # ⚠️ 延迟导入：``flow.templates`` 顶部 import 本模块 —— 模块级互导会成环。
        from .templates import resolve_flow_gates_snapshot, resolve_template_snapshot

        if flow_version is None or flow_digest is None:
            snap_version, snap_digest = resolve_template_snapshot(flow)
            if flow_version is None:
                flow_version = snap_version
            if flow_digest is None:
                flow_digest = snap_digest
        if flow_gates_json is None:
            # 绑定时刻唯一的声明快照；读侧之后不再读磁盘模板
            flow_gates_json = json.dumps(
                resolve_flow_gates_snapshot(flow), ensure_ascii=False, sort_keys=True
            )

    try:
        cur = conn.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, bound_by, reason, source, flow_version, flow_digest,"
            "  flow_gates_json, binding_role, scope_kind, scope_id, state, origin)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid, flow, bound_by, reason, source, flow_version, flow_digest,
                flow_gates_json, role, scope_v, scope_id_v, state_v, origin_v,
            ),
        )
    except sqlite3.IntegrityError as exc:  # 并发下预检被绕过 ⇒ 唯一索引兜住
        if "FOREIGN KEY" in str(exc).upper():
            # Issue 不存在 / 引用无效 —— 不是绑定模型的事，原样抛出（不冒充冲突）。
            raise
        code = (
            ERR_PRIMARY_FLOW_CONFLICT
            if role == FLOW_BINDING_PRIMARY
            else ERR_SUB_FLOW_CONFLICT
        )
        raise FlowBindingError(
            code,
            f"绑定唯一性冲突（{role} / {scope_v} {scope_id_v}）：{exc}",
            binding_role=role,
            scope_kind=scope_v,
            scope_id=scope_id_v,
        ) from exc

    select = _flow_binding_select(_table_columns(conn, "issue_flow_bindings"))
    row = conn.execute(
        f"SELECT {select} FROM issue_flow_bindings WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return dict(row) if row else {}


def list_flow_bindings(story_id: str) -> list[dict]:
    """Story 的 flow 绑定历史（按写入顺序升序，含主次 / 作用域 / 状态 / 模板快照）。

    036 之前的库（新列还不存在）如实返回空串 / NULL —— 不报错，也不假装已分类。
    """
    conn = _connect()
    select = _flow_binding_select(_table_columns(conn, "issue_flow_bindings"))
    rows = conn.execute(
        f"SELECT {select} FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id",
        (story_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_primary_flow(
    issue_id: str, *, conn: sqlite3.Connection | None = None
) -> dict | None:
    """这条 Issue 的 **active 主 Flow**（没有 ⇒ ``None``，不猜）· The one primary flow.

    🔴 这是「主 Flow 是谁」的**唯一读口**：读面（``primary_flow`` 投影）、启动守卫与
    后续命令服务都应走它，不要自己去 :func:`list_flow_bindings` 里按时间挑一条 ——
    「谁最后写的谁就是主」正是 ADR 要消灭的歧义。

    ``None`` 的三种情形都如实返回 ``None``：没有绑定、绑定都已被 supersede、
    036 之前的库（还没有主次概念 ⇒ 无从断言）。
    """
    sid = (issue_id or "").strip()
    if not sid:
        return None
    owned = conn is None
    working = conn if conn is not None else _connect()
    try:
        columns = _table_columns(working, "issue_flow_bindings")
        if "binding_role" not in columns:
            return None
        select = _flow_binding_select(columns)
        row = working.execute(
            f"SELECT {select} FROM issue_flow_bindings"
            " WHERE issue_id = ? AND binding_role = 'primary' AND state = 'active'"
            " ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if owned:
            working.close()


def require_primary_flow(
    issue_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    surface: str = "",
) -> dict:
    """🚧 启动守卫：没有 active 主 Flow 的 Issue **不得开始执行** · Startup guard.

    设计依据：「Issue 必须有唯一主 Flow」（[ADR](../../docs/ADR.md)）、
    生命周期与执行 Flow §3.3。判据只有一条 —— :func:`get_primary_flow` 有行；
    没有（无绑定 / 绑定都已 supersede / 未分类行 / 036 之前的库）⇒ 一律拒绝，
    **不猜**哪条历史行「大概就是主 Flow」。

    为什么是一个**可复用函数**而不是散在各入口的判断：真正会把 Issue 推进到
    ``assigned`` / ``in_progress`` 的路径不止一条（生命周期写入口、工具层推进、
    将来的分配命令），三条路各写一遍判据就必然漂移。这里只做判定与拒绝，不写库。

    Args:
        conn: 复用调用方连接（判定必须就是写库的那个连接 —— 另开一个库会在
            空库上判「没有主 Flow」而误拒，或反过来误放）。
        surface: 调用点标识（只进错误 ``detail``，供排错定位）。

    Returns:
        主 Flow 绑定行（:func:`get_primary_flow` 的键集）。

    Raises:
        FlowBindingError: ``primary_flow_required``（``detail`` 带 ``issue_id`` /
            ``surface``）。调用方负责把它翻成自己的回话形状。
    """
    row = get_primary_flow(issue_id, conn=conn)
    if row is not None:
        return row
    raise FlowBindingError(
        ERR_PRIMARY_FLOW_REQUIRED,
        f"Issue {issue_id} 没有 active 主 Flow —— 先绑定主 Flow 才能开始执行"
        + (f"（{surface}）" if surface else ""),
        issue_id=str(issue_id or ""),
        surface=surface,
    )


def supersede_flow_binding(
    binding_id: int | None = None,
    *,
    story_id: str = "",
    flow: str = "",
    now_ms: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """显式停用一条绑定：``state='superseded'`` + ``superseded_at_ms``，**不原地改版本**。

    语义（036 · 设计 §3.3「换主 = 新增一行 + 旧行停用」）：

    - 旧行只改 ``state`` 与 ``superseded_at_ms``：``flow`` / ``flow_version`` /
      ``flow_digest``（绑定时刻的模板快照）**一个字都不动** —— 它是当时的事实。
    - 停用后该行**不可再写**：再次 supersede 抛 ``flow_binding_superseded``
      （历史行是终态，不是可反复翻转的开关）。
    - 停用主 Flow 不会自动选新主：调用方随后用 :func:`record_flow_binding` 显式写
      新的 ``primary``（唯一性由部分唯一索引兜底，不靠这里放行）。
    - 未分类行（036 之前的老行、或迁移留作歧义的行）被停用时，按迁移的同一口径
      补分类（``primary`` / ``issue`` / ``scope_id=issue_id``），否则
      ``_migrate_flow_binding_roles`` 会把这条老行重新回填成 ``active``。

    定位方式二选一：``binding_id``，或 ``story_id`` + ``flow``（取该 Issue 上
    ``flow`` 相同的 active 行）。

    Returns:
        停用后的绑定行（:data:`_FLOW_BINDING_FIELDS` 的键集）。

    Raises:
        ValueError: 既没给 ``binding_id`` 也没给 ``story_id`` / 全空。
        KeyError: 找不到目标行（不静默造行）。
        FlowBindingError: 目标行已是 ``superseded``（``flow_binding_superseded``）。
    """
    owned = conn is None
    working = conn if conn is not None else _connect()
    try:
        columns = _table_columns(working, "issue_flow_bindings")
        if "binding_role" not in columns:
            raise RuntimeError(
                "issue_flow_bindings 缺少 036 主次列：停用绑定前先 ensure_schema()"
            )
        select = _flow_binding_select(columns)
        if binding_id is not None:
            row = working.execute(
                f"SELECT {select} FROM issue_flow_bindings WHERE id = ?",
                (int(binding_id),),
            ).fetchone()
        else:
            sid = (story_id or "").strip()
            flow_v = (flow or "").strip()
            if not sid or not flow_v:
                raise ValueError(
                    "supersede_flow_binding: 需要 binding_id，或 story_id + flow"
                )
            row = working.execute(
                f"SELECT {select} FROM issue_flow_bindings"
                " WHERE issue_id = ? AND flow = ? AND state = 'active'"
                " ORDER BY id DESC LIMIT 1",
                (sid, flow_v),
            ).fetchone()
        if row is None:
            raise KeyError(
                f"flow binding not found: binding_id={binding_id!r}"
                f" story_id={story_id!r} flow={flow!r}"
            )
        current = dict(row)
        if current.get("state") == FLOW_BINDING_SUPERSEDED:
            raise FlowBindingError(
                ERR_FLOW_BINDING_SUPERSEDED,
                f"binding#{current.get('binding_id')} 已停用，历史行不可再写",
                issue_id=current.get("issue_id") or current.get("story_id") or "",
                binding_id=current.get("binding_id"),
                flow=current.get("flow") or "",
            )
        stamp = int(now_ms if now_ms is not None else _now_ms())
        # 未分类行：按迁移口径补分类，避免下一次 ensure_schema 把它回填成 active。
        working.execute(
            "UPDATE issue_flow_bindings"
            "   SET state = 'superseded',"
            "       superseded_at_ms = ?,"
            "       binding_role = CASE WHEN COALESCE(binding_role, '') = ''"
            "                           THEN 'primary' ELSE binding_role END,"
            "       scope_kind = CASE WHEN COALESCE(scope_kind, '') = ''"
            "                         THEN 'issue' ELSE scope_kind END,"
            "       scope_id = CASE WHEN COALESCE(scope_id, '') = ''"
            "                       THEN issue_id ELSE scope_id END,"
            "       origin = CASE WHEN COALESCE(origin, '') = ''"
            "                     THEN 'legacy' ELSE origin END"
            " WHERE id = ?",
            (stamp, current.get("binding_id")),
        )
        fresh = working.execute(
            f"SELECT {select} FROM issue_flow_bindings WHERE id = ?",
            (current.get("binding_id"),),
        ).fetchone()
        if owned:
            working.commit()
        return dict(fresh) if fresh else {}
    finally:
        if owned:
            working.close()


def record_story_trigger(
    story_id: str,
    *,
    source_type: str = "",
    source_ref: str = "",
    reply_channel: str = "none",
    flow: str = "",
    dedup_key: str = "",
) -> None:
    """审计：记录这条 Story 是被什么引发的（来源类型 / 来源标识 / 回程通道）。"""
    conn = _connect()
    conn.execute(
        "INSERT INTO issue_triggers "
        "(issue_id, source_type, source_ref, reply_channel, flow, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (story_id, source_type, source_ref, reply_channel or "none", flow, dedup_key),
    )
    conn.commit()
    conn.close()


def find_issue_by_trigger(dedup_key: str) -> Issue | None:
    """按触发去重键找已存在的 Story（幂等：同一来源不重复建）。"""
    key = (dedup_key or "").strip()
    if not key:
        return None
    conn = _connect()
    row = conn.execute(
        "SELECT s.* FROM issues s "
        "JOIN issue_triggers t ON t.issue_id = s.id "
        "WHERE t.dedup_key = ?" + _alive_filter(conn, "s.") + " ORDER BY t.id LIMIT 1",
        (key,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return _row_to_issue(row)


def list_issues(
    status: str = "",
    limit: int = 20,
    order_by: str = "updated_at",
    order_dir: str = "desc",
    business_line_key: str = "",
) -> tuple[list[Issue], int]:
    """列出 Story（不含 content，控上下文）+ 总数。

    ``business_line_key``（0.4.0 · 056）= 按业务线分类过滤；空串 = 不过滤。列未装
    （056 之前的老库）⇒ 非空过滤如实返回空（**不猜**，也不静默当未分类）。

    Returns:
        (stories, total) — total 为按 status 过滤后的总数（COUNT(*)），不受 limit 影响。
    """
    if order_by not in ("created_at", "updated_at"):
        order_by = "updated_at"
    if order_dir not in ("asc", "desc"):
        order_dir = "desc"

    branch_key = str(business_line_key or "").strip()
    conn = _connect()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(issues)")}
    has_branch = "business_line_key" in columns
    has_project = "project_id" in columns
    has_issue_key = "issue_key" in columns
    clauses: list[str] = []
    params_list: list[object] = []
    if status:
        clauses.append("status = ?")
        params_list.append(status)
    if branch_key:
        if not has_branch:
            conn.close()
            return [], 0
        clauses.append("business_line_key = ?")
        params_list.append(branch_key)
    if _soft_delete_supported(conn):
        clauses.append("deleted_at_ms IS NULL")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params = tuple(params_list)

    total = conn.execute(
        f"SELECT COUNT(*) FROM issues {where}", params
    ).fetchone()[0]

    select_cols = "id, title, status, created_at, updated_at, assignee"
    if has_branch:
        select_cols += ", business_line_key"
    if has_project:
        select_cols += ", project_id"
    if has_issue_key:
        select_cols += ", issue_key"
    rows = conn.execute(
        f"SELECT {select_cols} "
        f"FROM issues {where} ORDER BY {order_by} {order_dir.upper()} LIMIT ?",
        params + (limit,),
    ).fetchall()
    conn.close()

    stories = []
    for r in rows:
        stories.append(
            Issue(
                id=r["id"], title=r["title"], status=r["status"],
                assignee=r["assignee"] or "",
                content="",
                user_id="",
                created_at=r["created_at"],
                updated_at=r["updated_at"],
                business_line_key=r["business_line_key"] if has_branch else "",
                project_id=r["project_id"] if has_project else "",
                issue_key=r["issue_key"] if has_issue_key else "",
            )
        )
    return stories, total


#: 引用解析结果 · How an issue reference resolved (see :func:`resolve_issue_ref`).
ISSUE_REF_ID = "id"
ISSUE_REF_KEY = "issue_key"
ISSUE_REF_AMBIGUOUS = "ambiguous"
ISSUE_REF_NOT_FOUND = "not_found"


def resolve_issue_ref(
    conn: sqlite3.Connection, ident: str, *, alive_only: bool = False
) -> tuple[sqlite3.Row | None, str]:
    """把 Issue 引用（内部 id 或 ``KEY-123``）解析成**唯一一行** · Resolve one issue reference.

    这是所有接受 ``story_id`` / ``issue_id`` 入口的**唯一解析点**（``get_issue`` /
    ``get_issue_opt`` / ``flow.commands._read_story`` / ``_resolve_issue_ref`` 都调它）：

    1. **内部 id 优先**：``id = <原文>`` 命中即返回 —— 同串的 issue_key 不会改变指向；
    2. 内部 id 没命中才按 ``issue_key`` 解析（按大写比对，编号始终大写存储）；
    3. 同一个 ``issue_key`` 命中多行（老库缺唯一索引 / 手工数据）⇒ **fail closed**：
       返回 ``(None, "ambiguous")``，绝不 ``LIMIT 1`` 随便挑一条；
    4. ``alive_only=True`` 时忽略已软删的行（读面口径：软删 ≡ 不存在）。
    """
    raw = str(ident or "").strip()
    if not raw:
        return None, ISSUE_REF_NOT_FOUND
    suffix = _alive_filter(conn) if alive_only else ""
    row = conn.execute(
        f"SELECT * FROM issues WHERE id = ?{suffix}", (raw,)
    ).fetchone()
    if row is not None:
        return row, ISSUE_REF_ID
    rows = conn.execute(
        f"SELECT * FROM issues WHERE issue_key = ?{suffix} LIMIT 2", (raw.upper(),)
    ).fetchall()
    if len(rows) == 1:
        return rows[0], ISSUE_REF_KEY
    if len(rows) > 1:
        return None, ISSUE_REF_AMBIGUOUS
    return None, ISSUE_REF_NOT_FOUND


def issue_ref_missing_detail(ident: str, outcome: str) -> str:
    """not-found 文案的共用后缀 —— 说清按哪种引用没找到（歧义 / 两种都没命中）。"""
    raw = str(ident or "").strip()
    if outcome == ISSUE_REF_AMBIGUOUS:
        return f"{raw} (ambiguous issue_key: more than one issue shares this key)"
    return f"{raw} (no issue matches this internal id or issue_key)"


def get_issue(story_id: str) -> Issue:
    conn = _connect()
    try:
        row, outcome = resolve_issue_ref(conn, story_id, alive_only=True)
    finally:
        conn.close()
    if not row:
        raise KeyError(f"Story not found: {issue_ref_missing_detail(story_id, outcome)}")
    return _row_to_issue(row)


def get_issue_opt(story_id: str) -> Issue | None:
    """Get Story by ID (or ``issue_key``); returns None instead of raising when not found.

    已软删的 Story 与「不存在」同义（``deleted_at_ms IS NOT NULL`` ⇒ ``None``）。
    """
    conn = _connect()
    try:
        row, _outcome = resolve_issue_ref(conn, story_id, alive_only=True)
    finally:
        conn.close()
    if not row:
        return None
    return _row_to_issue(row)


def update_story_status(story_id: str, status: str) -> None:
    """更新 Story 状态 · Update Story status。

    🚪 **不再是「第二条终态写入路」**（2026-11 补丁）：

    - ``status='archived'`` ⇒ 直接交给 :func:`archive_story`（**唯一公开归档出口** ——
      门禁、token 兑现、人类覆盖留痕、锚点收尾都在那里），本函数只做转发，不再自己写
      ``UPDATE issues SET status='archived'``。曾经这里绕过门禁，全靠 ``024`` 的
      触发器兜底；那是「最后一道」，不该当「第一道」用。
    - ``status='done'`` / ``'resolved'`` ⇒ 交给 :func:`flow.completion.resolve_issue`
      （**完成收口唯一写入者**）：先过 ``require_resolution_ready``（Task 全完成 +
      必需联调 Gate 全 ``pass``），再问旧发布门禁（``ACTION_COMPLETE``），
      通过才写 **``resolved``** —— ``done`` 本阶段**没有任何新写入**（历史行原样保留）。
      顺序是「先判后签」：被拒的完成不签发一次性 token。
      调用方仍传 ``done`` 只是沿用老动作名，落点一样是 ``resolved``。
      不通过抛 :class:`ResolutionBlocked` / :class:`gate.GateBlocked` 且**一行状态都不写**。
    - 其余状态 = 回退语义（清 ``archived_at``），不推进终态，不过门禁。

    未开闸的项目行为与改动前完全一致（关闭态门禁第一时间放行、零开销）。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return
    norm = str(status or "").strip().lower()

    if norm == "archived":
        archive_story(sid, surface="db.update_story_status")
        return

    conn = _connect()
    try:
        if norm in ("done", "resolved"):
            # 🚪 完成收口（036 上线前补口）：``done`` / ``resolved`` **同一服务、同一落点**。
            #    ``done`` 只作为老调用方的动作名保留 —— 实际写 ``resolved``，不再有
            #    第二条 ``done`` 写入路（见 :mod:`shepherd.flow.completion`）。
            from shepherd.flow import completion as _completion
            from shepherd.flow import gate_results as _gate_results

            try:
                _completion.resolve_issue(
                    sid, conn=conn, surface="db.update_story_status"
                )
            except _completion.CompletionError as exc:
                if exc.code == _completion.CODE_STORY_NOT_FOUND:
                    # 保持老的「静默无事发生」（不为一颗幽灵 Story 写任何东西）
                    return
                raise ResolutionBlocked(exc.code, str(exc), **exc.detail) from exc
            except _gate_results.GateDecisionError as exc:
                raise ResolutionBlocked(exc.code, str(exc), **exc.detail) from exc
            conn.commit()
            return
        if norm in ("assigned", "in_progress"):
            # 🚧 启动守卫（036 · 阶段 2）：没有 active 主 Flow 的 Issue 不得进入
            # 「已分配 / 进行中」。裸 Issue（含 108 条 unbound）照样可读、可对话，
            # 只是不能开始 —— 先绑主 Flow（story(flow_bind) / create_issue(flow=…)）。
            require_primary_flow(sid, conn=conn, surface="db.update_story_status")
        conn.execute(
            "UPDATE issues SET status = ?, "
            "archived_at = NULL, "
            "updated_at = datetime('now', 'localtime') WHERE id = ?",
            (status, sid),
        )
        conn.commit()
    finally:
        conn.close()


def _require_story_gate(
    story_id: str, action: str, *, conn: sqlite3.Connection | None = None, surface: str = ""
) -> str:
    """🚪 门禁（**阻断态**）：推进 Story 终态前问一次，不通过就抛 :class:`gate.GateBlocked`。

    刻意放在**写入方**（:func:`archive_story` / :func:`update_story_status`）而不是各调用点：
    终态推进的入口只有这几处，将来第 N 个调用者不需要（也不应该）记得自己再问一次。
    **关闭态** ``release_gate`` 第一时间放行 —— 未开闸的项目零开销、零日志、行为与改动前
    完全一致。

    Args:
        action: :data:`gate.ACTION_ARCHIVE` | :data:`gate.ACTION_COMPLETE` —— 判据不同，
            但「谁写入谁负责问」这条纪律一致（两个 status 同属终态，不能一个管一个不管）。
        conn: 复用调用方连接 —— **判库必须就是写库**：不给 conn 会按默认路径另开一个库，
            路径配错时就会在空库上判「关闭态」而放行。

    Returns:
        通过时签发的一次性 token（未启用 / 无 gate_tokens 表 ⇒ ``""``）。

    Raises:
        gate.GateBlocked: 该项目已开闸且门禁不通过。
    """
    from shepherd.flow import gate as _gate

    result = _gate.release_gate(story_id, action, conn=conn)
    if not result.ok:
        raise _gate.GateBlocked(result, surface=surface or "db.story_gate")
    return result.token


def _now_ms() -> int:
    """当前 UTC epoch 毫秒（与契约的 ``*_at_ms`` 同口径）。"""
    from . import _sqlite_guard as _guard

    return _guard.now_ms()


def _consume_archive_token(
    conn: sqlite3.Connection, token: str, *, now_ms: int
) -> str:
    """兑现一次 token：返回它的 ``override_reason``（空 = 普通放行）。

    触发器（024）在 UPDATE 时已经消费过 token；这里只补「没有触发器」的场景
    （例如库里没装 024），保证 token 仍然一次性。
    """
    if not token:
        return ""
    try:
        from . import _sqlite_guard as _guard

        if not _guard.has_table(conn, "gate_tokens"):
            return ""
        row = conn.execute(
            "SELECT override_reason FROM gate_tokens WHERE token = ?", (token,)
        ).fetchone()
        reason = str(row[0] or "") if row is not None else ""
        conn.execute(
            "UPDATE gate_tokens SET consumed_at_ms = ? "
            "WHERE token = ? AND consumed_at_ms IS NULL",
            (int(now_ms), token),
        )
        return reason
    except Exception:  # noqa: BLE001 - 凭证收尾失败不改变已经发生的归档
        return ""


def _mark_archive_override(
    conn: sqlite3.Connection, story_id: str, reason: str
) -> None:
    """把人类覆盖原因落到 Story 上（**永久显示**；列不存在则跳过）。"""
    if not reason:
        return
    try:
        from . import _sqlite_guard as _guard

        if "archived_override_reason" not in _guard.table_columns(conn, "issues"):
            return
        conn.execute(
            "UPDATE issues SET archived_override_reason = ? WHERE id = ?",
            (reason, story_id),
        )
    except Exception:  # noqa: BLE001 - 留痕失败不改变归档结论
        pass


def _archive_unchecked(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    reason: str = "",
    archived_by: str = "",
) -> bool:
    """**私有**：只写 ``status='archived'``，不判门禁、不提交、不清理锚点。

    公开面只有 :func:`archive_story`（门禁 + 事务 + 锚点收尾都在那里）。
    命令服务在**自己的事务**里调它，因此这里的提交与收尾必须留给调用方。

    037 卡 2 起同时留痕（老库缺列 ⇒ 跳过该列，不炸）：

    - ``archived_from_status``：**这次**归档前的原始状态（``UPDATE`` 右侧取旧值）。
      空串 = 历史归档行（读面 ``legacy_archived``），不猜成 ``done``。
    - ``archive_reason`` / ``archived_by``：只在调用方给了值时才覆盖，
      空参数保持原值（幂等重放不把「为什么」擦掉）。
    """
    from . import _sqlite_guard as _guard

    columns = _guard.table_columns(conn, "issues")
    # 状态位固定写成字面量前缀：``tests/test_flow_reopen_guard.py`` 用
    # ``UPDATE issues SET status\s*=`` 扫「能不能写 issues.status 的入口」，
    # 这里必须保持可被扫到（否则登记表会对不上，等于给审计开了后门）。
    sql = "UPDATE issues SET status = 'archived'"
    assignments = [
        "archived_at = datetime('now', 'localtime')",
        "updated_at = datetime('now', 'localtime')",
    ]
    params: list[Any] = []
    if "archived_from_status" in columns:
        # SQLite 的 UPDATE 右侧取**旧值** ⇒ 这就是「归档前是什么状态」。
        assignments.append("archived_from_status = status")
    if "archive_reason" in columns:
        assignments.append(
            "archive_reason = CASE WHEN ? <> '' THEN ? ELSE archive_reason END"
        )
        params.extend([str(reason or ""), str(reason or "")])
    if "archived_by" in columns:
        assignments.append("archived_by = CASE WHEN ? <> '' THEN ? ELSE archived_by END")
        params.extend([str(archived_by or ""), str(archived_by or "")])
    params.append(story_id)
    cur = conn.execute(
        sql + ", " + ", ".join(assignments) + " WHERE id = ?" + _alive_filter(conn),
        params,
    )
    return cur.rowcount > 0


def archive_story(
    story_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    surface: str = "db.archive_story",
    gate_token: str = "",
    reason: str = "",
    archived_by: str = "",
) -> bool:
    """标记 Story 为已归档 + 记录归档时间 · Mark Story archived with timestamp.

    🔴 **Story 归档 = 锚点生命周期终点**（唯一公开归档出口）：归档那一刻把「这条对端的
    脉络」锚点清掉（``tools.send_message.forget_story_anchor``）—— 否则一条已归档的
    Story 仍会被后续派单**静默继承**（旧锚点冒充当前脉络）。
    与 TTL 是两条互补的清理路径（见 ``send_message`` 的锚点注释）。

    🚪 门禁（**阻断态**）也在这里问一次（:func:`_require_story_gate`）：四条既有归档
    路径（自动归档 / 待收口超时 / 工具 / 飞书命令）与命令服务都经由本函数，
    ``surface`` 由调用方显式传入（默认 ``db.archive_story``），审计里看得出是谁归档的。
    同一条纪律也约束 :func:`update_story_status`：它把 ``status='archived'`` 转发到这里，
    不再自己写终态（唯一的归档写入者就是本函数）。
    **未开闸的项目行为与改动前完全一致**；已开闸项目不通过时抛
    :class:`gate.GateBlocked` 且**一行状态都不写**。

    Args:
        story_id: Story id
        conn: 复用调用方连接（**事务归调用方**：不提交、不关连接、不清锚点 ——
            调用方提交后自己调 :func:`forget_story_anchors`）
        surface: 归档发起面（只进日志/审计，不参与判定）
        gate_token: 已经签发的门禁凭证（**人类覆盖路径专用**：``gate.override_gate``
            签发后传入）。校验「未消费 + 未过期 + 同 Story 同 action」，不合法一律
            ``ValueError``；空 = 由本函数自己问门禁。

    Returns:
        True if the story existed (row updated), False if not found.

    Raises:
        gate.GateBlocked: 该项目已开闸且门禁不通过（没有任何写入）。
        ValueError: 传入的 ``gate_token`` 不存在 / 已消费 / 已过期 / 不匹配。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return False
    owned = conn is None
    working = conn if conn is not None else _connect()
    existed = False
    try:
        if gate_token:
            if not _gate_token_usable(
                working, gate_token, sid, "archive", now_ms=_now_ms()
            ):
                raise ValueError(
                    "archive_story: gate_token 不存在 / 已消费 / 已过期 / 不匹配"
                )
            token = gate_token
        else:
            from shepherd.flow import gate as _gate

            token = _require_story_gate(
                sid, _gate.ACTION_ARCHIVE, conn=working, surface=surface
            )
        existed = _archive_unchecked(
            working, sid, reason=reason, archived_by=archived_by
        )
        if existed:
            override_reason = _consume_archive_token(working, token, now_ms=_now_ms())
            _mark_archive_override(working, sid, override_reason)
        if owned:
            working.commit()
    finally:
        if owned:
            working.close()
    # 锚点清理只在「自己开的连接」路径做（外部连接由调用方在提交后调 forget_story_anchors）
    if owned and existed:
        forget_story_anchors(sid)
    return existed


def forget_story_anchors(story_id: str) -> None:
    """归档后清理该 Story 的锚点（**旁路**：任何失败都不得影响归档）.

    懒导入：``flow`` 层不依赖 ``tools`` 的导入期状态（同 ``summary_mode`` 先例）。
    本模块没有 logger（低层库），失败按**不静默**的一行 ``print`` 记账。

    公开化原因：命令服务在**自己的事务**里归档（``archive_story(conn=...)``），
    提交成功之后才该清锚点 —— 它需要这个函数，而不是自己再抄一份。
    """
    try:
        from shepherd.tools.send_message import forget_story_anchor

        forget_story_anchor(story_id, reason="archived")
    except Exception as exc:  # noqa: BLE001 - 归档已发生，收尾失败只记账
        print(
            f"[flow.db] archive_story: 锚点清理失败 story={story_id}"
            f"（归档已发生，不静默）: {exc}",
            flush=True,
        )


#: reopen 的两种落点（036 · 阶段 3.5）—— 由「有没有 active 主 Flow」唯一决定。
REOPEN_WITH_PRIMARY = "in_progress"
REOPEN_WITHOUT_PRIMARY = "open"


def reopen_story(story_id: str) -> bool:
    """恢复已归档 Story，清除归档时间 · Reopen archived Story.

    🚧 **按主 Flow 分两种落点**（036 · 阶段 3.5，取代旧的「一律写 in_progress」）：

    - 有 active 主 Flow ⇒ ``archived → in_progress``（恢复既有工作的语义不变）。
    - 没有 active 主 Flow ⇒ ``archived → open``，**不进 ``in_progress``**：
      裸 Issue 不能借「重新打开」绕开启动守卫（:func:`require_primary_flow`）。
      归档照常可恢复成待办，只是要先绑主 Flow 才能开始。

    判据与写入用**同一个连接**（:func:`get_primary_flow` 的 ``conn`` 参数），
    不在判定后另开一个库。

    Only archived stories are reopened; other statuses are untouched.
    重复调用幂等：第二次已经不再是 ``archived`` ⇒ ``False``，一行不写。

    Returns:
        True if a story was actually reopened, False otherwise.
        需要知道落在哪个状态（``open`` / ``in_progress``）时用
        :func:`reopen_story_detail`。
    """
    return bool(reopen_story_detail(story_id).get("reopened"))


def reopen_story_detail(story_id: str) -> dict[str, Any]:
    """恢复已归档 Story，并如实回报**落在哪个状态** · Reopen + report landing status.

    ``db.reopen_story`` 的布尔壳只够回答「有没有恢复」，而调用方（``story_archive``
    工具 / ``/continue`` 命令）必须把「恢复到待办、还没法开始」如实告诉用户 ——
    这里把落点、是否缺主 Flow 一并返回，调用方不必再猜一次（也不必各自重新读库）。

    Returns:
        ``{"reopened": bool, "previous_status": str, "new_status": str,
        "primary_flow": dict | None, "primary_flow_required": bool}``

        - ``reopened``：本次是否真的改写了状态（非 ``archived`` / 不存在 ⇒ ``False``）
        - ``new_status``：落点（``in_progress`` / ``open``）；没恢复 ⇒ ``""``
        - ``primary_flow_required``：``True`` ⇒ 只恢复到待办，先绑主 Flow 才能开始
    """
    sid = str(story_id or "").strip()
    empty: dict[str, Any] = {
        "reopened": False,
        "previous_status": "",
        "new_status": "",
        "primary_flow": None,
        "primary_flow_required": False,
    }
    if not sid:
        return empty

    working = _connect()
    try:
        row = working.execute(
            f"SELECT status FROM issues WHERE id = ?{_alive_filter(working)}", (sid,)
        ).fetchone()
        previous = str(row["status"] or "") if row is not None else ""
        if previous != "archived":
            # 非 archived（含不存在 / 已软删）⇒ 一行不写；重复 reopen 走这里（幂等）。
            return {**empty, "previous_status": previous}

        # 判定必须就是写库的这个连接（同 update_story_status 的纪律）。
        primary = get_primary_flow(sid, conn=working)
        target = REOPEN_WITH_PRIMARY if primary is not None else REOPEN_WITHOUT_PRIMARY
        cur = working.execute(
            "UPDATE issues SET status = ?, "
            "archived_at = NULL, "
            "updated_at = datetime('now', 'localtime') "
            "WHERE id = ? AND status = 'archived'"
            + _alive_filter(working),
            (target, sid),
        )
        working.commit()
        reopened = cur.rowcount > 0
        return {
            "reopened": reopened,
            "previous_status": previous,
            "new_status": target if reopened else "",
            "primary_flow": primary,
            "primary_flow_required": primary is None,
        }
    finally:
        working.close()


def _row_to_issue(row: sqlite3.Row) -> Issue:
    keys = row.keys()

    def _col(name: str, default: Any = "") -> Any:
        return row[name] if name in keys else default

    return Issue(
        id=row["id"], title=row["title"], status=row["status"],
        assignee=row["assignee"],
        content=_col("content"),
        user_id=_col("user_id"),
        created_at=row["created_at"],
        updated_at=_col("updated_at"),
        archived_at=_col("archived_at"),
        source_type=_col("source_type"),
        source_ref=_col("source_ref"),
        created_by_incarnation=_col("created_by_incarnation"),
        owner=_col("owner"),
        reply_channel=_col("reply_channel", "none"),
        flow=_col("flow"),
        flow_status=_col("flow_status"),
        deleted_at_ms=int(_col("deleted_at_ms", 0) or 0),
        archived_override_reason=_col("archived_override_reason"),
        type=_col("type", "story") or "story",
        issue_key=_col("issue_key"),
        issue_number=int(_col("issue_number", 0) or 0),
        project_id=_col("project_id"),
        parent_issue_id=_col("parent_issue_id"),
        lifecycle_version_id=_col("lifecycle_version_id"),
        completion_policy=_col("completion_policy"),
        reporter_uid=_col("reporter_uid"),
        creator_uid=_col("creator_uid"),
        assigner_uid=_col("assigner_uid"),
        verifier_uid=_col("verifier_uid"),
        archive_reason=_col("archive_reason"),
        archived_by=_col("archived_by"),
        archived_from_status=_col("archived_from_status"),
        verification_evidence=_col("verification_evidence"),
        first_owner_uid=_col("first_owner_uid"),
        first_owner_at_ms=int(_col("first_owner_at_ms", 0) or 0),
        business_line_key=_col("business_line_key"),
        business_line_digest=_col("business_line_digest"),
    )


# ── Phase CRUD ──

def create_phase(
    story_id: str,
    title: str,
    sequence: int = 1,
    *,
    parallel_group: str = "",
    join_policy: str = "all",
) -> FlowPhase:
    import uuid
    phase_id = f"phase-{uuid.uuid4().hex[:8]}"
    conn = _connect()
    conn.execute(
        "INSERT INTO flow_phases"
        " (id, issue_id, title, sequence, parallel_group, join_policy)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            phase_id,
            story_id,
            title,
            sequence,
            str(parallel_group or ""),
            str(join_policy or "all"),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM flow_phases WHERE id = ?", (phase_id,)).fetchone()
    conn.close()
    return _row_to_phase(row)


def get_phase(phase_id: str) -> FlowPhase:
    conn = _connect()
    row = conn.execute("SELECT * FROM flow_phases WHERE id = ?", (phase_id,)).fetchone()
    conn.close()
    if not row:
        raise KeyError(f"Phase not found: {phase_id}")
    return _row_to_phase(row)


def get_story_phases(story_id: str) -> list[FlowPhase]:
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM flow_phases WHERE issue_id = ? ORDER BY sequence", (story_id,)
    ).fetchall()
    conn.close()
    return [_row_to_phase(r) for r in rows]


def _row_to_phase(row: sqlite3.Row) -> FlowPhase:
    keys = row.keys()
    return FlowPhase(
        id=row["id"], story_id=row["issue_id"], title=row["title"],
        sequence=row["sequence"], status=row["status"],
        parallel_group=str(row["parallel_group"] or "") if "parallel_group" in keys else "",
        join_policy=str(row["join_policy"] or "all") if "join_policy" in keys else "all",
    )


# ── Task CRUD ──

def create_task(
    phase_id: str,
    story_id: str,
    title: str,
    sequence: int = 1,
    assignee: str = "",
    role_key: str = "",
) -> FlowTask:
    """建 Task。**有负责人 ⇒ ``assigned``**（四态：有主未开工 != ``open`` 无主）。

    052（0.4.0 · #246/#283）：项目 ``task_key_mode=auto``（默认）时在同一事务里从
    ``project_task_seq`` 取号并落 ``task_key``；``off`` 时只不发号（不建 sequence 行），
    仍照常建 Task。取号与 INSERT 同事务 ⇒ 失败不消耗号。

    0.6.0 · #407 M2：``role_key`` 缺省落 ``handler``（= 0.5.4 的「经办人」）。老库缺列 ⇒
    不写这一列（列自愈由 ``ensure_schema`` 负责），不炸「no such column」。
    """
    import uuid

    from shepherd.flow import task_keys as task_key_store

    task_id = f"task-{uuid.uuid4().hex[:8]}"
    status = "assigned" if str(assignee or "").strip() else "open"
    conn = _connect()
    try:
        ensure_task_key_columns(conn)
        issue_row = conn.execute(
            "SELECT project_id FROM issues WHERE id = ?", (story_id,)
        ).fetchone()
        project_id = str(issue_row["project_id"] or "") if issue_row is not None else ""
        task_key = (
            task_key_store.allocate_task_key(conn, project_id).strip() if project_id else ""
        )
        insert_columns = [
            "id",
            "phase_id",
            "issue_id",
            "title",
            "sequence",
            "assignee",
            "status",
            "task_key",
            "project_id",
        ]
        insert_values: list[str | int | None] = [
            task_id,
            phase_id,
            story_id,
            title,
            sequence,
            assignee,
            status,
            task_key or None,
            project_id,
        ]
        if "role_key" in _table_columns(conn, "flow_tasks"):
            insert_columns.append("role_key")
            insert_values.append(str(role_key or "").strip() or WORKFLOW_DEFAULT_TASK_ROLE_KEY)
        conn.execute(
            f"INSERT INTO flow_tasks ({', '.join(insert_columns)})"
            f" VALUES ({', '.join('?' for _ in insert_values)})",
            tuple(insert_values),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    row = conn.execute("SELECT * FROM flow_tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    return _row_to_task(row)


def ensure_task_key_columns(conn: sqlite3.Connection) -> None:
    """老库自愈：``flow_tasks.task_key / project_id`` + ``project_task_seq`` + 唯一索引。

    只在**表已存在**时补列（新库由 ``ensure_schema`` 的 ALTER 路径建出同一列序）。
    幂等：列已在即空操作。
    """
    columns = _table_columns(conn, "flow_tasks")
    if columns:
        if "task_key" not in columns:
            conn.execute("ALTER TABLE flow_tasks ADD COLUMN task_key TEXT")
        if "project_id" not in columns:
            conn.execute("ALTER TABLE flow_tasks ADD COLUMN project_id TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS project_task_seq ("
        " project_id TEXT PRIMARY KEY, next_value INTEGER NOT NULL DEFAULT 1)"
    )
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ft_task_key"
            " ON flow_tasks(project_id, task_key) WHERE task_key IS NOT NULL"
        )
    except sqlite3.Error:
        pass


def get_task(task_id: str) -> FlowTask:
    conn = _connect()
    row = conn.execute("SELECT * FROM flow_tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    return _row_to_task(row)


def _normalize_task_work_status(status: object) -> str:
    """归一 Task 工作态入参（旧 ``done`` ⇒ ``resolved``）；不在四态 ⇒ 空串。"""
    norm = str(status or "").strip().lower()
    if norm == "done":
        norm = "resolved"
    return norm if norm in TASK_WORK_STATES else ""


def _apply_task_status_on(conn: sqlite3.Connection, task_id: str, norm: str) -> int:
    """在调用方连接上写 Task 工作态（**不提交**）；返回受影响行数。"""
    if norm == "resolved":
        cur = conn.execute(
            "UPDATE flow_tasks SET status = 'resolved',"
            " completed_at = datetime('now', 'localtime'),"
            " revision = revision + 1 WHERE id = ?",
            (task_id,),
        )
    elif norm == "in_progress":
        cur = conn.execute(
            "UPDATE flow_tasks SET status = 'in_progress',"
            " revision = revision + 1"
            " WHERE id = ? AND status IN ('open', 'assigned')",
            (task_id,),
        )
    elif norm == "assigned":
        cur = conn.execute(
            "UPDATE flow_tasks SET status = 'assigned', revision = revision + 1"
            " WHERE id = ? AND status = 'open'",
            (task_id,),
        )
    else:  # open
        cur = conn.execute(
            "UPDATE flow_tasks SET status = 'open', completed_at = NULL,"
            " revision = revision + 1 WHERE id = ?",
            (task_id,),
        )
    return int(cur.rowcount or 0)


def update_task_status(task_id: str, status: str) -> None:
    """更新 Task 状态（036 阶段 4 四态：``open`` / ``assigned`` / ``in_progress`` / ``resolved``）。

    🔴 **不再写 ``done``**：``done`` 是历史值（迁移后叫 ``legacy_done``，只读保留）。
    「执行完成」的正名是 ``resolved`` —— 它与 Issue 的「最终完成确认」是两次判定，
    Task 上没有独立验收层。旧调用方传 ``done`` 时**按执行完成**处理（写 ``resolved``），
    不保留第二套 ``done`` 写入路径。

    ``open`` 清 ``completed_at``（返工 / 撤回）；其余状态不伪造完成时间。
    """
    norm = _normalize_task_work_status(status)
    if not norm:
        return
    conn = _connect()
    try:
        _apply_task_status_on(conn, task_id, norm)
        conn.commit()
    finally:
        conn.close()


def get_phase_tasks(phase_id: str) -> list[FlowTask]:
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM flow_tasks WHERE phase_id = ? ORDER BY sequence", (phase_id,)
    ).fetchall()
    conn.close()
    return [_row_to_task(r) for r in rows]


def _row_to_task(row: sqlite3.Row) -> FlowTask:
    keys = row.keys()
    return FlowTask(
        id=row["id"], phase_id=row["phase_id"], story_id=row["issue_id"],
        title=row["title"], sequence=row["sequence"], status=row["status"],
        assignee=row["assignee"],
        task_key=str(row["task_key"] or "") if "task_key" in keys else "",
        role_key=(
            str(row["role_key"] or "") if "role_key" in keys and row["role_key"] else "handler"
        ),
    )


# ── Phase validation helpers ──

def check_phase_done(phase_id: str) -> tuple[bool, list[str]]:
    """Check if all tasks in a phase are done（完成态含 resolved / legacy_done / done）。"""
    conn = _connect()
    rows = conn.execute(
        "SELECT id, status FROM flow_tasks WHERE phase_id = ?", (phase_id,)
    ).fetchall()
    conn.close()
    if not rows:
        return False, ["(no tasks in phase)"]
    missing = [row["id"] for row in rows if row["status"] not in TASK_COMPLETE_STATUSES]
    return len(missing) == 0, missing


def check_phase_has_progress_logs(phase_id: str) -> tuple[bool, list[str]]:
    """Check if all tasks in a phase have progress logs."""
    conn = _connect()
    task_rows = conn.execute(
        "SELECT id FROM flow_tasks WHERE phase_id = ?", (phase_id,)
    ).fetchall()
    missing = []
    for t in task_rows:
        cnt = conn.execute(
            "SELECT COUNT(*) as cnt FROM flow_progress_log WHERE task_id = ?", (t["id"],)
        ).fetchone()["cnt"]
        if cnt == 0:
            missing.append(t["id"])
    conn.close()
    return len(missing) == 0, missing


def check_story_complete(story_id: str) -> tuple[bool, str, list[str]]:
    """L3 gate: can the story be completed?

    🔴 **薄封装**：判定与取数都在 :func:`shepherd.flow.gate.release_gate`，
    这里只做「老口径 + 老返回形状」的映射 —— 签名与返回值**逐字兼容**：

    - ``(True, "All phases and tasks done", [])``
    - ``(False, "N phase(s) not done", ["Phase 'x' — open", ...])``
    - ``(False, "N task(s) not done", ["Task 'y' — done", ...])``

    只看「阶段 / 任务是否完成」两项（显式 ``checks=`` ⇒ 不受 ``gate_policy``
    门控）。它们是**硬门**，与门禁开关无关 —— 单独使用内核的实例照旧拦住未完成的
    Story。其余八项 blocker 只在门禁启用后由 :func:`release_gate` 默认口径求值。
    """
    from shepherd.flow import gate as _gate

    result = _gate.release_gate(
        story_id,
        _gate.ACTION_COMPLETE,
        checks=(_gate.B_UNFINISHED_PHASE, _gate.B_UNFINISHED_TASK),
    )
    if result.ok:
        return True, "All phases and tasks done", []
    for blocker in result.blockers:
        if blocker.code in (_gate.B_UNFINISHED_PHASE, _gate.B_UNFINISHED_TASK):
            return False, blocker.detail, list(blocker.items)
    # 显式 checks 只可能产出上面两项；留一条兜底（形状不变）
    return False, "gate blocked", [item for b in result.blockers for item in b.items]


#: 阶段图拒绝（非法边 / 成环 / 阶段不存在）—— 命令层按 ``code`` 转业务错误码。
FlowPhaseGraphError = phase_graph.FlowPhaseGraphError


def refresh_phase_statuses(story_id: str) -> None:
    """按阶段图推导并落库阶段状态（036 · 阶段 3）。

    ⚠️ B 类审批保护 · Class-B approval guard:
      ``awaiting_approval`` 的阶段**必须原样保留** —— 它在等人类决策（小时/天级），
      不是「任务做完就该推进」。若在此被刷成 done/in_progress，
      审批闸门会被绕过、下游阶段会被提前解锁（B 类审批的持久态就此丢失）。

    🔴 依赖驱动，不再只按 ``i+1`` 解锁（规则在 :mod:`shepherd.flow.phase_graph`）：
      - 有 ``depends_on`` 边 ⇒ 入边全部完成才解锁（并行阶段可同时解锁，
        汇合阶段等齐所有入边）；
      - **没有**边（老库 / 模板没声明依赖）⇒ 逐字沿用 ``sequence`` 顺序行为，
        不会因为新表为空而全部解锁或全部卡死。
    """
    conn = _connect()
    try:
        phase_graph.sync_phase_statuses(conn, story_id)
        conn.commit()
    finally:
        conn.close()


def refresh_phase_statuses_on(conn: sqlite3.Connection, story_id: str) -> list[dict]:
    """同一事务内可用版本（调用方负责 commit）。返回实际变更的阶段清单。"""
    return phase_graph.sync_phase_statuses(conn, story_id)


def record_phase_edge(
    issue_id: str,
    from_phase_id: str,
    to_phase_id: str,
    *,
    edge_kind: str = phase_graph.EDGE_DEPENDS_ON,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """写一条阶段边（自备连接/事务）。``depends_on`` 成环抛 :class:`FlowPhaseGraphError`。"""
    conn = _connect()
    try:
        edge = phase_graph.record_edge(
            conn,
            issue_id,
            from_phase_id,
            to_phase_id,
            edge_kind=edge_kind,
            now_ms=now_ms,
        )
        conn.commit()
        return edge
    finally:
        conn.close()


def get_phase_edges(issue_id: str, *, edge_kind: str | None = None) -> list[dict[str, Any]]:
    """Issue 的阶段边（按写入顺序升序）。"""
    conn = _connect()
    try:
        kinds = (edge_kind,) if edge_kind else None
        return phase_graph.list_edges(conn, issue_id, kinds=kinds)
    finally:
        conn.close()


def apply_phase_rework(
    issue_id: str,
    targets: list[str],
    *,
    source_phase_id: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """返工入口：重开目标任务 + 下游重新阻塞，**不改 Issue 状态**。"""
    conn = _connect()
    try:
        result = phase_graph.apply_rework(
            conn,
            issue_id,
            targets,
            source_phase_id=source_phase_id,
            now_ms=now_ms,
        )
        conn.commit()
        return result
    finally:
        conn.close()


# ── Progress logging ──

def write_progress_log(
    story_id: str,
    task_id: str,
    status: str,
    summary: str = "",
    completed_items: list = None,
    current_item: str = "",
    blockers: list = None,
    artifacts: list = None,
    estimated_remaining_minutes: int = 0,
    actor_uid: str = "",
    actor_kind: str = "",
    actor_owner_uid: str = "",
) -> ProgressReport:
    """Write a progress report entry. Returns the created ProgressReport.

    0.4.2 · #311：``status='done'`` 且该 Task 此前不是完成态时，走
    ``flow.commands.record_task_resolved`` 收口 —— 写 ``resolved`` + ``task.resolved``
    领域事件 + 与验收路径同一个 ``_maybe_auto_resolve_issue``（Issue ``in_progress``
    + 项目开关 ON + ``require_resolution_ready()`` 通过 ⇒ 系统 actor 收口
    ``in_progress -> resolved``）。
    """
    import uuid, hashlib
    
    ensure_schema()
    conn = _connect()
    
    idem_input = f"{task_id}:{status}:{summary}"
    idem_hash = hashlib.sha256(idem_input.encode()).hexdigest()[:16]
    
    existing = conn.execute(
        "SELECT * FROM flow_progress_log WHERE idempotency_hash = ? AND created_at > datetime('now', '-60 seconds')",
        (idem_hash,)
    ).fetchone()
    
    if existing:
        report = ProgressReport(
            report_id=existing["report_id"],
            story_id=existing["issue_id"],
            task_id=existing["task_id"],
            status=existing["status"],
            progress_pct=existing["progress_pct"],
            summary=existing["summary"],
            blockers=existing["blockers"],
            estimated_remaining_minutes=existing["estimated_remaining_minutes"] or 0,
            idempotency_hash=idem_hash,
            created_at=existing["created_at"],
            checkpoint_status="idempotent_merge",
        )
        conn.close()
        return report
    
    report_id = f"rpt-{uuid.uuid4().hex[:8]}"
    blockers_json = json.dumps(blockers or [])

    # 0.4.2 · #311：抓写入前的 Task 状态（判定「一次真正的完成转换」，防重复发事件）。
    prev_row = conn.execute(
        "SELECT * FROM flow_tasks WHERE id = ?", (task_id,)
    ).fetchone()
    previous_status = (
        str(prev_row["status"] or "").strip().lower() if prev_row is not None else ""
    )
    previous_revision = (
        int(prev_row["revision"] or 0)
        if prev_row is not None and "revision" in prev_row.keys()
        else 0
    )
    
    conn.execute(
        """INSERT INTO flow_progress_log 
           (report_id, issue_id, task_id, status, summary, blockers, estimated_remaining_minutes, idempotency_hash)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (report_id, story_id, task_id, status, summary, blockers_json, estimated_remaining_minutes, idem_hash),
    )
    conn.commit()

    # Update task status to match progress status
    norm_status = _normalize_task_work_status(status)
    completed = (
        norm_status == "resolved"
        and prev_row is not None
        and previous_status not in TASK_COMPLETE_STATUSES
        and previous_status not in TASK_TERMINAL_STATUSES
    )
    auto_resolved = False
    auto_skipped = ""
    if completed:
        # 0.4.2 · #311：progress 完成 Task 与验收路径对齐 —— 写 resolved +
        # ``task.resolved`` 事件 + 同一个 ``_maybe_auto_resolve_issue`` 收口，
        # 三件事在同一事务里（``_transaction`` 在传入连接上提交 / 回滚）。
        try:
            from . import commands as _flow_commands

            completion = _flow_commands.record_task_resolved(
                conn,
                issue_id=story_id,
                task_id=task_id,
                previous_status=previous_status,
                previous_revision=previous_revision,
                report_id=report_id,
                summary=summary,
                actor_uid=actor_uid,
                actor_kind=actor_kind,
                # #398：``acting_as=owner`` 时事件列 ``on_behalf`` 记责任主体。
                actor_owner_uid=actor_owner_uid,
            )
            auto_resolved = bool(completion.get("auto_resolved"))
            auto_skipped = str(completion.get("auto_resolve_skipped") or "")
        except Exception as exc:  # noqa: BLE001 - 进度已落库，收口副作用失败不让汇报失败
            logger.warning(
                "progress completion side effects failed (task=%s): %s", task_id, exc
            )
            update_task_status(task_id, status)
    else:
        update_task_status(task_id, status)

    report = ProgressReport(
        report_id=report_id,
        story_id=story_id,
        task_id=task_id,
        status=status,
        progress_pct=0,
        summary=summary,
        blockers=blockers_json,
        estimated_remaining_minutes=estimated_remaining_minutes,
        idempotency_hash=idem_hash,
        created_at="",
        checkpoint_status="ok",
        auto_resolved=auto_resolved,
        auto_resolve_skipped=auto_skipped,
    )
    conn.close()
    return report


# ── Progress log 读取（Story 载体的「既往结论」来源）─────────────

def recent_progress_logs(story_id: str, limit: int = 5) -> list[dict]:
    """读取 Story 最近的进度日志（按时间倒序 → 返回按时间正序）。

    用途：定时任务以 Story 为载体时，智能体介入需要读回「前因与既往结论」
    （docs/design/scheduling.md §2.3 第 2 条）。返回原始列的子集，避免全表结构泄漏。
    """
    ensure_schema()
    conn = _connect()
    rows = conn.execute(
        """SELECT report_id, task_id, status, summary, blockers, created_at
           FROM flow_progress_log WHERE issue_id = ?
           ORDER BY created_at DESC, rowid DESC LIMIT ?""",
        (story_id, int(limit)),
    ).fetchall()
    conn.close()
    return [dict(r) for r in reversed(rows)]


def current_phase(story_id: str) -> Optional[FlowPhase]:
    """Story 的「当前阶段」= 第一个未完成（status != 'done'）的阶段。

    找不到（无阶段 / 全部完成）→ None。定时任务据此告知智能体「当前处于哪个阶段」
    （§2.3 第 1 条），而不是让它每次重新推断。
    """
    for phase in get_story_phases(story_id):
        if phase.status != "done":
            return phase
    return None


# ── Story deletion · 删除 Story ──

class StoryDeleteRefused(RuntimeError):
    """删除被拒（有交付证据 ⇒ 不能物理删除，否则证据一起没了）。

    ``code`` 是稳定枚举（调用方按 code 分支），``hint`` 是人可读的下一步建议。
    """

    def __init__(self, code: str, message: str, *, hint: str = "") -> None:
        self.code = code
        self.hint = hint or ""
        super().__init__(f"{code}: {message}" + (f" — {hint}" if hint else ""))


def story_has_delivery(story_id: str) -> bool:
    """这条 Story 有没有**未被顶替的交付证据**（有 ⇒ 只能归档，不能物理删除）。"""
    conn = _connect()
    try:
        return _story_has_delivery(conn, story_id)
    finally:
        conn.close()


def _story_has_delivery(conn: sqlite3.Connection, story_id: str) -> bool:
    from . import _sqlite_guard as _guard

    if not _guard.has_table(conn, "delivery_manifests"):
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM delivery_manifests d JOIN flow_tasks t ON t.id = d.task_id "
            "WHERE t.issue_id = ? AND d.state != 'superseded' LIMIT 1",
            (story_id,),
        ).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001 - 判不出来按「没有」处理（老库没有交付表）
        return False


def _soft_delete_supported(conn: sqlite3.Connection) -> bool:
    from . import _sqlite_guard as _guard

    return "deleted_at_ms" in _guard.table_columns(conn, "issues")


def _gate_token_usable(
    conn: sqlite3.Connection, token: str, story_id: str, action: str, *, now_ms: int
) -> bool:
    """这只 token 能不能用于本次推进（未消费、未过期、同 Story 同 action）。"""
    if not token:
        return False
    try:
        from . import _sqlite_guard as _guard

        if not _guard.has_table(conn, "gate_tokens"):
            return False
        row = conn.execute(
            "SELECT 1 FROM gate_tokens WHERE token = ? AND issue_id = ? AND action = ? "
            "AND consumed_at_ms IS NULL AND expires_at_ms > ?",
            (token, story_id, action, int(now_ms)),
        ).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001
        return False


def _alive_filter(conn: sqlite3.Connection, alias: str = "") -> str:
    """软删过滤片段（``"AND <alias>deleted_at_ms IS NULL"``；列未装 ⇒ ``""``）。

    软删只在**已开闸项目**上发生（``delete_issue``），所以未装 026 的库/未开闸的项目
    读出来的结果与改动前完全一致。
    """
    return f" AND {alias}deleted_at_ms IS NULL" if _soft_delete_supported(conn) else ""


def delete_issue(story_id: str) -> bool:
    """删除 Story · Delete a Story（**已开闸项目走软删**）。

    判据（顺序即优先级）:

    1. Story 不存在 / 已软删 ⇒ ``False``（幂等）
    2. **项目已开闸** ⇒ 软删：写 ``deleted_at_ms`` + ``status='deleted'``，关联行全部保留
       （审计要读得回；对读方等同「不存在」，见 :func:`get_issue_opt` / :func:`list_issues`）
    3. **有交付证据**（未被顶替的 ``delivery_manifests``）⇒ 抛
       :class:`StoryDeleteRefused`（``task_has_delivery``）—— **物理**删除会把证据一起
       抹掉；023 的触发器已兜底，这里补**应用层提示**（``hint`` 直接告诉调用方改用归档）
    4. 未开闸项目 ⇒ 老行为（物理删除 + 关联清理），一行不变

    🔴 顺序说明：软删**不删行**，证据仍在 ⇒ 有交付记录也允许软删（第 2 项先于第 3 项）。
    「禁止删除」针对的是**物理删除**，不是「禁止从列表里拿掉」。

    Returns:
        True if a row was deleted (or soft-deleted), False if not found.

    Raises:
        StoryDeleteRefused: 有交付证据且只能物理删除（未开闸项目）
    """
    sid = str(story_id or "").strip()
    if not sid:
        return False
    conn = _connect()
    try:
        from . import _sqlite_guard as _guard

        has_soft = "deleted_at_ms" in _guard.table_columns(conn, "issues")
        row = conn.execute("SELECT id, status FROM issues WHERE id = ?", (sid,)).fetchone()
        if row is None:
            return False
        if has_soft:
            gone = conn.execute(
                "SELECT deleted_at_ms FROM issues WHERE id = ?", (sid,)
            ).fetchone()
            if gone is not None and gone[0]:
                return False

        gated = False
        if has_soft:
            from shepherd.flow import gate as _gate

            # 项目归属按**唯一真相**（issues.project_id，经 gate 的同一口径）
            project_id = _gate.story_project_id(sid, conn=conn)
            gated = _gate.policy_enabled(project_id, conn=conn)
        if gated:
            conn.execute(
                "UPDATE issues SET deleted_at_ms = ?, status = 'deleted', "
                "updated_at = datetime('now', 'localtime') WHERE id = ?",
                (_now_ms(), sid),
            )
            conn.commit()
            return True

        if _story_has_delivery(conn, sid):
            raise StoryDeleteRefused(
                "task_has_delivery",
                "该 Story 已有交付记录，物理删除会连证据一起抹掉",
                hint="改用归档（story_archive / POST /v1/stories/{id}/archive）",
            )
        conn.execute("DELETE FROM flow_progress_log WHERE issue_id = ?", (sid,))
        if _guard.has_table(conn, "flow_bugs"):
            conn.execute("DELETE FROM flow_bugs WHERE issue_id = ?", (sid,))
        conn.execute("DELETE FROM flow_tasks WHERE issue_id = ?", (sid,))
        conn.execute("DELETE FROM flow_phases WHERE issue_id = ?", (sid,))
        conn.execute("DELETE FROM issues WHERE id = ?", (sid,))
        conn.execute("DELETE FROM issue_approvals WHERE issue_id = ?", (sid,))
        # B 类审批对象随 Story 一起清（FK CASCADE 兜底，这里显式删以防 PRAGMA 未生效）
        conn.execute("DELETE FROM issue_phase_approvals WHERE issue_id = ?", (sid,))
        conn.commit()
        return True
    finally:
        conn.close()


# ── Approval CRUD · 审批挂起 ──

def create_approval(story_id: str, action: str, chat_id: str = "",
                    agent_profile: str = "") -> StoryApproval:
    """Create a pending approval record for a destructive story action."""
    import uuid
    approval_id = f"apv-{uuid.uuid4().hex[:8]}"
    conn = _connect()
    conn.execute(
        "INSERT INTO issue_approvals (approval_id, issue_id, action, chat_id, agent_profile) "
        "VALUES (?, ?, ?, ?, ?)",
        (approval_id, story_id, action, chat_id, agent_profile),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM issue_approvals WHERE approval_id = ?", (approval_id,)
    ).fetchone()
    conn.close()
    return _row_to_approval(row)


def get_approval(approval_id: str) -> StoryApproval | None:
    """Get approval by ID. Returns None if not found."""
    conn = _connect()
    row = conn.execute(
        "SELECT * FROM issue_approvals WHERE approval_id = ?", (approval_id,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    return _row_to_approval(row)


def update_approval_status(approval_id: str, status: str) -> None:
    """Update approval status (approved / rejected)."""
    conn = _connect()
    conn.execute(
        "UPDATE issue_approvals SET status = ? WHERE approval_id = ?",
        (status, approval_id),
    )
    conn.commit()
    conn.close()


def _row_to_approval(row: sqlite3.Row) -> StoryApproval:
    return StoryApproval(
        approval_id=row["approval_id"],
        story_id=row["issue_id"],
        action=row["action"],
        chat_id=row["chat_id"] if "chat_id" in row.keys() else "",
        agent_profile=row["agent_profile"] if "agent_profile" in row.keys() else "",
        created_at=row["created_at"],
        status=row["status"],
    )


# ── 036 · 阶段 4：联调 Gate 结论（db 层薄封装；判定逻辑在 gate_results）─────
#:
#: 为什么这层存在：``flow/commands.py``（命令服务）与工具层都需要「自备连接 /
#: 自备事务」的入口，而 ``api`` 读面要的是「复用只读连接」。两边都只需要一层
#: 转发，不在这里重写任何判定。

def record_gate_decision(
    issue_id: str,
    *,
    binding_id: int,
    gate_key: str,
    decision: str,
    decided_by: str = "",
    gate_kind: str = "integration_acceptance",
    phase_id: str = "",
    reason: str = "",
    evidence: dict[str, Any] | None = None,
    rework_targets: list[str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """追加一条 Gate 结论（自备连接 / 事务）。``rework`` 同时落地返工。

    Raises:
        gate_results.GateDecisionError: 参数非法 / 缺返工目标 / 没有结论表。
        FlowPhaseGraphError: 返工目标不存在。
    """
    from . import gate_results

    conn = _connect()
    try:
        binding = gate_results.get_binding(conn, issue_id, int(binding_id))
        item = gate_results.record_decision(
            conn,
            issue_id=issue_id,
            binding_id=int(binding_id),
            gate_key=gate_key,
            decision=decision,
            decided_by=decided_by,
            gate_kind=gate_kind,
            phase_id=phase_id,
            reason=reason,
            evidence=evidence,
            rework_targets=rework_targets,
            now_ms=now_ms,
        )
        applicable: dict[str, Any] = {}
        if item["decision"] == gate_results.DECISION_REWORK:
            applicable = phase_graph.apply_rework(
                conn,
                issue_id,
                item["rework_targets"],
                source_phase_id=item["phase_id"],
                now_ms=item["created_at_ms"],
            )
        conn.commit()
        item["rework"] = applicable
        item["binding_flow"] = binding["flow"]
        return item
    finally:
        conn.close()


def list_gate_decisions(issue_id: str) -> list[dict[str, Any]]:
    """Issue 的全部 Gate 结论（写入顺序升序，历史不覆盖）。"""
    from . import gate_results

    conn = _connect()
    try:
        return gate_results.list_decisions(conn, issue_id)
    finally:
        conn.close()


def get_gate_summary(issue_id: str) -> dict[str, Any]:
    """Gate 全景（声明 + 最新结论 + 缺结论 / 未通过）。读面与守卫同一口径。"""
    from . import gate_results

    conn = _connect()
    try:
        return gate_results.required_gates(conn, issue_id)
    finally:
        conn.close()


def get_resolution_projection(issue_id: str) -> dict[str, Any]:
    """``resolved`` 就绪度（读模型用，不抛异常）。"""
    from . import gate_results

    conn = _connect()
    try:
        return gate_results.resolution_projection(conn, issue_id)
    finally:
        conn.close()


# ── 兼容别名（deprecated，下个大版本删）────────────────────────────────
FlowStory = Issue
create_story = create_issue
get_story = get_issue
get_story_opt = get_issue_opt
list_stories = list_issues
delete_story = delete_issue
find_story_by_trigger = find_issue_by_trigger
_row_to_story = _row_to_issue
