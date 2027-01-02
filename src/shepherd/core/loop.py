"""Agent core loop — builds messages, calls the LLM with tools, returns the response.

Supports optional audit logging via AuditLogger (injected through ToolRegistry).

Design: docs/design/tool-system.md
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from ..context.builder import AgentContext
from ..context.compressor import (
    ActionLedgerEntry,
    CompressionResult,
    _is_tool_result_msg,
    build_in_turn_action_ledger,
    make_ledger_batch_result,
    render_action_ledger,
    split_message_turns,
    tail_token_budget,
    tail_turn_count,
)
from ..skills.loader import SkillLoader
from ..skills.injector import inject_skills
from ..tools.registry import ToolRegistry
from ..tools import (
    read_file, write_file, terminal, process, web_search, send_message,
    patch_tool, todo_tool, search_files_tool, list_dir_tool, git_tool, write_signal,
    STORY_TOOL_DEF,
    STORY_FLOW_TOOL_DEF,
    STORY_DELETE_TOOL_DEF,
    STORY_APPROVAL_TOOL_DEF,
    STORY_ARCHIVE_TOOL_DEF,
    LIST_FLUTE_AGENTS_TOOL_DEF,
    DECLARE_CLOSURE_TOOL_DEF,
    CRON_TOOL_DEF,
    SUBAGENT_TOOL_DEF,
    PROJECT_CREATE_TOOL_DEF,
    PROJECT_LIST_TOOL_DEF,
    SKILL_TOOL_DEF,
)
# 动作级策略（工具 × 动作）—— 装配处跑一次防漂移守卫，见 `_build_registry` 尾部。
# Per-action tool policy; the drift guard runs once at registry assembly (see
# the tail of `_build_registry`).
from ..tools import tool_policy
from ..tools.db_query import db_query_tool
# workspace: 工作面工具（单工具七动作 —— write / promote / discard / defer /
#   check / duplicates / sweep）。落点与临时区生命周期见
#   docs/design/workspace-scratch-lifecycle.md：知识默认进 knowledge/inbox，
#   scratch / handoff 有 TTL，任务完成前必须逐项处置（闸门在 issue_flow 与 kanban）。
from ..workspace.tool import workspace as WORKSPACE_TOOL
# knowledge: 项目知识库**只读**入口（单工具两动作 —— view / search）。在此之前
#   knowledge/search.py 只有 rollout.py 一个调用点：库建好了，运行中的智能体却
#   没有工具能读它。这里只读：不建库、不写库、不碰 project_kb 绑定。
# knowledge: the read-only entry to a project's knowledge base (one tool, two
#   actions — view / search). Before this, knowledge/search.py had exactly one
#   caller (rollout.py): the KB existed but a running agent had no way to read it.
from ..knowledge.tool import knowledge as KNOWLEDGE_TOOL
from ..config_loader import (
    DEFAULT_CLOSEOUT_TURNS,
    DEFAULT_LENGTH_CONTINUATION_MAX,
    DEFAULT_MAX_PARALLEL_TOOL_CALLS,
    DEFAULT_MAX_TURNS,
    DEFAULT_TOOL_RESULT_MAX_CHARS,
    MAX_PARALLEL_TOOL_CALLS_MAX,
    TOOL_RESULT_MAX_CHARS_MIN,
)
from .tool_loop_guard import ToolLoopGuard, canonical_args
from .tool_scheduler import (
    STAGE_POST_HOOK,
    STAGE_PRE_HOOK,
    RegistryOrderFence,
    ToolCallSequencer,
    plan_tool_groups,
)
from .hooks import HookRunner
from ..context.comparator import FRAMEWORK_INJECTION_PREFIX
from ..locales import LocaleManager
from .llm import FINISH_LENGTH, LLM
from ..security.self_guard import set_session_id as _set_guard_session_id
from ..gateway.status import APPROVAL_TOOLS, get_reporter
# 群 → 项目绑定（网关语境工具：chat_id / 发言人由网关注入，缺上下文即拒绝）
# Group → project binding: a gateway-context tool (chat_id / caller are injected;
# without that context the tool denies).
from ..gateway.tools.project_admin import BIND_PROJECT_TOOL_DEF


#: story → issue 工具别名（模型可见的过渡名；旧名仍可执行）·
#: Model-visible aliases after the story → issue rename. The old names keep
#: working as execution aliases, so existing prompts/scripts don't break.
_ISSUE_TOOL_ALIASES = (
    ("STORY_TOOL_DEF", "issue"),
    ("STORY_FLOW_TOOL_DEF", "issue_flow"),
    ("STORY_APPROVAL_TOOL_DEF", "issue_approval"),
    ("STORY_DELETE_TOOL_DEF", "issue_delete"),
    ("STORY_ARCHIVE_TOOL_DEF", "issue_archive"),
)


def _as_alias(tool: dict[str, Any], alias: str, policy: dict[str, Any] | None) -> dict[str, Any]:
    """复制一份工具定义，改成新名字并标记为别名（策略与规范名同源）."""
    out = dict(tool)
    out["name"] = alias
    out["alias_of"] = str(tool.get("name") or "")
    if policy is not None:
        out["policy"] = policy
    else:
        out.pop("policy", None)
    out["description"] = (
        f"{tool.get('description', '')}\n\n"
        f"（{alias} 是 {tool.get('name')} 的新名字，参数与行为完全一致；"
        f"{tool.get('name')} 仍可用作兼容别名。）"
    ).strip()
    return out


def _build_registry() -> ToolRegistry:
    """构建并注册所有内置工具 · Build a ToolRegistry with all built-in tools."""
    registry = ToolRegistry()
    registry.register(read_file)
    registry.register(write_file)
    registry.register(terminal)
    # process: 后台任务监督 —— `terminal(background=True)` 的句柄入口。
    # 边界（并发数 / 输出上限 / 句柄 TTL / wait 上限）全部登记在 tool_limits.py。
    registry.register(process)
    registry.register(web_search)
    registry.register(send_message)
    registry.register(patch_tool)
    registry.register(todo_tool)
    registry.register(search_files_tool)
    # list_dir: 只读目录清单（单动作 · 设计 docs/design/terminal-alternatives.md §4.1）。
    #   替代 terminal 里的 ls / ls -la / find：无命令文本 ⇒ 不走 SelfGuard 命令闸门，
    #   无写动作 ⇒ 不新增审批档；边界（limit / depth / 输出字节 / 遍历上限 / 时间预算）
    #   全部登记在 tool_limits.py。
    # list_dir: read-only directory listing (single action, replaces ls/find in
    #   terminal). No command text ⇒ never enters the SelfGuard command gate; no
    #   write action ⇒ no new approval tier; bounds live in tool_limits.py.
    registry.register(list_dir_tool)
    # git: 只读 git 检查（六动作 · 设计 docs/design/terminal-alternatives.md §4.3）。
    #   替代 terminal 里的 git status / log / diff / show / rev-parse / branch：无命令文本
    #   ⇒ 不走 SelfGuard 命令闸门；**写动作一律不进** —— 写路径仍只走 terminal（SelfGuard 的
    #   git 三层判据一字不改）。固定 argv 前缀关掉仓库自带的执行钩子（fsmonitor / 外部 diff）。
    # git: read-only git inspection (six actions, replaces git status/log/diff/show/
    #   rev-parse/branch in terminal). No command text ⇒ never enters the SelfGuard
    #   command gate; write actions are not exposed (writes still go through terminal).
    registry.register(git_tool)
    registry.register(write_signal)
    registry.register(db_query_tool)
    # skill: 技能工具（单工具五动作 · §3.4 合并判据 1 —— 五动作全部非审批）。
    #   view / list      —— 读技能（无门禁）
    #   create / patch / archive —— 共享 L2 发布通道（工具内角色门禁：
    #                               standard 调用被拒且不落写）
    # skill: the skill tool (one tool, five actions — §3.4 merge on the
    # "same risk / no approval" criterion). Reads are ungated; publishing is
    # role-gated inside the tool (standard callers denied, no writes).
    registry.register(SKILL_TOOL_DEF)
    # workspace: 落点 + 临时区生命周期（单工具七动作 · §3.4 判据 4：同一对象、
    #   读动作与写动作分开声明 —— check/duplicates 是 read_only，其余 safe_write）。
    # workspace: landing zones + scratch lifecycle (one tool, seven actions; reads
    #   declared read_only, writes safe_write — per-action policy, not per tool).
    registry.register(WORKSPACE_TOOL)
    # knowledge: 同一个「项目知识库对象」的**读**侧（两动作 · §3.4 判据 4）。
    #   写侧在 workspace（knowledge 落点 = inbox），读侧在这里 —— 分开是因为
    #   风险不同：读永远放行，写要经过整理者；合并会让「读」被写的门禁连累。
    # The read side of the same project-KB object (two actions). The write side
    # lives in workspace (knowledge landing zone = inbox); splitting them keeps
    # reads ungated instead of inheriting the write side's gate.
    registry.register(KNOWLEDGE_TOOL)
    # ── Story tools ──
    # story: 需求工具（单工具六动作 · §3.4 判据 4 —— 同一对象、同风险、≤ 8 动作）
    #   create / list / view / bind / flow_bind / owner 六兄弟合并；旧名不外露。
    # story_flow: 需求流程推进（单工具四动作 —— 「推动需求前进」与「需求本身」
    #   是两个概念（判据 5），且 9 个非审批动作 > 8（判据 4 上限）⇒ 分两个工具）。
    # story: the story tool (one tool, six actions — create / list / view / bind /
    #   flow_bind / owner). story_flow: lifecycle driving (start / progress /
    #   advance / complete). Old per-verb names are not exposed to the model.
    registry.register(STORY_TOOL_DEF)
    registry.register(STORY_FLOW_TOOL_DEF)
    registry.register(STORY_DELETE_TOOL_DEF)
    # story_approval: B 类审批（人类决策）通道 —— 登记 pending + 阶段 awaiting_approval
    # 后**立即返回、不阻塞**（与 A 类 story_delete/cron 的 600s 同步挂起是两个机制）。
    # Class-B approval channel (human decisions): register and return, never block.
    registry.register(STORY_APPROVAL_TOOL_DEF)
    registry.register(STORY_ARCHIVE_TOOL_DEF)
    # Issue 新名（过渡期同时暴露；story_* 旧名继续可执行，见 tool_policy.TOOL_ALIASES）
    _alias_bases = {
        "STORY_TOOL_DEF": STORY_TOOL_DEF,
        "STORY_FLOW_TOOL_DEF": STORY_FLOW_TOOL_DEF,
        "STORY_APPROVAL_TOOL_DEF": STORY_APPROVAL_TOOL_DEF,
        "STORY_DELETE_TOOL_DEF": STORY_DELETE_TOOL_DEF,
        "STORY_ARCHIVE_TOOL_DEF": STORY_ARCHIVE_TOOL_DEF,
    }
    for base_name, alias in _ISSUE_TOOL_ALIASES:
        base = _alias_bases[base_name]
        decl = tool_policy.declare_alias(alias, str(base.get("name") or ""))
        registry.register(_as_alias(base, alias, decl))
    registry.register(LIST_FLUTE_AGENTS_TOOL_DEF)
    # declare_closure: 牧笛**收尾声明**通道（投递归属 · 设计 docs/design/flute-adapter.md）。
    # 模型只声明（deliver / answer），框架在回合边界写出一次；闭合型直发被本地拒绝。
    # Closure declaration channel — the model declares, the framework writes once at the
    # round boundary; direct-sending a closure type is refused locally.
    registry.register(DECLARE_CLOSURE_TOOL_DEF)
    # cron: 智能体侧周期任务通道 —— 所有 profile 主 agent 可见（登记自己的周期工作），
    # 六条边界在工具内强制（归属=调用者 / 上限 / 执行体白名单 / 投递目标 / 递归 / 表达式）。
    # Agent-side cron channel — visible to every main agent; the six boundaries are
    # enforced inside the tool (owner / caps / job-type whitelist / delivery target /
    # recursion / schedule validation).
    registry.register(CRON_TOOL_DEF)
    # subagent: 子智能体工具面（单工具五动作 · spawn / wait / result / cancel / list）。
    #   模型只选公共 route 名字（reviewer / researcher）；不接受 provider / model /
    #   permissions 覆盖（handler 没有这些参数 ⇒ registry 直接拒）。只建 run + 落
    #   run.prompt；执行由后续切片的 worker 承担，depth / 并发 / prompt 闸门在
    #   flow/agent_run_lifecycle.py::create_subagent_run 里（服务端校验，不是只靠
    #   工具面）。route 权限 / worker 工具收窄留给 worker 切片。
    # subagent: the LLM-facing subagent tool (one tool, five actions). Only public
    #   route names are accepted; no provider/model/permission overrides. It creates
    #   the run and records run.prompt; execution belongs to the worker slice.
    registry.register(SUBAGENT_TOOL_DEF)
    # project_create / project_list: 「项目」（业务范围的声明）双入口 ——
    # §13 裁定 2：**智能体可以建项目，但必须由人类授权**（P0 审批，工具内强制）
    # ⇒ 无审批通道时**即时拒绝**（不挂 TTL、不落库）；project_list 只读、无门禁。
    # Both project entries: creation is human-authorized (P0, enforced inside the
    # tool — no channel ⇒ immediate deny, nothing persisted); listing is read-only.
    registry.register(PROJECT_CREATE_TOOL_DEF)
    registry.register(PROJECT_LIST_TOOL_DEF)
    # bind_project: 群 → 项目绑定（自然语言触发；仅 owner / 白名单，工具内 fail-closed）。
    # 归属落在 runtime.db，不影响群聊消息处理主路径 —— 工具只在被调用时读写绑定表。
    # Group → project binding, triggered by plain-language requests; authorization
    # (owner / allowlist) is enforced inside the tool, fail-closed.
    registry.register(BIND_PROJECT_TOOL_DEF)
    # ── Audit logging (Tier 1-3) ──
    # 独立 audit.db，与 runtime.db（messages）物理分离；approval engine 保持 None
    # Independent audit.db, physically separate from runtime.db (messages);
    # approval engine stays None — audit only, no behavior change.
    try:
        from ..security.audit import create_audit_logger
        registry.set_audit_logger(create_audit_logger())
    except Exception as exc:  # pragma: no cover - audit must never block the loop
        print(
            f"[registry] ⚠️ audit logger init failed: {exc}",
            file=sys.stderr, flush=True,
        )
    # ── 防漂移守卫（声明 ↔ 注册表 · 两个方向都查）────────────────────────────
    # 🔴 为什么在**装配处**跑：动作级策略声明是**字面量**（写在各工具定义里），
    #    注册表是**代码注册**的 —— 两边漂移的失败方向是**静默**的（真工具被
    #    fail-closed 挡在门外，没人知道为什么）。守卫只在测试里跑等于没跑。
    #    这里**只报不抛**：一个漏声明的工具应当被拒，而不是让网关起不来。
    # Policy drift guard (declarations ↔ registry, both directions). Loud, never
    # fatal: a tool missing its declaration must be denied, not crash the gateway.
    tool_policy.report_drift(registry.tool_defs())
    return registry


def build_registry() -> ToolRegistry:
    """公共入口：构建带内置工具的注册表 · Public entry to the built-in registry.

    ``_build_registry`` 是循环内部的名字；执行内核（``core/kernel``）装配
    「工具白名单」时需要从**同一个真源**取全量工具，故给出这一层薄别名 ——
    避免内核自己去拼一份工具清单（那就会有两份真源，白名单收窄的对象会漂移）。
    """
    return _build_registry()


# ── 工具可见性（``capabilities.disabled_tools`` / ``enabled_tools`` / ``allowed_tools``）
#    Tool visibility ─────────────────────────────────────────────────────────────
# 🔴 为什么落在**装配处**：收窄工具面的正确形态是「让它做不了」，不是「叫它别做」。
#    在**默认注册表构建路径**上收窄一次 ⇒ ``get_schemas()`` 里根本不出现那些工具
#    （模型无从诱导），硬调也只拿到 unknown tool guidance —— 两个面同源。
#
#    与「汇总模式」的策略层（``registry.set_policy``）分工不同，别混：
#      · 策略层 = **单次 run 的临时态**（唤醒本体 → 只汇报），run 起点显式置位/清零
#      · 可见性 = **Profile 的结构性能力面**（这个职责定装哪些工具），进程内恒定
#
# 🔴 本段只留「旧白名单」的解析（DEPRECATED，写了仍生效）；三层判据见下面
#    :class:`ToolVisibility` / :func:`resolve_tool_visibility`。

_ALLOWLIST_UNRESTRICTED = None  # 语义哨兵：``None`` = 不限制


# ── 条件工具 · Conditional tools ────────────────────────────────────────────
# 有些工具**不是**「所有 Profile 的基座能力」，而是「某个职责的专属通道」：
# ``write_doc`` 只能写固定文档根目录（且只写 .md），属于策划类职责的落盘能力；
# 把它装进基座注册表会让**所有** Profile 的工具面凭空多一个写盘入口 ——
# 那正是可见性名单要治的病。⇒ 只在 Profile **显式点名**时才装进注册表
# （白名单模式点 ``allowed_tools``，黑名单模式点 ``enabled_tools``），再执行
# ``restrict_to``：没点名的 Profile 连它的名字都不会出现。
#
# 🔴 为什么「懒 import」而不是模块级 import：声明表是**进程级全局**，模块级
#    import 会把它登记进去，于是「声明存在但基座注册表里没有」在每个进程都成立
#    （见 ``tool_policy.declare(conditional=True)`` 与守卫判据 ④）。
#    懒 import 让「声明」与「注册」在同一个动作里发生 —— 一个进程要么两者都有，
#    要么两者都没有，现场不存在半截状态。
def _register_conditional_tools(registry: ToolRegistry, names: list[str]) -> None:
    """按 Profile 点名装上条件工具 · Register conditional tools named by the profile."""
    if "write_doc" in names:
        from ..tools.write_doc import write_doc as _write_doc

        registry.register(_write_doc)


# ── 按 Profile 授予的工具（灰度通道）· Opt-in tools granted per profile ───────
# 与上面的「白名单点名」是同一族（配置授予、不是基座能力），区别只在**开关形状**：
# 白名单是「用这个键就得把全部工具名都列一遍」的收窄面，不适合只开一个工具的灰度。
# ⇒ 灰度开关是 Profile 配置里的**布尔键**（见 ``DEFAULT_CONFIG['capabilities']``），
#   缺省 False ⇒ **全局默认值不存在**：没有哪个 Profile 会因为代码落地而凭空多出这个
#   工具面（上线保险）。给谁开，谁在 ``profile.yaml`` 里写 ``capabilities.remember: true``。
#
# 🔴 为什么注册点只能有**一个**（且必须是这里）：这是唯一同时拿得到「调用者归属
#    （``profile``）」与「Profile 配置（授予开关）」的装配处。归属是 remember 的
#    落库契约（``agent_profile=<调用者>``，模型不能指定替谁写），在别处注册就得
#    再传一遍 profile，迟早两处口径分叉。
#
# 🔴 懒 import：``remember`` 的 ``declare()`` 是模块级执行 —— 模块级 import 会让
#    「声明存在」在每个进程成立，而它的注册取决于配置 ⇒ 每轮装配一条漂移告警。
#    懒 import 把「声明」与「注册」压进同一个动作（对照 ``write_doc`` 的同一纪律）。
def _remember_granted(config: dict[str, Any]) -> bool:
    """``capabilities.remember`` 是否授予本 Profile · Is the channel granted?"""
    if not isinstance(config, dict):
        return False
    capabilities = config.get("capabilities")
    if not isinstance(capabilities, dict):
        return False
    return capabilities.get("remember") is True


def _register_opt_in_tools(
    registry: ToolRegistry,
    config: dict[str, Any],
    *,
    profile: str | None = None,
    allowlist: list[str] | None = None,
) -> None:
    """装上本 Profile 被授予的可选工具 · Register opt-in tools for this profile.

    Args:
        registry: 正在装配的注册表（原地加装）。
        config: 合并后的 Profile 配置（读 ``capabilities.remember``）。
        profile: 归属 Profile —— **落库契约的输入**，不能由模型指定。
        allowlist: ``capabilities.allowed_tools`` 的解析结果（``None`` = 不限制）。
            给了名单而名单里没有 ``remember`` ⇒ **不装**（装了也会被 ``restrict_to``
            摘掉，那时声明已落地、注册却没了 —— 自己造一条漂移）。

    未授予（缺省）⇒ 一声不响：这是**正常态**，不是故障（与「未接线必须吭声」不同）。
    """
    if not _remember_granted(config):
        return

    if allowlist is not None and "remember" not in allowlist:
        return

    owner = str(profile or "").strip()
    if not owner:
        # 授予了但装配时没有归属 ⇒ 装了也写不出正确归属（§3.2）⇒ 不装，且吭声。
        print(
            "[remember] ⚠️ capabilities.remember 已开启，但本次装配没有归属 Profile"
            "（profile=空）—— 本进程不装这个工具（归属不可定，宁缺勿错）",
            file=sys.stderr,
            flush=True,
        )
        return

    from ..tools.remember import create_remember_tool, default_backend_getter

    registry.register(create_remember_tool(default_backend_getter(), owner))
    # 授予生效必须留痕：否则「某 Profile 有没有这条通道」只能靠翻配置猜。
    print(
        f"[remember] profile={owner} 自有长期记忆通道已开启"
        f"（capabilities.remember=true · 归属锁 = {owner}）",
        file=sys.stderr,
        flush=True,
    )


# ── 跨 profile 只读会话检索（默认只能查自己）· Read-only session search ────
# 与上面的灰度授予不同，这个工具**每个 Profile 都有**（缺省可见范围 = 自己），
# 所以没有布尔开关；但它的「可见范围」必须按 Profile 绑定，故注册点同样只能在
# 装配处（唯一同时拿得到「调用者归属」与「Profile 配置」的地方）。
#
# 🔴 归属与名单都**闭包持有**，不进 ``input_schema``：模型不能给自己扩权，
#    也不能替别人决定谁能看自己。
# 🔴 懒 import + ``conditional=True``（见 ``tools/session_search.py`` 的工具定义）：
#    声明与注册压进同一个动作，避免「声明在进程里、注册表里没有」的每轮漂移告警。
def _session_search_allow(config: dict[str, Any]) -> list[str]:
    """解析可见范围名单 · Resolve ``capabilities.session_search_allow``.

    语义（``docs/design/session-and-memory.md`` §2.6）：

    - 键缺省 / ``[]`` ⇒ **只能查自己**（默认最小，不是「不限」）
    - 形状读不懂 ⇒ 同样退到「只能查自己」并**吭声**：权限面读错方向时，
      宁可少看，也不能静默变成「能看别人」
    """
    if not isinstance(config, dict):
        return []
    capabilities = config.get("capabilities")
    if not isinstance(capabilities, dict):
        return []
    raw = capabilities.get("session_search_allow")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        print(
            f"[session-search] ⚠️ capabilities.session_search_allow has unsupported "
            f"shape ({type(raw).__name__}) — 按「只能查自己」处理（fail-closed）",
            file=sys.stderr, flush=True,
        )
        return []
    return [str(name).strip() for name in raw if str(name).strip()]


def _register_session_search(
    registry: ToolRegistry,
    config: dict[str, Any],
    *,
    profile: str | None = None,
    allowlist: list[str] | None = None,
) -> None:
    """装上按调用者归属的 ``session_search`` · Register the caller-bound tool.

    Args:
        registry: 正在装配的注册表（原地加装）。
        config: 合并后的 Profile 配置（读 ``capabilities.session_search_allow``）。
        profile: 调用者归属 —— 缺省可见范围就是它；空 ⇒ 不装（无法定范围）。
        allowlist: ``capabilities.allowed_tools`` 的解析结果（``None`` = 不限制）。
            给了名单而名单里没有 ``session_search`` ⇒ 不装（装了也会被
            ``restrict_to`` 摘掉，那时声明已落地、注册却没了 —— 自己造一条漂移）。
    """
    if allowlist is not None and "session_search" not in allowlist:
        return

    caller = str(profile or "").strip()
    if not caller:
        # 没有归属 ⇒ 可见范围无从判定（宁缺勿错，且吭声）
        print(
            "[session-search] ⚠️ 本次装配没有归属 Profile（profile=空）——"
            " 本进程不装 session_search（可见范围不可定）",
            file=sys.stderr, flush=True,
        )
        return

    from ..tools.session_search import create_session_search_tool

    registry.register(
        create_session_search_tool(caller, _session_search_allow(config))
    )


# ── 按调用者归属的记忆检索（只读）· Caller-bound read-only memory search ────
# 与 ``session_search`` 同一族：**每个 Profile 都有**（收窄的是范围不是有无），
# 所以没有布尔开关也没有配置键；归属必须在装配处绑定（唯一同时拿得到调用者与
# 配置的地方），模型不能给自己扩权。
#
# 🔴 懒 import + ``conditional=True``（见 ``tools/memory_search.py`` 的定义）：
#    声明与注册压进同一个动作，避免「声明在进程里、注册表里没有」的每轮漂移告警。
# 🔴 后端 getter 与 ``remember`` **同一份**（``tools/_memory_backend.py``）——
#    各抄一份就是「两个工具各连各的库」的种子（设计 §2.2.5）。
def _register_memory_search(
    registry: ToolRegistry,
    *,
    profile: str | None = None,
    allowlist: list[str] | None = None,
) -> None:
    """装上按调用者归属的 ``memory_search`` · Register the caller-bound tool.

    Args:
        registry: 正在装配的注册表（原地加装）。
        profile: 调用者归属 —— ``scope=own`` 的缺省与唯一范围；空 ⇒ 不装（无法定范围）。
        allowlist: ``capabilities.allowed_tools`` 的解析结果（``None`` = 不限制）。
            给了名单而名单里没有 ``memory_search`` ⇒ 不装（与 ``session_search``
            同一条：避免「声明落地、注册被摘」的不一致）。
    """
    if allowlist is not None and "memory_search" not in allowlist:
        return

    caller = str(profile or "").strip()
    if not caller:
        # 没有归属 ⇒ 范围无从判定（宁缺勿错，且吭声）
        print(
            "[memory-search] ⚠️ 本次装配没有归属 Profile（profile=空）——"
            " 本进程不装 memory_search（可见范围不可定）",
            file=sys.stderr, flush=True,
        )
        return

    from ..tools._memory_backend import default_backend_getter
    from ..tools.memory_search import create_memory_search_tool

    registry.register(create_memory_search_tool(default_backend_getter("memory-search"), caller))


# ── 按调用者归属的 Fact Store 工具 · Caller-bound fact store ─────────────
# 与 ``memory_search`` 同一族：**每个 Profile 都有**（收窄的是可见边界不是有无），
# 归属必须在装配处绑定（模型不能指定 ``agent_profile``）。只读与安全写按**动作级**
# 策略区分（``tools/fact_store.py::declare``），不新增权限档。
# 🔴 懒 import + ``conditional=True``：声明与注册压进同一个动作，避免漂移告警。
# 🔴 后端 getter 与 ``remember`` / ``memory_search`` **同一份**（``_memory_backend``）。
def _register_fact_store(
    registry: ToolRegistry,
    *,
    profile: str | None = None,
    allowlist: list[str] | None = None,
) -> None:
    """装上按调用者归属的 ``fact_store`` · Register the caller-bound tool.

    Args:
        registry: 正在装配的注册表（原地加装）。
        profile: 调用者归属 —— 可见边界 = 本 profile own + shared long_term；空 ⇒ 不装。
        allowlist: ``capabilities.allowed_tools`` 的解析结果（``None`` = 不限制）。
            给了名单而名单里没有 ``fact_store`` ⇒ 不装（与 memory_search 同一条）。
    """
    if allowlist is not None and "fact_store" not in allowlist:
        return

    caller = str(profile or "").strip()
    if not caller:
        # 没有归属 ⇒ 可见边界无从判定（宁缺勿错，且吭声）
        print(
            "[fact-store] ⚠️ 本次装配没有归属 Profile（profile=空）——"
            " 本进程不装 fact_store（可见边界不可定）",
            file=sys.stderr, flush=True,
        )
        return

    from ..tools.fact_store import create_fact_store_tool, default_backend_getter

    registry.register(create_fact_store_tool(default_backend_getter(), caller))


def resolve_allowed_tools(config: dict[str, Any]) -> list[str] | None:
    """解析 Profile 的工具白名单 · Resolve ``capabilities.allowed_tools``.

    Returns:
        ``None`` —— 不限制（键缺省 / null / 空列表 / 空串，旧行为）；
        ``list[str]`` —— 白名单（可能为空列表 ⇒ **一个工具都不给**，见下）。

    🔴 形状读不懂时**退到全不给**（空列表）而不是「不限制」：收窄状态下的
       fail-open 才是真正的风险 —— 一个写错形状的白名单被当成「没配」，
       等于这道防线静默消失（且现场一声不响）。宁可 agent 立刻没工具可用，
       也不假装它被收窄了。
    """
    if not isinstance(config, dict):
        return _ALLOWLIST_UNRESTRICTED
    capabilities = config.get("capabilities")
    if not isinstance(capabilities, dict) or "allowed_tools" not in capabilities:
        return _ALLOWLIST_UNRESTRICTED

    raw = capabilities.get("allowed_tools")
    if raw is None:
        return _ALLOWLIST_UNRESTRICTED

    # 便利写法：``allowed_tools: read_file, db_query``（逗号串）—— 免得一个
    # 引号写错就整条白名单变成「不限制」。
    if isinstance(raw, str):
        names = [part.strip() for part in raw.split(",")]
        names = [n for n in names if n]
        return names or _ALLOWLIST_UNRESTRICTED

    if not isinstance(raw, (list, tuple, set, frozenset)):
        print(
            f"[tool-allowlist] ⚠️ capabilities.allowed_tools has unsupported shape "
            f"({type(raw).__name__}) — refusing to interpret it as 'unrestricted': "
            f"no tools will be available for this assembly.",
            file=sys.stderr, flush=True,
        )
        return []

    names = [str(n).strip() for n in raw if str(n).strip()]
    # 空列表 = 不限制（与键缺省同义）；注意「形状读不懂」上面已单独返回 ``[]``
    # ⇒ 「空名单」在这里不可能是「一个工具都不给」。
    return names or None


# ══════════════════════════════════════════════════════════════════════
# 工具可见性（三层）· Tool visibility: three layers
# ══════════════════════════════════════════════════════════════════════
#
# 为什么改成「风险档决定默认」：白名单是**排除式快照** —— 写下的那天起就不再收录
# 新工具。实测一份 15 条的旧白名单把后加的 ``session_search`` 永久挡在外面：不是
# 有人决定不给它，是清单写的那天它还不存在。黑名单的维护成本是「发现问题再拿掉」，
# 与工具增长的方向一致；而「默认给不给」这件事本来就该由**工具自己的声明**回答，
# 不该由每个 Profile 各抄一份名单回答。
#
#   ① 默认：含任一 read_only / safe_write / risky_write 动作 ⇒ 可见；
#            全部动作 dangerous ⇒ 隐藏（要 ``enabled_tools`` 显式点名）
#   ② 减法：``capabilities.disabled_tools``
#   ③ 加法：``capabilities.enabled_tools``（也用于点名装上条件工具）
#   ④ 旧语义：``capabilities.allowed_tools`` 写了仍是白名单（DEPRECATED）
#
# 🔴 可见 ≠ 可执行：risky / dangerous 动作仍走**动作级审批**。这一层只回答
#    「模型看不看得见」，那层回答「这一条调用批不批」。


@dataclass(frozen=True)
class ToolVisibility:
    """一次装配的可见性判据 · Resolved tool-visibility policy（纯数据）.

    Attributes:
        allowlist: 旧 ``allowed_tools`` 解析结果；``None`` = 黑名单模式（默认），
            ``tuple`` = 白名单模式（**旧语义**：未列名 = 不可见）。
        disabled: ``disabled_tools``（减法）。
        enabled: ``enabled_tools``（加法）。
        conflicts: 同时出现在两表里的名字 —— validate 已报 error；装配期**按禁用
            处理**（fail-closed：宁可少给，也不在「禁还是许」上替人猜）。
        malformed: 形状读不懂的键名（非空 ⇒ 本次装配一个工具都不给）。
    """

    allowlist: tuple[str, ...] | None = None
    disabled: frozenset[str] = frozenset()
    enabled: frozenset[str] = frozenset()
    conflicts: frozenset[str] = frozenset()
    malformed: tuple[str, ...] = ()

    def legacy_names(self) -> list[str] | None:
        """旧白名单（``None`` ⇒ 黑名单模式）· Legacy allowlist, or None."""
        return None if self.allowlist is None else list(self.allowlist)

    def grant_names(self) -> tuple[str, ...]:
        """条件工具的**点名**名单 · Names that may install a conditional tool.

        白名单模式看白名单（旧行为），黑名单模式看 ``enabled_tools`` —— 「点名才装」
        这条纪律不变，变的只是「点名写在哪张表里」。
        """
        if self.allowlist is not None:
            return tuple(self.allowlist)
        return tuple(sorted(self.enabled))


def _resolve_name_set(raw: Any, key: str, malformed: list[str]) -> set[str]:
    """读一个工具名清单（宽松：列表 / 元组 / 集合 / 逗号串）· Read a name list.

    形状读不懂 ⇒ 记进 ``malformed`` 并返回空集合：**不猜**（调用方据此 fail-closed）。
    """
    if raw is None:
        return set()
    if isinstance(raw, str):
        return {part.strip() for part in raw.split(",") if part.strip()}
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(n).strip() for n in raw if str(n).strip()}
    malformed.append(key)
    return set()


def resolve_tool_visibility(config: dict[str, Any]) -> ToolVisibility:
    """解析三层可见性判据（**纯函数**）· Resolve the visibility policy.

    纯函数是刻意的：判定逻辑要能单独被测（``tests/test_tool_visibility.py``），
    不必先装一遍注册表、也不必起网关。
    """
    allowlist = resolve_allowed_tools(config)
    capabilities = config.get("capabilities") if isinstance(config, dict) else None
    if not isinstance(capabilities, dict):
        capabilities = {}

    malformed: list[str] = []
    disabled = _resolve_name_set(capabilities.get("disabled_tools"), "disabled_tools", malformed)
    enabled = _resolve_name_set(capabilities.get("enabled_tools"), "enabled_tools", malformed)

    return ToolVisibility(
        allowlist=None if allowlist is None else tuple(allowlist),
        disabled=frozenset(disabled),
        enabled=frozenset(enabled),
        conflicts=frozenset(disabled & enabled),
        malformed=tuple(malformed),
    )


def visible_tool_names(
    tool_defs: Any,
    visibility: ToolVisibility,
) -> list[str]:
    """算出**可见**的工具名（**纯函数**）· Names visible under this policy.

    顺序 = 注册顺序（``tool_defs`` 的顺序），于是「可见集合」既可比对也可快照。

    判据（按优先级）：
      1. ``malformed`` 非空 ⇒ **空列表**（fail-closed：读不懂就不给，绝不当成没配）
      2. 白名单模式（``allowlist is not None``）⇒ 旧语义：未列名 = 不可见
      3. 黑名单模式：
         - 在 ``disabled`` / ``conflicts`` 里 ⇒ 不可见
         - 在 ``enabled`` 里 ⇒ 可见（打开默认隐藏的 dangerous 工具 / 条件工具）
         - 否则 ⇒ 由**工具自己的声明**定：全 dangerous 隐藏，其余可见
    """
    defs = [t for t in (tool_defs or ()) if isinstance(t, dict) and t.get("name")]
    if visibility.malformed:
        return []
    if visibility.allowlist is not None:
        keep = set(visibility.allowlist)
        return [str(t["name"]) for t in defs if str(t["name"]) in keep]

    out: list[str] = []
    for tool in defs:
        name = str(tool["name"])
        if name in visibility.disabled or name in visibility.conflicts:
            continue
        if name in visibility.enabled or not tool_policy.default_hidden(tool):
            out.append(name)
    return out


def _apply_tool_visibility(
    registry: ToolRegistry,
    config: dict[str, Any],
    *,
    profile: str | None = None,
) -> ToolRegistry:
    """按 Profile 配置装配工具可见面 · Assemble the visible tool surface.

    🔴 收窄/放行只在这一个装配点发生，三层叠在一起（见 :class:`ToolVisibility`）：

      ① **默认可见性由风险档决定**（唯一真源 = 工具自己的 ``policy`` 声明）：
         全 dangerous ⇒ 默认隐藏；含任一非 dangerous ⇒ 可见
      ② ``capabilities.disabled_tools`` —— **减法**（粗粒度切掉）
      ③ ``capabilities.enabled_tools`` —— **加法**（打开默认隐藏的 dangerous 工具；
         点名装上条件工具 ``write_doc``）
      ④ ``capabilities.allowed_tools`` —— **DEPRECATED**：写了仍按白名单（旧语义，
         不静默改含义），见 :func:`resolve_allowed_tools`

    🔴 **可见 ≠ 可执行**：risky / dangerous 动作仍走动作级审批。这里只决定
       「模型看不看得见」，那层决定「这一条调用批不批」。

    🔴 两条纪律不变：
       - **只能收窄或点名加装**：名单里的陌生名字只是不生效（warning，不崩），
         绝不可能把框架里不存在的工具变出来；加装仍走代码侧的装配点
         （``_register_conditional_tools`` / ``_register_opt_in_tools``）。
       - **必须有声音**：生效时打一行 stderr（谁、可见几个、隐了谁、为什么隐），
         否则「工具莫名消失」会成为最难查的一类现场。

    Args:
        registry: 刚构建好的注册表（会被原地收窄/加装并返回）。
        config: 合并后的 Profile 配置（读 ``capabilities.*`` 四个键）。
        profile: 归属 Profile（告警定位 + 可选工具的所有权绑定，可空）。

    Returns:
        同一个注册表对象。
    """
    visibility = resolve_tool_visibility(config)
    who = profile or "?"

    # ── 条件工具点名 · Conditional tools（白名单模式看白名单，黑名单模式看加法表）
    # 位置在算 ``known`` 之前：否则「点名 write_doc」会被当成陌生名字剔除。
    _register_conditional_tools(registry, list(visibility.grant_names()))

    # ── 按 Profile 授予的可选工具 · Opt-in tools（灰度布尔键 + 归属绑定）
    # 位置同样在收窄之前：只用灰度开关、不配白名单的 Profile 也必须拿到这些工具。
    _register_opt_in_tools(
        registry, config, profile=profile, allowlist=visibility.legacy_names()
    )
    _register_session_search(
        registry, config, profile=profile, allowlist=visibility.legacy_names()
    )
    _register_memory_search(
        registry, profile=profile, allowlist=visibility.legacy_names()
    )
    _register_fact_store(
        registry, profile=profile, allowlist=visibility.legacy_names()
    )

    known = [str(t.get("name")) for t in registry.tool_defs()]
    known_set = set(known)

    # ── 名单里的陌生名字：warning（不崩，也绝不凭空加装）· Unknown names
    if visibility.allowlist is not None:
        unknown = [n for n in visibility.allowlist if n not in known_set]
        if unknown:
            print(
                f"[tool-allowlist] ⚠️ profile={who} capabilities.allowed_tools "
                f"lists unknown tool(s), ignored: {', '.join(unknown)}",
                file=sys.stderr, flush=True,
            )
    else:
        for key, names in (
            ("disabled_tools", visibility.disabled),
            ("enabled_tools", visibility.enabled),
        ):
            unknown = sorted(n for n in names if n not in known_set)
            if unknown:
                print(
                    f"[tool-visibility] ⚠️ profile={who} capabilities.{key} lists "
                    f"unknown tool(s), ignored: {', '.join(unknown)}",
                    file=sys.stderr, flush=True,
                )

    if visibility.malformed:
        # 形状读不懂 ⇒ **一个工具都不给**（与白名单同一纪律：收窄状态下的
        # fail-open 才是真风险 —— 一个写错形状的黑名单被当成「没配」，
        # 等于这道防线静默消失）。
        print(
            f"[tool-visibility] ⚠️ profile={who} capabilities."
            f"{', '.join(visibility.malformed)} has unsupported shape — refusing to "
            f"interpret it: no tools will be available for this assembly.",
            file=sys.stderr, flush=True,
        )

    visible = visible_tool_names(registry.tool_defs(), visibility)
    registry.restrict_to(visible)

    if visibility.allowlist is not None:
        kept = sorted(set(visible) & known_set)
        print(
            f"[tool-allowlist] profile={who} tool allowlist active — "
            f"{len(kept)} tool(s) visible: {', '.join(kept) if kept else '(none)'}",
            file=sys.stderr, flush=True,
        )
        return registry

    hidden = [n for n in known if n not in set(visible)]
    if hidden:
        hidden_disabled = sorted(n for n in hidden if n in visibility.disabled or n in visibility.conflicts)
        hidden_dangerous = sorted(n for n in hidden if n not in set(hidden_disabled))
        print(
            f"[tool-visibility] profile={who} {len(visible)}/{len(known)} tool(s) visible"
            f" — hidden: disabled=[{', '.join(hidden_disabled) or '-'}]"
            f" default-hidden(dangerous)=[{', '.join(hidden_dangerous) or '-'}]",
            file=sys.stderr, flush=True,
        )
    return registry


#: 旧名（薄别名）· Legacy name kept so external references / existing tests don't break.
#: 语义已扩成三层（风险档 + 加减法 + 弃用白名单），新代码请用 ``_apply_tool_visibility``。
_apply_allowed_tools = _apply_tool_visibility


# ── MCP 外部工具装配 · MCP tool assembly ─────────────────────────────────────
# 外部工具（``mcp__<server>__<tool>``）走**同一个**注册表 / 策略声明 / 审批引擎，
# 没有第二套工具体系。注册层真源在 ``mcp/tool_registration.py``，这里只负责把它
# 接进装配顺序，并且**失败只告警不掀翻装配**（MCP 是旁路）。
async def _attach_mcp_tools(
    registry: ToolRegistry,
    config: dict[str, Any],
    *,
    profile: str | None,
    identity: Any = None,
) -> None:
    """把发现的 MCP 工具注入注册表 · Inject discovered MCP tools into a registry.

    🔴 注入位置必须在 ``_apply_tool_visibility`` **之前**：
      - ``capabilities.allowed_tools`` 可以点名 ``mcp__*`` 而不会被当成陌生名字；
      - ``capabilities.disabled_tools`` 也能按名字切掉某个外部工具。
    无 ``mcp.servers`` 配置时内部直接返回 ⇒ 不碰 manager、不建线程、不 import
    MCP SDK，工具面与接入前逐字一致。
    """
    try:
        from ..mcp.tool_registration import attach_mcp_tools

        await attach_mcp_tools(
            registry, config=config, profile=profile, identity=identity
        )
    except Exception as exc:  # noqa: BLE001 - 注册层坏掉绝不阻断装配
        print(
            f"[mcp-tools] ⚠️ MCP tool attachment failed (built-in tools unaffected): "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr, flush=True,
        )


async def _assemble_registry(
    config: dict[str, Any],
    *,
    profile: str | None = None,
    identity: Any = None,
) -> ToolRegistry:
    """默认装配路径（唯一真源）：内置工具 → MCP 外部工具 → 可见性收窄.

    两条默认路径（``agent_loop_outcome`` / ``agent_loop_with_audit``）与内核的
    ``core/kernel.build_tool_registry`` 都走同一条装配，避免「只修一条路」。
    """
    registry = _build_registry()
    await _attach_mcp_tools(registry, config, profile=profile, identity=identity)
    return _apply_tool_visibility(registry, config, profile=profile)


def resolve_max_turns(config: dict[str, Any]) -> int:
    """解析生效的单会话最大轮次 · Resolve the effective max turns.

    优先级 · Precedence:
      1. ``config["runtime"]["max_turns"]`` —— 三层合并后的正式位置；
         config_loader 保证始终提供该键，因此实际生效值就是它。
      2. ``config["max_turns"]`` —— 历史顶层写法：手工构造的 config
         （测试夹具）与 cron 任务级覆盖走这里。
      3. ``DEFAULT_MAX_TURNS`` —— 兜底 = config_loader 内置默认（单一真源）。

    旧实现的兜底值硬编码为 10，比内置默认（当时 20）更小：一旦走到兜底，
    会话轮次会静默低于默认值 —— 正是「稍长的任务执行一半就被切断」的老问题。
    现改为引用 ``DEFAULT_MAX_TURNS``，使兜底值、内置默认、校验阈值三者同源。
    """
    runtime = config.get("runtime")
    if isinstance(runtime, dict) and runtime.get("max_turns") is not None:
        return int(runtime["max_turns"])
    if config.get("max_turns") is not None:
        return int(config["max_turns"])
    return DEFAULT_MAX_TURNS


def resolve_length_continuation_max(config: dict[str, Any]) -> int:
    """解析生效的「输出截断后续写」次数上限 · Resolve the continuation cap.

    只在 ``finish_reason == "length"``（输出预算被思考吃满）时用得上：附一条
    「直接给结论」的框架消息再调一次。次数是**防御性**参数 —— 宁可少调一次，
    也不能让「上限」退化成无限循环。

    优先级 · Precedence:
      1. ``config["runtime"]["length_continuation_max"]`` —— 三层合并后的正式位置；
      2. ``config["length_continuation_max"]`` —— 手工构造 config（测试夹具）的顶层写法；
      3. :data:`DEFAULT_LENGTH_CONTINUATION_MAX` —— 兜底 = config_loader 内置默认（单一真源）。

    解析结果 ``<= 0`` ⇒ **关闭续写**（截断即判空，不再多调一次）。
    """
    runtime = config.get("runtime")
    raw: Any = runtime.get("length_continuation_max") if isinstance(runtime, dict) else None
    if raw is None:
        raw = config.get("length_continuation_max")
    if raw is None:
        return DEFAULT_LENGTH_CONTINUATION_MAX
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_LENGTH_CONTINUATION_MAX
    return value if value > 0 else 0


def resolve_closeout_turns(config: dict[str, Any]) -> int:
    """解析「预留收尾轮」轮数 · Resolve the reserved close-out turns.

    收尾轮 = 轮次预算的**最后 N 轮不再给工具**（省略 ``tools`` 字段），强制模型
    产出文本。它解决的是「预算耗尽时模型还在调工具 ⇒ 交回空串或中途叙述」这条
    异常出口（GitHub #17 的机制来源）：与其让投递层拿中间态冒充最终回复，不如留
    一轮逼出结论。

    优先级 · Precedence（与 :func:`resolve_length_continuation_max` 同形）:
      1. ``config["runtime"]["closeout_turns"]`` —— 三层合并后的正式位置；
      2. ``config["closeout_turns"]`` —— 手工构造 config（测试夹具）的顶层写法；
      3. :data:`DEFAULT_CLOSEOUT_TURNS` —— 兜底 = config_loader 内置默认（单一真源）。

    解析结果 ``<= 0`` ⇒ **关闭预留**（行为与改动前逐字一致）。
    调用方还必须再夹一次（``< max_turns``）：预留轮数等于整个预算会让 run
    变成「一次工具都不给」，那是配置错误而不是本函数的职责。
    """
    runtime = config.get("runtime")
    raw: Any = runtime.get("closeout_turns") if isinstance(runtime, dict) else None
    if raw is None:
        raw = config.get("closeout_turns")
    if raw is None:
        return DEFAULT_CLOSEOUT_TURNS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_CLOSEOUT_TURNS
    return value if value > 0 else 0


def resolve_tool_result_max_chars(config: dict[str, Any]) -> int:
    """解析单个 tool_result 进入 messages 的字符上限 · Resolve the tool_result cap.

    优先级（与 :func:`resolve_length_continuation_max` 同形）:
      1. ``config["runtime"]["tool_result_max_chars"]`` —— 三层合并后的正式位置；
      2. ``config["tool_result_max_chars"]`` —— 手工构造 config（测试夹具）的顶层写法；
      3. :data:`DEFAULT_TOOL_RESULT_MAX_CHARS` —— 兜底 = config_loader 内置默认。

    非法 / 非正 / 低于下限的取值**回落到内置默认**，绝不静默变成 0（0 会把
    所有工具输出都截空）。落盘的非法配置由 ``validate_config`` 报 ``VALUE_INVALID``。
    """
    runtime = config.get("runtime")
    raw: Any = (
        runtime.get("tool_result_max_chars")
        if isinstance(runtime, dict)
        else None
    )
    if raw is None:
        raw = config.get("tool_result_max_chars")
    if raw is None:
        return DEFAULT_TOOL_RESULT_MAX_CHARS
    if isinstance(raw, bool) or not isinstance(raw, int):
        return DEFAULT_TOOL_RESULT_MAX_CHARS
    if raw < TOOL_RESULT_MAX_CHARS_MIN:
        return DEFAULT_TOOL_RESULT_MAX_CHARS
    return raw


#: 截断标记的机读标签 · Machine-readable tag for a truncated tool_result.
TOOL_RESULT_TRUNCATED_TAG = "TOOL_RESULT_TRUNCATED"


def resolve_max_parallel_tool_calls(config: dict[str, Any]) -> int:
    """解析并行工具组滚动池上限 · Resolve the parallel tool-call pool cap.

    设计：docs/design/tool-call-scheduling.md

    优先级（与 :func:`resolve_tool_result_max_chars` 同形）：
      1. ``config["runtime"]["max_parallel_tool_calls"]`` —— 三层合并后的正式位置；
      2. ``config["max_parallel_tool_calls"]`` —— 手工构造 config（测试夹具）的顶层写法；
      3. :data:`DEFAULT_MAX_PARALLEL_TOOL_CALLS` —— 兜底 = config_loader 内置默认。

    取值含义：``1`` = 全部串行（与调度器落地前逐字一致）；``>1`` = 并行组内同时
    在途调用上限。非法 / 非正 / 非整数的取值**回落到内置默认**（落盘的非法配置
    由 ``validate_config`` 报 ``VALUE_INVALID``）；超过上限则夹到上限。
    """
    runtime = config.get("runtime")
    raw: Any = (
        runtime.get("max_parallel_tool_calls")
        if isinstance(runtime, dict)
        else None
    )
    if raw is None:
        raw = config.get("max_parallel_tool_calls")
    if raw is None:
        return DEFAULT_MAX_PARALLEL_TOOL_CALLS
    if isinstance(raw, bool) or not isinstance(raw, int):
        return DEFAULT_MAX_PARALLEL_TOOL_CALLS
    if raw < 1:
        return DEFAULT_MAX_PARALLEL_TOOL_CALLS
    return min(raw, MAX_PARALLEL_TOOL_CALLS_MAX)


def _tool_result_truncation_marker(
    original: int, head: int, tail: int, limit: int
) -> str:
    """构造截断标记（含原始计数 / 实际保留的 head、tail 字符数 / 上限）. """
    return (
        f"\n\n[{TOOL_RESULT_TRUNCATED_TAG} original_chars={original} "
        f"head_chars={head} tail_chars={tail} max_chars={limit}] "
        f"输出已截断，请缩小查询范围/分段读取。\n\n"
    )


def cap_tool_result_content(content: str, max_chars: int) -> str:
    """对进入 messages 的 tool_result 文本施加上限 · Cap one tool_result text.

    ``<= max_chars`` 逐字不变。超限时保头 + 保尾（head 约占 2/3、tail 约占
    1/3，两部分都非空），中间插入可机读的 :data:`TOOL_RESULT_TRUNCATED_TAG`
    标记，写明原始字符数与实际保留的 head/tail 数。返回值（含标记）的总
    字符数**严格 <= max_chars**。
    """
    text = content if isinstance(content, str) else str(content)
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    original = len(text)
    # 用最大可能位宽预留标记长度（head/tail 不超过 max_chars 的位数），
    # 保证实际标记只会更短 ⇒ 最终长度恒 <= max_chars。
    marker_width = len(
        _tool_result_truncation_marker(original, max_chars, max_chars, max_chars)
    )
    budget = max_chars - marker_width
    if budget < 2:
        # 退化上限：连 head/tail + 标记都放不下（配置校验的 min=256 不会走到）。
        return _tool_result_truncation_marker(original, 0, 0, max_chars)[:max_chars]
    head = (budget * 2) // 3
    tail = budget - head
    if head < 1:
        head = 1
    if tail < 1:
        tail = 1
    marker = _tool_result_truncation_marker(original, head, tail, max_chars)
    return text[:head] + marker + text[original - tail:]


# ── 末段提醒 · end-of-budget reminders ────────────────────────────────
#
# 解决的问题：模型不知道自己何时会被切断，所以不主动收尾，产出留在工作区。
#
# 三条不可违反的约束（设计定稿）：
#   1. **不告知总步数** —— 只出现「还剩 N 轮」，绝不出现 N/总步数
#      （告知总量会引发「配额效应」：模型要么想用满、要么想省着用）。
#   2. **advisory, never blocks** —— 提醒不阻断、不延迟、不改写任何工具调用。
#   3. **不替换 tool/result** —— 提醒是额外追加的一条消息，审计日志不受影响。
#
# 来源标注：消息模型是 text-only（没有 source 字段），所以用文本前缀标明
# 「这是框架注入，不是用户输入」。前缀常量与识别侧共用
# （``context.comparator.FRAMEWORK_INJECTION_PREFIX``），保证生产与识别同源。
#
# 文案语言：运行时**单语言**（Design: docs/design/i18n.md）—— 文案本体在
# ``locales/*.yaml`` 的 ``loop.*``，按当前语言取；``[framework-reminder]``
# 前缀是来源标注，两种语言下逐字相同。

#: 剩余轮次命中即触发，**降序**且用精确相等判断（见循环内注释）。
REMINDER_THRESHOLDS: list[int] = [8, 4, 2]

#: 档位 → locale key。**文案唯一真源在 `locales/*.yaml` 的 ``loop.*``**，
#: 这里只留映射：逻辑分支不得写死文案，运行时按当前语言取。
#: key 语义化、不含阈值数字 —— 阈值将来可调而 key 不必跟着改。
#: Threshold → locale key. Texts live in locales/*.yaml (loop.*), never in code;
#: keys stay semantic so thresholds can change without renaming keys.
REMINDER_KEYS: dict[int, str] = {
    8: "loop.reminder_approaching",
    4: "loop.reminder_act_now",
    2: "loop.reminder_final",
}

#: 语言解析链：`set_locale()` 显式设定 → `SHEPHERD_LANGUAGE` env → en。
#: Gateway 启动时用 ``set_locale(reporter.locales.lang)`` 与 reporter 对齐，
#: 保证提醒语言与网关其余输出一致（运行时单语言，Design: docs/design/i18n.md）。
_locales = LocaleManager()


def set_locale(lang: str) -> None:
    """切换本模块文案语言 · Switch this module's locale.

    与 ``tools/*.py`` 的 ``set_locale`` 同形：Gateway 用 reporter 的语言调用，
    避免网关说中文而提醒说英文（中英混排的另一种形态）。
    """
    global _locales
    _locales = LocaleManager(lang)


def reminder_text(remaining: int) -> str:
    """返回该档位的提醒文案 · Return the reminder text for a threshold.

    文案从 locales 取（``loop.reminder_*``），运行时**单语言**：
    中文环境纯中文、英文环境纯英文。``[framework-reminder]`` 前缀由文案自带，
    与语言无关（识别侧见 ``context.comparator.is_framework_injection``）。

    Args:
        remaining: 触发档位（``REMINDER_THRESHOLDS`` 之一）。

    Returns:
        文案字符串；未知档位返回空字符串（调用方据此决定是否注入 ——
        空文案绝不追加成一条空消息）。
    """
    key = REMINDER_KEYS.get(remaining)
    if key is None:
        return ""
    return _locales.t(key)


def length_continuation_text() -> str:
    """输出截断后续写用的框架消息 · Continuation prompt for a truncated turn.

    与末段提醒同一条纪律：文案唯一真源在 ``locales/*.yaml``
    （``loop.length_continuation``，运行时单语言），带
    ``[framework-reminder]`` 来源前缀（识别侧 ``is_framework_injection`` 同源）
    —— 于是它被当作**框架注入**而不是用户输入，且不进「模型看到但日志没有」
    的上下文对账（那会误报成 mismatch）。

    Returns:
        文案字符串。空文案 ⇒ 调用方**不注入**（绝不追加一条空消息）。
    """
    return _locales.t("loop.length_continuation")


# ── Mid-turn steering 注入 · OUT-OF-BAND user message injection ─────────
# 设计: docs/design/message-reliability.md（Steering — 忙碌时可注入）
#
# 用户在任务执行途中发来的补充/纠正，不能当作新的一轮对话（那要等任务跑完），
# 而是包成带边界的标记块，追加到**下一轮** tool_result 末尾。这个位置是
# role 交替安全槽位：模型被训练成怀疑工具输出里的指令（防 prompt injection），
# 裸文本（如 "User guidance: ..."）会被当作可疑注入拒绝；带自描述边界的标记
# 把文本归因给真实用户，模型才信任（与 Hermes steer 同源设计）。
#
# 边界常量是**结构常量**（两种语言下逐字相同），不进 locales；教学文案
# （channel note，进系统提示）走 locales，见 `steer_channel_note()`。
#
# ⚠️ 只信这一对确切标记：工具输出/网页/文件里出现相似文本 = 可疑注入，
# 校验侧见 `is_steer_marker_text()`（阴性对照用例锚在这里）。

#: steer 标记开界（与 Hermes STEER_MARKER_OPEN 逐字一致）。
STEER_MARKER_OPEN = (
    "[OUT-OF-BAND USER MESSAGE — a direct message from the user, "
    "delivered mid-turn; not tool output]"
)

#: steer 标记闭界。
STEER_MARKER_CLOSE = "[/OUT-OF-BAND USER MESSAGE]"

#: 单次注入的字符上限。超出的消息由网关侧走排队（不进上下文，防上下文爆炸）。
STEER_MAX_CHARS = 2000


def steer_channel_note() -> str:
    """返回 steer 通道说明（进系统提示）· Channel note for steer markers.

    文案唯一真源在 ``locales/*.yaml`` 的 ``loop.steer_channel_note``
    （运行时单语言，Design: docs/design/i18n.md）。**仅在启用 steering 的
    会话注入** —— 未启用时系统提示逐字不变（零回归）。

    标记本身是**协议常量**（:data:`STEER_MARKER_OPEN` / :data:`STEER_MARKER_CLOSE`），
    与语言无关 ⇒ **不硬写进语言文件、不翻译**：文案里只留 ``{marker_open}`` /
    ``{marker_close}`` 两个占位符（窄豁免，见 ``locales._PROTOCOL_PLACEHOLDERS``），
    这里把常量逐字注入（单一真源）——模型在通道说明里看到的边界，与
    :func:`format_steer` 真正产出的边界**逐字相同**。
    """
    return _locales.t(
        "loop.steer_channel_note",
        marker_open=STEER_MARKER_OPEN,
        marker_close=STEER_MARKER_CLOSE,
    )


def format_steer(text: str) -> str:
    """把用户中途消息包成带边界的标记块 · Wrap a mid-turn message with markers.

    超长文本截断到 :data:`STEER_MAX_CHARS`（网关侧已按上限走排队，这里是
    兜底：任何入口都不允许往上下文灌超长文本）。
    """
    body = (text or "").strip()[:STEER_MAX_CHARS]
    return f"{STEER_MARKER_OPEN}\n{body}\n{STEER_MARKER_CLOSE}"


def is_steer_marker_text(text: str) -> bool:
    """文本是否是**完整**的 steer 标记块（开界 + 闭界都在）· Marker check.

    用途：只信确切标记。工具输出/网页/文件里的**相似**文本（只有开界、
    没有闭界，或标记外的仿写）不算用户消息 —— 防注入的判据落在这里，
    阴性对照用例见 ``tests/test_steering.py``。
    """
    if not isinstance(text, str):
        return False
    return STEER_MARKER_OPEN in text and STEER_MARKER_CLOSE in text


# ── 中断检查点（显式硬打断）· Interrupt checkpoints ─────────────────────
# 设计: docs/design/message-reliability.md §十二（中断：显式触发）
#
# Shepherd 是**串行单 worker**：默认打断一个 turn 会卡住整个队列（成本远高于
# Hermes 的并发架构），所以 interrupt **只有显式意图才触发**（判据在网关侧：
# `/stop` `/cancel` /「停…」开头），普通文本一律走 steer（注入）。
#
# loop 侧只做两件事：
#   1. 在两个检查点轮询 provider —— **每轮 LLM 调用前**、**每个工具执行前**；
#   2. 请求生效时**立刻退出**并返回**部分结果**（已完成工具之后模型留下的文本），
#      而不是把当前 turn 跑完 —— 用户要的是「马上停」。
#
# 检查点位置的选择：LLM 前 ⇒ 不再浪费一次推理；工具前 ⇒ 不再启动新的副作用
# （写文件 / 发消息 / 改数据）。两者都落在「即将产生新副作用」之前，语义最干净；
# 剩余工具**不执行**，也不产生半截结果。

#: 中断请求新鲜度窗口（秒）—— 仿 Hermes 1 小时。
#: 超过窗口的请求视为**过期**、不生效：防进程重启 / 长时间挂起后误唤醒旧任务
#: （一个陈旧的「停下」绝不该杀掉此刻正在跑的新任务）。
INTERRUPT_FRESHNESS_SECONDS = 3600

#: 最近一次 run 的中断原因（``None`` = 正常结束）。
#: 给上层（网关的 PostLoopGuard 分支）一个「这次是用户要求停下」的信号：中断是
#: **合法提前退出**，不是「声称完成却没做」，因此不该触发自查重试（重试会把刚返回
#: 的部分结果覆盖掉，等于把「已停」变成「没停」）。
#: 与 ``_progress_hook`` 同层：依赖「单 worker 串行」这一网关前提
#: （docs/design/message-reliability.md §三）—— 同进程内同一时刻只有一个 run。
_last_interrupt_reason: str | None = None


def last_interrupt_reason() -> str | None:
    """最近一次 run 的中断原因（无中断 → ``None``）· Last interrupt reason."""
    return _last_interrupt_reason


#: 退出原因：正常收尾 —— 模型给出了**最终文本回复**，这一轮真的结束了。
EXIT_COMPLETED = "completed"

#: 退出原因：**预算耗尽**（``max_turns`` 用尽）—— 交回去的是「最后一段非空输出」，
#: 可能是**中间态**文字（模型还在调工具、只是没来得及收尾）。
#: 🔴 上层的产出守卫必须据此**跳过或降级**校验：拿中间态当最终回复去判「声称做了什么」
#: 是范围失配（复盘 docs/postmortem/2026-09-26-postloop-guard-false-positive.md §五 P0-C）。
EXIT_MAX_TURNS_EXHAUSTED = "max_turns_exhausted"

#: 退出原因：显式中断（``/stop``）—— 同样是合法提前退出，交回的是部分结果。
EXIT_INTERRUPTED = "interrupted"

#: 退出原因：**模型这一轮没有给出任何文本**（无 tool_calls，重试 / 续写之后
#: 仍为空）—— 交回去的是空字符串。
#: 🔴 与 :data:`EXIT_COMPLETED` **必须分开**：空返回曾被一并标成「正常收尾」，
#:    于是「输出预算被思考吃满 ⇒ 答案区为空」这一异常在用户侧既没有解释、事后
#:    也查不到（设计：llm-empty-response-truncation-v1 §D4 判据归位）。
EXIT_EMPTY_CONTENT = "empty_content"

#: 退出原因：**同一工具 + 同一参数连续 N 次**（默认 3）—— 空转熔断。
#: 现场：两个工具互相触发、同样的入参反复调用，一路跑到 ``max_turns``（实测 60 轮）
#: 才退出，烧掉几十万 tokens 却没有任何进展。判据只认「连续且完全同参」，
#: 参数一改就重新计数 —— 正常的分页 / 重试不会误伤。
EXIT_TOOL_LOOP_REPEATED = "tool_loop_repeated"

#: 退出原因：**LLM 调用前的上下文预算闸**判定 overflow —— 这次请求**没有发给
#: provider**（估算输入 + 输出预算 > 解析出的上下文窗口）。与 provider HTTP 400
#: 刻意分开：那会把 session 毒掉，而且错误发生在「已经花了钱之后」。
#: 判据是**上界估算**（serialize 后 ``TokenBudget.estimate_tokens``，CJK 感知），
#: 宁可早拒绝也不静默放过。
EXIT_CONTEXT_OVERFLOW = "context_overflow"


# ═══════════════════════════════════════════════════════
# 停止原因 · Stop reasons（GitHub #135）
# ═══════════════════════════════════════════════════════
# ``exit_reason`` 回答「这一轮怎么结束的」（投递层按它分流，**语义不动**）；
# ``stop_reason`` 回答「谁让它停的」—— 让 review 能区分：
#   · 模型自己结束（``model_stop``）
#   · **工具出错之后**模型就收了（``model_stop_after_tool_error``）⇒ 疑似失败即全停
#   · 预算 / 上下文 / 中断（各自的既有出口）
#   · 其余（空返回 / 空转熔断）⇒ ``other``
# 不改 ``exit_reason`` 的既有取值与分流。

STOP_MODEL_STOP = "model_stop"
STOP_MODEL_STOP_AFTER_TOOL_ERROR = "model_stop_after_tool_error"
#: 模型把推理包装 / 伪工具调用 XML 当正文返回（``tool_calls=0``），重试后仍
#: 如此 ⇒ 拒交付原始畸形文本（GitHub #191；``exit_reason=empty_content`` 不变）。
STOP_MODEL_MALFORMED_TEXT_ONLY = "model_malformed_text_only"
STOP_MAX_TURNS_EXHAUSTED = "max_turns_exhausted"
STOP_CONTEXT_BUDGET = "context_budget"
STOP_INTERRUPTED = "interrupted"
STOP_OTHER = "other"

#: ``exit_reason`` → 默认 ``stop_reason``（正常收尾由出口显式传更精确的取值）。
_STOP_REASON_BY_EXIT: dict[str, str] = {
    EXIT_COMPLETED: STOP_MODEL_STOP,
    EXIT_MAX_TURNS_EXHAUSTED: STOP_MAX_TURNS_EXHAUSTED,
    EXIT_CONTEXT_OVERFLOW: STOP_CONTEXT_BUDGET,
    EXIT_INTERRUPTED: STOP_INTERRUPTED,
    EXIT_EMPTY_CONTENT: STOP_OTHER,
    EXIT_TOOL_LOOP_REPEATED: STOP_OTHER,
}

#: ``last_tool_error`` 的总字符上限（工具名 + 摘要）。
#: 只留一行**截断**摘要 —— 完整 stderr 可能含密钥 / 环境变量，绝不进结构化字段。
TOOL_ERROR_SUMMARY_MAX_CHARS = 200


def stop_reason_for_exit_reason(exit_reason: str) -> str:
    """按 ``exit_reason`` 给出默认 ``stop_reason`` · Default stop reason for an exit.

    未知取值 ⇒ ``other``。``completed`` 只映射到 ``model_stop``；「工具出错后
    模型就收了」由出口显式覆盖成 ``model_stop_after_tool_error``。
    """
    return _STOP_REASON_BY_EXIT.get(exit_reason, STOP_OTHER)


def _summarize_tool_error(tool_name: str, result: Any) -> str:
    """一行工具错误摘要（工具名 + 截断原文）· One-line, bounded error summary.

    只取第一行、压平空白、剥掉框架统一前缀（避免工具名重复）；总长 ≤
    :data:`TOOL_ERROR_SUMMARY_MAX_CHARS`。不保留多行原文（可能含密钥）。
    """
    raw = result if isinstance(result, str) else str(result or "")
    line = ""
    for candidate in raw.splitlines():
        stripped = candidate.strip()
        if stripped:
            line = stripped
            break
    line = " ".join(line.split())
    prefix = f"Error executing tool '{tool_name}':"
    if line.startswith(prefix):
        line = line[len(prefix):].strip()
    elif line.startswith("Error executing tool "):
        idx = line.find(": ")
        if idx != -1:
            line = line[idx + 2:].strip()
    budget = max(0, TOOL_ERROR_SUMMARY_MAX_CHARS - len(tool_name) - 2)
    if len(line) > budget:
        line = (line[:budget - 1].rstrip() + "…") if budget > 1 else line[:budget]
    return f"{tool_name}: {line}" if line else tool_name


# ═══════════════════════════════════════════════════════
# 畸形 content 形状守卫 · Malformed text-only reply shape guard（GitHub #191）
# ═══════════════════════════════════════════════════════
# 病象：模型把**推理文本**（``<thinking>…</thinking>``）或**伪工具调用 XML**
# （``<read_file">…</read_file>``、``<terminal command>…</terminal>``）放进
# ``content``，同时 ``tool_calls=0`` / ``finish_reason=stop``。旧出口判据是
# 形状盲的：「content 非空 + 无 tool_calls」⇒ ``exit=completed`` +
# ``stop=model_stop``，网关原样投递 —— 模型想干的事一件没执行，人却收到一份
# 「已完成」的答复。
#
# 判据：**先跳过 Markdown code fence 与行内代码**（正常的代码/文档答复会把
# 这类标签写在代码块里 —— 那不是在发作），剩下的文本里出现：
#   · 伪工具调用 XML：标签名属「当前可用工具名」或常见伪标签
#     （``tool_call`` / ``tool_use`` / ``function_call`` …），并且
#     ① 有配对闭标签；或 ② 开标签形状畸形（属性位出现引号 / 裸词 / 自闭合 /
#     工具名后带冒号后缀，见 ``_tool_tag_name``）；或 ③ 常见伪标签出现在行首；或
#   · 整段包装形态（#253）：整段内容（剥掉代码后）**只**由成对 XML-ish 标签块
#     组成，且 ① 块标签属结构包装标签（``<analysis>`` / ``<summary>`` /
#     ``<plan>`` / ``<reflection>`` —— 会话压缩摘要 / 计划 / 反思），或
#     ② 块标签是非标准标签且块内是成段文本（模型换新包装名也不会漏）。
# 命中只回答「像不像」，不改写、不裁剪 —— 处置在出口（重试一次 + 拒交付）。

_REASONING_WRAPPER_TAGS = ("thinking", "think", "reasoning", "thought")
#: #253：会话压缩摘要 / 计划 / 反思的整体包装标签 —— 只按**整段包装形态**
#: 认定（不按「出现即命中」），避免正常答复里原生 HTML 的
#: ``<details><summary>…</summary></details>`` 被误判。
_STRUCTURED_WRAPPER_TAGS = ("analysis", "summary", "plan", "reflection")
_PSEUDO_TOOL_CALL_TAGS = (
    "tool_call", "tool_calls", "tool_use", "function_call", "function_calls",
)
_FENCE_LINE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_TAG_RE = re.compile(r"<\s*([A-Za-z_][A-Za-z0-9_\-:.]*)([^>\n]*)>")

#: 常见 HTML / 标记标签 —— 整段被它们包住不算「非标准 XML-ish 包装」
#: （正常答复里的 ``<div>`` / ``<details>`` 等不误判）。
_STANDARD_MARKUP_TAGS = frozenset({
    "a", "abbr", "b", "blockquote", "body", "br", "code", "dd", "del",
    "details", "div", "dl", "dt", "em", "h1", "h2", "h3", "h4", "h5", "h6",
    "head", "hr", "html", "i", "img", "ins", "kbd", "li", "link", "meta",
    "ol", "p", "pre", "root", "s", "script", "span", "strong", "style",
    "sub", "summary", "sup", "table", "tbody", "td", "th", "thead", "tr",
    "u", "ul", "xml",
})

#: 通用包装判据的最小「成段文本」长度（剥掉嵌套标签与空白后的字符数）。
#: 短小的未知标签载荷（``<deploy_to_prod><env>dev</env></deploy_to_prod>``）
#: 不命中 —— 未知标签的既有契约不变（#218）。
_GENERIC_WRAPPER_MIN_PROSE_CHARS = 20

_ANY_TAG_RE = re.compile(r"<[^>]+>")


def _top_level_wrapper_blocks(text: str) -> list[tuple[str, str]] | None:
    """整段文本是否**只**由成对 XML-ish 标签块组成 · Whole-text wrapper blocks.

    返回 ``[(tag, body), …]``（``text`` 前后空白忽略、块间只允许空白），
    否则 ``None``。用于识别「整段回复被非标准成对标签包住」的通用形态：
    模型只要换一个新包装名（``<scratchpad>`` 之类）就能绕过 #191/#218 的
    命名标签判据，这里补一层形状判据。
    """
    blocks: list[tuple[str, str]] = []
    pos, n = 0, len(text)
    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            break
        m = _TAG_RE.match(text, pos)
        if not m:
            return None
        name = m.group(1).lower()
        if m.group(2).strip().endswith("/"):
            return None  # 自闭合不是「包住整段」
        close = re.search(
            rf"</\s*{re.escape(name)}\s*>", text[m.end():], re.IGNORECASE
        )
        if not close:
            return None
        body = text[m.end():m.end() + close.start()]
        blocks.append((name, body))
        pos = m.end() + close.end()
    return blocks or None


def _strip_markdown_code(text: str) -> str:
    """去掉 Markdown 代码块 / 行内代码 · Strip Markdown code before shape checks.

    围栏块（``` 或 ~~~）整块替换为空行（保留行边界，供行首判据使用）；行内
    ``code`` 片段直接删掉。目的：正常答复里贴出的示例标签 / 示例伪调用不该
    被误判成畸形输出（误伤正常代码/文档回答是这类守卫最常见的回归）。
    """
    out: list[str] = []
    fence = ""
    for line in text.splitlines():
        m = _FENCE_LINE_RE.match(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = ""
            out.append("")
            continue
        if m:
            fence = m.group(1)
            out.append("")
            continue
        out.append(_INLINE_CODE_RE.sub("", line))
    return "\n".join(out)


#: DeepSeek DSML 伪工具调用标记（GitHub #286 评论里的第二个实证形态）：
#: 模型把 DSML 调用片段当正文返回，服务端吃掉了开头的控制 token，于是开标签
#: 只剩裸 ``<terminal>`` / ``<command>``，而**收尾标记**仍带 ``｜｜DSML｜｜``
#: （``</｜｜DSML｜｜ invoke>``）。这个标记在正常答复里绝不会出现 ⇒ 命中即判畸形。
_DSML_MARKER_RE = re.compile(r"[|｜]{2}\s*DSML\s*[|｜]{2}", re.IGNORECASE)


def _unclosed_nested_tool_tag_kind(scan: str, known: set[str]) -> str:
    """「已知工具开标签 + 嵌套标记、无闭标签」的伪调用形态 · Nested pseudo call.

    DSML 形态（#286）的证据链：整段以裸工具开标签起步（``<terminal>``）→ 紧跟
    另一个标签（``<command>``）→ 全程没有 ``</terminal>``。上面的属性判据抓不到
    它（开标签既不带引号、也不是自闭合）。

    只在**整段以该开标签起头、且紧跟另一个标签**时命中 —— 正文里提到标签名
    （``<terminal> is a tool``）不误判；代码块 / 行内代码已被调用方剥掉。
    """
    text = scan.lstrip()
    m = _TAG_RE.match(text)
    if not m:
        return ""
    name = m.group(1).lower()
    if name not in known or name in _STANDARD_MARKUP_TAGS:
        return ""
    if re.search(rf"<\s*/\s*{re.escape(name)}\s*>", text.lower()):
        return ""
    tail = text[m.end():].lstrip()
    if not _TAG_RE.match(tail):
        return ""
    return f"pseudo_tool_call:<{name}>"


def _tool_tag_name(raw_name: str) -> tuple[str, bool]:
    """把开标签捕获的标签名归一成工具名 · Normalize a pseudo-call tag name.

    ``_TAG_RE`` 允许 ``:`` / ``.`` 进标签名（``<mcp:tool>`` 这类命名空间标签要靠
    它），于是 Anthropic 风格的伪调用 ``<terminal: invoke name="terminal">`` 会被
    捕获成 ``terminal:``（带冒号）—— 不在已知工具名集合里，三个形状判据全部跳过，
    原始 XML 被当最终答复交付（GitHub #513）。

    这里剥掉工具名后的冒号（``terminal:`` / ``terminal:invoke``）再按已知工具名
    匹配；冒号后缀本身不是合法的属性位，命中时同时算「开标签畸形」。

    Returns:
        ``(工具名, 是否带冒号后缀)``。
    """
    name = raw_name.lower()
    head, sep, _tail = name.partition(":")
    return (head, True) if sep else (name, False)


def _pseudo_tool_call_kind(scan: str, known: set[str]) -> str:
    """伪工具调用 XML 判据（对已剥代码的文本）· Pseudo tool-call shape check.

    ``known`` 是**已含**当前可用工具名与常见伪标签的小写集合；调用方先剥掉
    Markdown 代码块 / 行内代码（:func:`_strip_markdown_code`）。
    """
    if _DSML_MARKER_RE.search(scan):
        return "pseudo_tool_call:dsml"
    lower = scan.lower()
    for m in _TAG_RE.finditer(scan):
        name, colon_suffix = _tool_tag_name(m.group(1))
        if name not in known:
            continue
        rest = m.group(2)
        line_start = scan.rfind("\n", 0, m.start()) + 1
        at_line_start = not scan[line_start:m.start()].strip()
        closed = re.search(rf"<\s*/\s*{re.escape(name)}\s*>", lower) is not None
        malformed_open = (
            colon_suffix
            or rest.strip().startswith(("\"", "'", ":"))
            or rest.strip().endswith("/")
            or bool(re.fullmatch(r"\s+[A-Za-z_][\w.-]*\s*", rest))
        )
        if name in _PSEUDO_TOOL_CALL_TAGS:
            if closed or malformed_open or at_line_start:
                return f"pseudo_tool_call:<{name}>"
        elif closed or malformed_open:
            return f"pseudo_tool_call:<{name}>"
    return _unclosed_nested_tool_tag_kind(scan, known)


def malformed_text_only_kind(content: str, tool_names: Iterable[str] = ()) -> str:
    """判「纯文本内容」是不是畸形输出 · Classify malformed text-only content.

    Args:
        content: 模型这一轮的 ``content``（``tool_calls`` 已为空）。
        tool_names: 当前**可用**的工具名（来自 registry 的 schemas）——
            伪调用 XML 的标签名用它来认；另加常见伪标签。

    Returns:
        命中理由（``reasoning_wrapper:<tag>`` / ``pseudo_tool_call:<tag>`` /
        ``pseudo_tool_call:dsml`` / ``xml_wrapper:<tag>``）；不命中
        （正常答复 / 代码示例）⇒ ``""``。
    """
    if not content:
        return ""
    scan = _strip_markdown_code(content)
    if not scan.strip():
        return ""
    lower = scan.lower()

    for tag in _REASONING_WRAPPER_TAGS:
        if re.search(rf"<\s*/?\s*{tag}\b[^>]*>", lower):
            return f"reasoning_wrapper:<{tag}>"

    known = {str(n).strip().lower() for n in tool_names if str(n).strip()}
    known |= set(_PSEUDO_TOOL_CALL_TAGS)
    pseudo = _pseudo_tool_call_kind(scan, known)
    if pseudo:
        return pseudo

    # 整段包装形态（#253）：整段只由成对标签块组成 ⇒
    # ① 结构包装标签（analysis/summary/plan/reflection）直接命中；
    # ② 非标准标签 + 块内成段文本 ⇒ 通用 xml_wrapper 命中；
    # ③ 标准 HTML 标签（div/details/span…）与短小载荷不命中。
    blocks = _top_level_wrapper_blocks(scan.strip())
    if blocks:
        for tag, body in blocks:
            if tag in _STRUCTURED_WRAPPER_TAGS:
                return f"reasoning_wrapper:<{tag}>"
            if tag in _STANDARD_MARKUP_TAGS or tag in known:
                continue
            plain = _ANY_TAG_RE.sub("", body)
            if len(re.sub(r"\s+", "", plain)) >= _GENERIC_WRAPPER_MIN_PROSE_CHARS:
                return f"xml_wrapper:<{tag}>"
    return ""


# ═══════════════════════════════════════════════════════
# 入口规范化 · Normalize reasoning/content at ingestion（GitHub #256）
# ═══════════════════════════════════════════════════════
# 为什么在入口（写历史 / 交付之前）再拆一次：
#   · 已混进 assistant history 的 reasoning wrapper 会在下一轮被原样回放，
#     变成 in-context 范例、持续强化同一种输出形态（#256 根因）；
#   · 适配器只能拆**协议字段/块**（Anthropic thinking 块、OpenAI
#     reasoning_content、Responses reasoning 项）；OpenAI 兼容网关把推理折叠
#     进 ``content`` 时只能靠形状判据兜底；
#   · 旧出口把「任何非空 content + tool_calls=0」当最终答复 ——
#     wrapper-only / 压缩摘要 / 伪工具调用都会被当答案交付。
#
# 策略（三态，见 docs/design/core-loop.md §⑦-bis）：
#   1. 可见正文 + reasoning wrapper ⇒ 剥掉 wrapper，保留可见正文（stripped）；
#   2. wrapper-only / 规范化后为空 / 伪工具调用 ⇒ 畸形（重试一次 → 拒交付）；
#   3. ``tool_calls > 0`` ⇒ assistant 历史只保留规范化正文，并记录 wrapper 出现。
#
# 判据**复用** #191/#253 的形状规则（不新增任意标签白名单）：只剥成对块
# （``<thinking>…</thinking>`` 等已知 reasoning wrapper），代码块 / 行内代码 /
# 标准 HTML（``<details><summary>`` 等）里的标签不误判。

#: 成对 reasoning wrapper 块（已知 wrapper 标签）—— 仅用于**剥离**成对块；
#: 「出现即畸形」的判据仍走 :func:`malformed_text_only_kind`（#254 行为不变）。
_WRAPPER_BLOCK_RE = re.compile(
    r"<\s*(?P<tag>" + "|".join(_REASONING_WRAPPER_TAGS) + r")\b[^>]*>"
    r".*?<\s*/\s*(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class NormalizedContent:
    """入口规范化结果 · Result of normalizing assistant content.

    Attributes:
        visible: 可交付 / 可写历史的**可见正文**（畸形或 wrapper-only ⇒ ``""``）。
        wrapper_kinds: 命中的 wrapper 种类（如 ``reasoning_wrapper:<thinking>``）。
        malformed_kind: 畸形命中理由；不畸形 ⇒ ``""``。非空时 ``visible`` 必为空
            （原始内容绝不作为答案交付，也不写回上下文）。
    """

    visible: str = ""
    wrapper_kinds: tuple[str, ...] = ()
    malformed_kind: str = ""


def _protected_code_spans(text: str) -> list[tuple[int, int]]:
    """Markdown 代码块 / 行内代码的受保护字符区间 · Protected code spans.

    这些区间里的标签是**示例**（正常答复贴出的文档 / 代码），不参与 wrapper
    剥离与畸形判定（与 :func:`_strip_markdown_code` 同一条纪律）。
    """
    spans: list[tuple[int, int]] = []
    offset = 0
    fence = ""
    fence_start = 0
    for line in text.splitlines(keepends=True):
        m = _FENCE_LINE_RE.match(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                spans.append((fence_start, offset + len(line)))
                fence = ""
        elif m:
            fence = m.group(1)
            fence_start = offset
        else:
            for im in _INLINE_CODE_RE.finditer(line):
                spans.append((offset + im.start(), offset + im.end()))
        offset += len(line)
    if fence:
        spans.append((fence_start, len(text)))
    return spans


def _overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    """区间 ``[start, end)`` 是否与任一受保护区间相交 · Overlap check."""
    return any(start < s_end and end > s_start for s_start, s_end in spans)


def _strip_reasoning_wrapper_blocks(text: str) -> tuple[str, tuple[str, ...]]:
    """剥掉成对 reasoning wrapper 块 · Strip paired reasoning wrapper blocks.

    只剥**受保护代码区间之外**的成对块；返回 ``(visible, tags)`` ——
    没剥到任何块 ⇒ ``(text, ())``（原文逐字返回，零改写）。
    """
    if not text:
        return text, ()
    spans = _protected_code_spans(text)
    kept: list[str] = []
    tags: list[str] = []
    cursor = 0
    for m in _WRAPPER_BLOCK_RE.finditer(text):
        if _overlaps_any(m.start(), m.end(), spans):
            continue  # 代码块 / 行内代码里的示例：不剥
        if m.start() < cursor:
            continue
        kept.append(text[cursor:m.start()])
        cursor = m.end()
        tags.append(m.group("tag").lower())
    if not tags:
        return text, ()
    kept.append(text[cursor:])
    visible = re.sub(r"\n{3,}", "\n\n", "".join(kept)).strip()
    return visible, tuple(tags)


def normalize_assistant_content(
    content: str, tool_names: Iterable[str] = ()
) -> NormalizedContent:
    """入口规范化：拆分 reasoning / 可见正文并判畸形 · Normalize at ingestion.

    判据顺序（fail-closed）：
      1. 剥代码后出现**伪工具调用** XML ⇒ 畸形 —— **绝不**剥掉它再把剩余内容
         当答案交付；
      2. 受保护区间之外有**成对 reasoning wrapper 块** ⇒ 剥掉：
         - 剩余为空（wrapper-only）⇒ 畸形；
         - 剩余可见正文自身仍畸形（如压缩摘要包装）⇒ 畸形；
         - 否则 ⇒ ``visible`` 为可见正文，``wrapper_kinds`` 记命中种类；
      3. 没有可剥的成对块 ⇒ 退回 #254 的整段结构判据（#191/#218/#253 行为不变）。
    """
    if not content:
        return NormalizedContent()
    known = {str(n).strip().lower() for n in tool_names if str(n).strip()}
    known |= set(_PSEUDO_TOOL_CALL_TAGS)
    scan = _strip_markdown_code(content)
    if scan.strip():
        pseudo = _pseudo_tool_call_kind(scan, known)
        if pseudo:
            return NormalizedContent("", (), pseudo)

    visible, tags = _strip_reasoning_wrapper_blocks(content)
    if tags:
        kinds = tuple(f"reasoning_wrapper:<{tag}>" for tag in tags)
        if not visible.strip():
            return NormalizedContent("", kinds, kinds[0])
        rest_kind = malformed_text_only_kind(visible, tool_names)
        if rest_kind:
            return NormalizedContent("", kinds, rest_kind)
        return NormalizedContent(visible, kinds, "")

    kind = malformed_text_only_kind(content, tool_names)
    if kind:
        return NormalizedContent("", (), kind)
    return NormalizedContent(content, (), "")


# ── 可观测性：wrapper 事件计数 + 结构化元数据（绝不记原始正文 / CoT）──────
#: 进程内累计计数：``"<provider>|<wrapper_kind>|<action>|<text|tool_turn>"`` → 次数。
#: 与既有 observability 同一风格（print 行 + audit 决策行 + 进程内计数）——
#: **不**新增表/列（#256 约束），也**不**把原始 wrapper 正文写进日志或事件。
_WRAPPER_EVENT_COUNTS: dict[str, int] = {}


def wrapper_event_counts() -> dict[str, int]:
    """当前进程累计的 wrapper 事件计数（副本）· Wrapper event counters."""
    return dict(_WRAPPER_EVENT_COUNTS)


def reset_wrapper_event_counts() -> None:
    """清零 wrapper 事件计数（测试用）· Reset wrapper event counters."""
    _WRAPPER_EVENT_COUNTS.clear()


def wrapper_event_meta(
    *,
    provider: str,
    api_style: str,
    model: str,
    finish_reason: str,
    wrapper_kind: str,
    action: str,
    content_len: int,
) -> dict[str, Any]:
    """一次 wrapper 事件的结构化元数据（无正文）· Structured event metadata.

    字段与 #256 acceptance criteria 对齐：``provider`` / ``api_style`` / ``model`` /
    ``finish_reason`` / ``wrapper_kind`` / ``action``（``stripped`` / ``retried`` /
    ``withheld``）。**只记长度与标签名**，绝不记原始正文、CoT 或 provider key。
    """
    return {
        "provider": provider or "",
        "api_style": api_style or "",
        "model": model or "",
        "finish_reason": finish_reason or "",
        "wrapper_kind": wrapper_kind or "",
        "action": action or "",
        "content_len": int(content_len or 0),
    }


def _result_channel_fields(result: dict[str, Any], llm_obj: Any) -> tuple[str, str]:
    """取本轮的 provider / api_style（只用于可观测性）· Provider channel fields.

    优先读适配器归一化结果里的 ``provider`` / ``api_style``（#256）；缺省 /
    测试替身没有这两个字段时再退回 LLM 实例属性（非字符串一律当空，避免
    替身对象的属性把日志写成 ``<MagicMock …>``）。
    """
    provider = result.get("provider")
    if not isinstance(provider, str) or not provider:
        dialect = getattr(llm_obj, "dialect", None)
        name = getattr(dialect, "name", "") if dialect is not None else ""
        provider = name if isinstance(name, str) else ""
    api_style = result.get("api_style")
    if not isinstance(api_style, str) or not api_style:
        style = getattr(llm_obj, "api_style", "")
        api_style = style if isinstance(style, str) else ""
    return provider or "", api_style or ""


def record_wrapper_event(meta: dict[str, Any], *, tool_turn: bool = False) -> None:
    """记一次 wrapper 事件：进程内计数 + 结构化日志行（无正文）."""
    key = "|".join(
        (
            str(meta.get("provider") or "unknown"),
            str(meta.get("wrapper_kind") or "unknown"),
            str(meta.get("action") or "unknown"),
            "tool_turn" if tool_turn else "text",
        )
    )
    _WRAPPER_EVENT_COUNTS[key] = _WRAPPER_EVENT_COUNTS.get(key, 0) + 1
    print(
        f"[loop] 🛡️ wrapper event: kind={meta.get('wrapper_kind')}, "
        f"action={meta.get('action')}, provider={meta.get('provider') or 'n/a'}, "
        f"api_style={meta.get('api_style') or 'n/a'}, "
        f"finish={meta.get('finish_reason') or 'n/a'}, "
        f"content_len={meta.get('content_len', 0)}, "
        f"turn={'tool' if tool_turn else 'text'}",
        flush=True,
    )


def malformed_text_retry_text() -> str:
    """畸形输出重试用的 steer 文案 · Steer prompt for the malformed-content retry.

    文案唯一真源在 ``locales/*.yaml``（``loop.malformed_text_retry``，运行时
    单语言），带 ``[framework-reminder]`` 来源前缀 —— 被识别为框架注入而不是
    用户输入。空文案 ⇒ 调用方不注入（绝不追加一条空消息）。
    """
    return _locales.t("loop.malformed_text_retry")


#: 最近一次空返回的 finish reason（``""`` = 未知 / 真·空）。
#: 给 :func:`empty_response_explanation` 区分两种病因 —— 与 ``_last_exit_reason``
#: 同层（模块级 / run 起点重置），依赖「单 worker 串行」这一网关前提。
_last_empty_finish_reason: str = ""

#: 最近一次 run 的**退出原因**（``None`` = 尚未跑过 run）。
#: 与 ``_last_interrupt_reason`` 同层（模块级 / run 起点重置）—— 依赖「单 worker 串行」
#: 这一网关前提，同进程内同一时刻只有一个 run。
#:
#: ⚠️ 并发安全的那一半在 :data:`_current_outcome`（ContextVar）：模块级量只给
#: 「旧签名 / 测试替身」兜底，真实调用方读 :func:`current_outcome` 或返回值。
_last_exit_reason: str | None = None

#: 当前**执行上下文**里最近一次 run 的结构化结局 · Per-context last outcome.
#:
#: 为什么用 ContextVar 而不是模块级量：网页通道在**两个线程**里并发跑轮次
#: （``web/server.py`` 的 ``create_task`` + ``run_in_executor``），模块级量会被
#: 另一个 run 覆盖 —— 表现为「A 的回复被盖上 B 的 ⏸ 信封」。ContextVar 按
#: 线程 / 任务隔离：同一 context 内读到的永远是**自己那次 run** 的结局。
_current_outcome: ContextVar["RunOutcome | None"] = ContextVar(
    "shepherd_current_run_outcome", default=None
)


def current_outcome() -> "RunOutcome | None":
    """当前执行上下文里最近一次 run 的结局（没有 → ``None``）· Per-context outcome.

    消费方：审计路径（``agent_loop_with_audit`` 只返回字符串）与需要「跑完再问
    一句结局」的调用方。**读它不会串台** —— 与 run 同线程 / 同任务。
    """
    return _current_outcome.get()


def reset_current_outcome() -> None:
    """清空当前上下文的结局（新 run 起点 / 收尾后）· Clear the per-context outcome."""
    _current_outcome.set(None)


def last_exit_reason() -> str | None:
    """最近一次 run 的退出原因（``EXIT_*`` 之一；未跑过 → ``None``）· Last exit reason.

    与 :func:`last_interrupt_reason` 的分工：后者只回答「是不是用户要求停下」，
    前者回答「这一轮是怎么结束的」—— 只有 ``EXIT_COMPLETED`` 才是「模型收尾了」，
    其余两种交回来的都是**中间态 / 部分结果**。

    ⚠️ **过渡通道，不是投递层的判据**（设计 docs/design/core-loop.md §十一）：
    模块级可变状态在**同进程并发**下会串台（网页通道用 ``create_task`` +
    ``run_in_executor`` 并发跑轮次，两个 run 互相覆盖）。投递层一律读
    :class:`RunOutcome` 的返回值；本函数只留给「注入的 agent_fn 是旧签名、
    没有返回值可读」的兼容路径与测试。
    """
    return _last_exit_reason


# ═══════════════════════════════════════════════════════
# 结构化结局 · Structured outcome（RunOutcome）
# ═══════════════════════════════════════════════════════
#
# 为什么要结构化：退出原因原来只存在**模块级全局量**（``_last_exit_reason`` /
# ``_last_content``）里，调用方「跑完再回头问一句」。单 worker 串行的旧前提一旦
# 被并发打破（网页通道），两个 run 就会互相覆盖对方结局 —— 表现为「A 的回复被
# 盖上 B 的 ⏸ 信封」这种最难复现的错投（设计 §六 第 1 条）。
#
# ⇒ loop **返回**结局对象，网关只读返回值；模块级全局量降级为「旧签名兼容通道」。


@dataclass
class RunOutcome:
    """一次 run 的结构化结局 · Structured outcome of one agent run.

    Attributes:
        text: 交回去的正文（``EXIT_COMPLETED`` 是最终回复；其余出口是**部分结果**）。
        exit_reason: ``EXIT_*`` 之一 —— 投递层据此决定「加不加 ✅、包不包信封」。
        tool_counts: 本轮**真正执行过**的工具计数（``{name: n}``）。异常出口用它
            生成「已完成工具摘要」；不是模型自述。
        remaining: 本轮结束时**还剩几轮预算**（0 = 已耗尽）。
        max_turns: 本次 run 的轮次预算（给信封文案用：「已用满 N 轮」）。
        finish_reason: **最后一轮**的 ``finish_reason``（空返回归因用：
            ``length`` ⇒ 输出预算被思考吃满，其余 ⇒ 真·空）。
        interrupted_reason: 显式中断的原因（未中断 ⇒ ``None``）。
        context_budget: 上下文预算闸的结构化记录（``estimated_tokens`` /
            ``max_tokens`` / ``context_length`` / ``window_source`` 等）；未触闸 ⇒ ``None``。
        stop_reason: ``STOP_*`` 之一 —— **谁让它停的**（不改 ``exit_reason`` 语义）：
            ``model_stop``（模型自己收尾）/ ``model_stop_after_tool_error``（上一批
            工具出错后模型就收了）/ ``max_turns_exhausted`` / ``context_budget`` /
            ``interrupted`` / ``other``。
        tool_failures: 本轮框架判定为**执行失败**（``Error executing tool`` 前缀）的
            工具调用次数（按模型顺序提交时计数，不受并行组完成次序影响）。
        last_tool_error: 最后一次失败的一行摘要（``工具名: 错误``，≤
            :data:`TOOL_ERROR_SUMMARY_MAX_CHARS` 字符）；未失败 ⇒ ``""``。
        tool_call_records: 本轮**真实**工具调用轨迹（``ToolCallRecord`` 列表，
            **只含本轮**）。空列表 = 本轮确实零工具调用（可证伪「无对应调用」）；
            ``None`` = 轨迹来源不可得（注入的旧签名替身 / 非标准注册表）——
            投递前的引用核验按这个三态分流（GitHub #366）。
    """

    text: str = ""
    exit_reason: str = EXIT_COMPLETED
    tool_counts: dict[str, int] = field(default_factory=dict)
    remaining: int = 0
    max_turns: int = 0
    finish_reason: str = ""
    interrupted_reason: str | None = None
    context_budget: dict[str, Any] | None = None
    stop_reason: str = STOP_MODEL_STOP
    tool_failures: int = 0
    last_tool_error: str = ""
    tool_call_records: list[Any] | None = None

    @property
    def is_abnormal(self) -> bool:
        """是否**异常出口**（预算耗尽 / 中断 / 空返回 / 空转熔断）· Abnormal exit?

        判据只认「不是正常收尾」—— 投递层据此决定是否走信封 + 跳过 ✅。
        """
        return self.exit_reason != EXIT_COMPLETED


def tool_summary_text(tool_counts: dict[str, int] | None) -> str:
    """把工具计数渲染成一行摘要（**事实**，不是模型自述）· Render tool counts.

    形如 ``read_file×12, terminal×3``（按名字排序，结果稳定便于对账）。
    空计数 ⇒ 空串（调用方据此**不拼**这一行，不留空标签）。
    """
    if not tool_counts:
        return ""
    return ", ".join(f"{name}×{n}" for name, n in sorted(tool_counts.items()))


# ══════════════════════════════════════════════════════════════════════
# 上下文预算闸 · Pre-call context budget gate（GitHub #148b）
# ══════════════════════════════════════════════════════════════════════
#
# 每次 ``llm.chat()`` 前估算 model-visible 载荷；``estimate + max_tokens >
# context_length`` ⇒ **不调用 provider**，以结构化异常出口退出并说明数字与来源。
#
# 为什么是「结构化拒绝」而不是就地压缩：现有 ContextCompressor 会摘掉中段并
# splice summary，对 reasoning replay / prompt cache 不友好（#151 正在评估）。
# 压缩后续另开单；本闸只保证「不把注定 400 的请求发出去」。
# （GitHub #333 起：循环内已有 in-loop 压缩入口 ``_InLoopCompressor``，在到达
#  本闸**之前**按同一份估算与阈值压历史；本闸保持 fail-closed —— 压不动 /
#  策略关 / 仍超限时依旧拒绝调用并结构化退出，绝不静默吞掉溢出。）
#
# 估算口径：``TokenBudget.estimate_tokens``（CJK 感知：ASCII 4 字符/token、
# CJK 1 字/token、其余 UTF-8 字节/4 向上取整 —— GitHub #615），对 system prompt
# + 整份 messages（含 tool_result / tool_calls 等嵌套 block）+ tool schemas
# **serialize**（``ensure_ascii=False``，不把中文转义成 uXXXX 抬高估算）后估算
# —— 是**上界近似**（JSON 键名/结构都计入，不会漏算嵌套字段），不是精确
# tokenizer。宁可早拒绝，不静默放过（窗口解析失败也 fail closed）。


@dataclass(frozen=True)
class ContextBudgetCheck:
    """一次调用前估算的结论 · Result of one pre-call budget estimate.

    Attributes:
        estimated_tokens: model-visible 输入估算（system + messages + tools）。
        max_tokens: 输出预算（先从窗口里扣掉的那部分）。
        context_length: 解析出的上下文窗口。
        overflow: ``estimated_tokens + max_tokens > context_length``。
        window_source: 窗口来源（``explicit`` / ``catalog`` / ``family`` / ``fallback``）。
        system_tokens: system prompt 部分估算。
        messages_tokens: 全部 messages（serialize 后）估算。
        tool_schemas_tokens: tool schemas（serialize 后）估算。
    """

    estimated_tokens: int
    max_tokens: int
    context_length: int
    overflow: bool
    window_source: str = ""
    system_tokens: int = 0
    messages_tokens: int = 0
    tool_schemas_tokens: int = 0

    def to_json(self) -> dict[str, Any]:
        """结构化记录（进 ``RunOutcome.context_budget`` / 审计摘要）."""
        return {
            "estimated_tokens": self.estimated_tokens,
            "max_tokens": self.max_tokens,
            "context_length": self.context_length,
            "overflow": self.overflow,
            "window_source": self.window_source,
            "system_tokens": self.system_tokens,
            "messages_tokens": self.messages_tokens,
            "tool_schemas_tokens": self.tool_schemas_tokens,
        }


@dataclass(frozen=True)
class RunContextBudget:
    """run 级一次性解析的窗口/输出预算 · Per-run resolved window + output budget.

    Attributes:
        ok: 解析是否成功；``False`` ⇒ 闸门 fail closed（拒绝调用并说明）。
        context_length: 生效窗口（解析失败时 0）。
        max_tokens: 输出预算（解析失败时 0）。
        window_source: 窗口来源（``explicit`` / ``catalog`` / ``family`` /
            ``fallback``；失败 ⇒ ``unresolved``）。
        window_detail: 来源的人话说明（诊断文案用）。
        error: 解析失败原因（``ok=False`` 时非空）。
        threshold_tokens: 压缩触发点（``context/window.py`` 唯一算子的产出；
            与预算闸共用同一份解析，**不自造阈值** —— GitHub #333）。
        compression_enabled: 压缩策略开关（``compression.enabled``；含
            ``enabled:false`` 与调参键并存的 conservative 口径）。``False`` ⇒
            回合内压缩一次都不调用。
        protect_last_n: 压缩至少要保留的近期轮次。
        target_ratio: 压缩后保留的近期尾部比例。
        disabled_reason: 策略被压掉的**原因码**（如 ``reasoning_replay``）；
            非空 ⇒ 回合内压缩绝不介入（保持原行为）。
    """

    ok: bool
    context_length: int
    max_tokens: int
    window_source: str = ""
    window_detail: str = ""
    error: str = ""
    threshold_tokens: int = 0
    compression_enabled: bool = False
    protect_last_n: int = 20
    target_ratio: float = 0.20
    disabled_reason: str | None = None


def _estimate_serialized_tokens(value: Any) -> int:
    """serialize 后用唯一 estimator 估算（上界近似）· Serialize then estimate.

    ``ensure_ascii=False``：中文原样保留，交给 CJK 感知的
    ``TokenBudget.estimate_tokens`` 计数（转义成 uXXXX 会把每字抬到约 1.5 token，
    压缩 / 闸门提前触发 —— GitHub #615）。序列化失败退回同一估算器。
    """
    if value is None or value == "" or value == [] or value == {}:
        return 0
    from ..context.budget import TokenBudget

    try:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        serialized = str(value)
    return TokenBudget.estimate_tokens(serialized)


def check_context_budget(
    messages: list[dict[str, Any]] | None,
    system_prompt: str | None,
    tool_schemas: list[dict[str, Any]] | None,
    *,
    context_length: int,
    max_tokens: int,
    window_source: str = "",
) -> ContextBudgetCheck:
    """估算 model-visible 载荷是否超出窗口 · Estimate load vs. window.

    Args:
        messages: 即将发给模型的完整 messages（含所有 block）。
        system_prompt: system prompt 文本（可为 ``None`` / 空串）。
        tool_schemas: 本次请求携带的 tool schemas（收尾轮省略工具 ⇒ ``None``）。
        context_length: 已解析出的上下文窗口。
        max_tokens: 输出预算（先占用窗口的那部分）。
        window_source: 窗口来源标签（写进诊断与结构化记录）。

    Returns:
        :class:`ContextBudgetCheck`；``overflow = estimated + max_tokens > context_length``。
    """
    system_tokens = (
        _estimate_serialized_tokens(system_prompt) if system_prompt else 0
    )
    messages_tokens = _estimate_serialized_tokens(messages)
    tool_schemas_tokens = _estimate_serialized_tokens(tool_schemas)
    estimated = system_tokens + messages_tokens + tool_schemas_tokens
    limit = int(context_length or 0)
    output_budget = int(max_tokens or 0)
    overflow = bool(limit > 0) and (estimated + output_budget > limit)
    return ContextBudgetCheck(
        estimated_tokens=estimated,
        max_tokens=output_budget,
        context_length=limit,
        overflow=overflow,
        window_source=window_source,
        system_tokens=system_tokens,
        messages_tokens=messages_tokens,
        tool_schemas_tokens=tool_schemas_tokens,
    )


def resolve_run_context_budget(config: dict[str, Any] | None) -> RunContextBudget:
    """每个 run 只解析一次窗口与输出预算 · Resolve window once per run.

    复用 :func:`shepherd.context.window.compression_policy`（唯一解析顺序：
    ``model.context_length`` → catalog → family → fallback 256k 带 source）。

    🔴 解析失败不吞掉：返回 ``ok=False``，调用方据此 fail closed（拒绝调用模型）。
    """
    raw: Any = config if isinstance(config, dict) else {}
    try:
        from ..context.window import compression_policy

        cfg: dict[str, Any] = raw
        model_cfg = raw.get("model")
        if isinstance(model_cfg, str) or (model_cfg is None and "model" in raw):
            # 手工构造 config（测试夹具）里 model 可能是裸字符串 —— 归一成模型块，
            # 让统一解析器能读到（不改变显式声明的解析顺序）。
            cfg = dict(raw)
            cfg["model"] = (
                {"default": model_cfg} if isinstance(model_cfg, str) else {}
            )
        policy = compression_policy(cfg)
        window = policy.window
        return RunContextBudget(
            ok=True,
            context_length=int(policy.context_length),
            max_tokens=int(policy.max_tokens),
            window_source=str(window.source),
            window_detail=str(window.describe()),
            # 压缩策略的其余字段（GitHub #333）：与预算闸同一份解析，
            # 回合内压缩直接用 —— 不在 loop 里自造阈值。
            threshold_tokens=int(policy.threshold_tokens),
            compression_enabled=bool(policy.enabled),
            protect_last_n=int(policy.protect_last_n),
            target_ratio=float(policy.target_ratio),
            disabled_reason=policy.disabled_reason,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed：解析失败 ⇒ 拒绝并说明
        return RunContextBudget(
            ok=False,
            context_length=0,
            max_tokens=0,
            window_source="unresolved",
            window_detail="",
            error=f"{type(exc).__name__}: {exc}",
        )


def context_overflow_text(check: ContextBudgetCheck) -> str:
    """上下文预算超限的用户可见拒绝说明 · Rejection notice for overflow."""
    return _locales.t(
        "loop.context_overflow_notice",
        estimated=str(check.estimated_tokens),
        max_tokens=str(check.max_tokens),
        context_length=str(check.context_length),
        window_source=check.window_source or "unknown",
    )


def context_budget_unresolved_text(budget: RunContextBudget) -> str:
    """窗口解析失败时的 fail-closed 说明 · Fail-closed notice."""
    return _locales.t(
        "loop.context_budget_unresolved",
        error=budget.error or "unknown",
    )


# ══════════════════════════════════════════════════════════════════════
# 回合内压缩 · In-loop compression（GitHub #333）
# ══════════════════════════════════════════════════════════════════════
#
# #333 的现场：``ContextBuilder.build()`` 只在 run **开始前** 压缩一次；长 run
# （实测 139 轮 / 146 次工具调用）从 ~70 轮起就越过 ``threshold_tokens``，却再也
# 没压过一次 —— 最后在预算闸上以 ``EXIT_CONTEXT_OVERFLOW`` 硬退出，32 分钟的
# 工作全丢。
#
# 这里补上**循环内**的压缩入口，口径全部复用 ``context/window.py`` 的
# ``compression_policy``（阈值 / 开关 / 保留轮次 / 目标比例）与预算闸同一份
# 估算（``check_context_budget``：system + messages + 本轮 tool schemas）：
#
#   · 策略关（``compression.enabled=false`` 或 ``disabled_reason`` 非空，如
#     ``reasoning_replay``）⇒ 一次都不调用压缩器，行为与改动前逐字一致；
#   · 每回合最多压缩一次；失败 / 无收益（after >= before）即封口（``blocked``），
#     绝不无限重试，也绝不吞掉溢出（溢出仍走 ``EXIT_CONTEXT_OVERFLOW``）；
#   · 两次尝试之间要求估算相对上次尝试增长 ≥25%（防每轮重复调用压缩器）；
#   · 摘要进 **system 提示尾段**（单一「历史摘要」区，多次压缩**合并保留**旧摘要），
#     不往 messages 里追加消息 —— 前缀缓存只动尾段一次；
#   · messages 只按 ``_keep_head_tail_turns`` 保留头 ``head`` 轮 + 尾
#     ``protect_last_n`` 轮（**整轮**保留 ⇒ tool_call / tool_result 配对不被拆散，
#     comparator 的 compression_legality / reverse_completeness 不变量不变）；
#   · 每次成功的压缩落 ``compression_batches`` 台账（规则 B 的合法裁剪证据）。
#
# 0.9.2 · #582（回合内动作账本）：候选按**当前用户回合边界**二分 ——
#   · **历史候选**照旧走 LLM 文本摘要（上面这些口径一条不变）；
#   · **回合内候选**（当前用户回合的工具轮次）**不**走文本摘要 —— 文本摘要按
#     ADR-A089 只取 content，工具为主的一轮摘要接近空、还被打上 ``[早期对话]``
#     标签，模型于是忘了自己刚做过的动作。改为**确定性动作账本**（一行一次调用：
#     序号 / 工具名 / 关键参数摘要 / ok-error-missing / 短结果摘要），注入
#     system 提示尾段的独立区块（``## 本轮已执行动作 · Current-turn action
#     ledger``），与「历史摘要」分别成段；没有账本时 system 提示与 0.9.1 逐字一致。
#   · 账本按 ``tool_use_id`` 去重、保持首次出现顺序，**只在预算检查通过、确认
#     应用之后**才提交（no-gain / 失败 / 构造异常 ⇒ 原 messages 与原账本）。

#: 压缩后保留的头部轮数（与 ContextBuilder 的 ``head=3`` 同口径）。
IN_LOOP_COMPRESS_HEAD_TURNS = 3

#: 两次 in-loop 压缩尝试之间要求的估算增长比例（防每轮重复调用压缩器）。
IN_LOOP_COMPRESS_GROWTH_RATIO = 1.25

#: 单次 run 的 in-loop 压缩尝试次数上限（安全阀；超过即封口并记录）。
IN_LOOP_COMPRESS_MAX_ATTEMPTS = 50

#: 每轮估算日志的打印阈值（相对上次打印的变化 >25% 才打一行，别刷屏）。
IN_LOOP_ESTIMATE_LOG_RATIO = 0.25

#: 「历史摘要」区的唯一标题（放在 system 提示**尾段**）。
_HISTORY_SUMMARY_HEADER = "## 历史摘要 · History summary\n"

#: 压缩器对「没什么可压」的两种固定回执（不是摘要）。
_COMPRESSOR_NOOP_SUMMARIES = ("(too short to compress)", "(no turns to compress)")


def _compose_history_summary(
    base_prompt: str | None, summary: str, ledger: str = ""
) -> str | None:
    """把单一「历史摘要」区 + 当前回合动作账本拼到 system 提示**尾段** · Tail.

    ``summary``（历史轮次的 LLM 文本摘要）与 ``ledger``（当前回合的确定性动作
    账本，0.9.2 · #582）**分别成段**，按「历史摘要 → 本轮动作账本」顺序排列；
    两者都为空 ⇒ 原样返回 ``base_prompt``（空串归一成 ``None``，保持「没有
    system 提示就传 ``system=None``」的既有形态 —— 没有回合内账本时输出与
    0.9.1 **逐字一致**）。多次压缩只改这一段，基础 system 提示一个字节都不动
    （前缀缓存友好）。
    """
    base = base_prompt or ""
    parts: list[str] = []
    if summary:
        parts.append(f"{_HISTORY_SUMMARY_HEADER}{summary}")
    if ledger:
        parts.append(str(ledger).rstrip("\n"))
    if not parts:
        return base or None
    tail = "\n\n".join(parts)
    if base:
        return f"{base}\n\n{tail}"
    return tail


def _latest_user_message_text(
    messages: list[dict[str, Any]] | None, fallback: str = ""
) -> str:
    """取最近一条 user 消息的文本（``compress_with_relevance`` 的相关度锚点）."""
    for msg in reversed(messages or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        if _is_tool_result_msg(msg):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            text = " ".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        else:
            text = str(content or "")
        if text.strip():
            return text.strip()[:500]
    return str(fallback or "")[:500]


def _turn_spans(
    messages: list[dict[str, Any]],
) -> list[tuple[int, int, list[dict[str, Any]]]]:
    """回合切分 + 每轮在 messages 里的 ``[start, end)`` 下标 · (start, end, turn).

    与 ``ContextCompressor._split_by_turns`` / ``_keep_head_tail_turns`` 同源
    （:func:`split_message_turns`：工具回合也算一轮）。
    """
    spans: list[tuple[int, int, list[dict[str, Any]]]] = []
    start = 0
    for turn_msgs in split_message_turns(messages):
        end = start + len(turn_msgs)
        spans.append((start, end, turn_msgs))
        start = end
    return spans


def _protected_log_tail_start(
    initial_messages: list[dict[str, Any]],
    protected_turns: int = 5,
) -> int:
    """压缩时不可裁的「日志保护区」起点下标 · Protected log-suffix start.

    checker 的 reverse_completeness（规则 C）要求**最近 5 轮日志消息**仍出现在
    模型请求里。日志消息 = runtime.db ``messages`` 表里的 user/assistant 文本消息
    （工具链不落库）；``initial_messages`` = run 开始时的 history + 当前用户消息。
    末尾那条 user 文本消息是当前用户消息（尚未落库，它本身也受保护），所以保护
    区要从它之前的第 ``protected_turns`` 个 user 文本消息算起。返回 0 = 整个前缀
    都受保护（轮次不足）。
    """
    starts = [
        i
        for i, m in enumerate(initial_messages)
        if m.get("role") == "user" and not _is_tool_result_msg(m)
    ]
    log_starts = starts[:-1] if starts else []
    if len(log_starts) <= protected_turns:
        return 0
    return log_starts[-protected_turns]


class _InLoopCompressor:
    """run 级 in-loop 压缩器 —— 每个 run 一个实例，状态只活在本次 run 内.

    0.9.2 · #582：被裁掉的候选按**当前用户回合边界**二分 —— **历史候选**
    （prior-turn）继续走 LLM 文本摘要（:meth:`ContextCompressor.compress_turns`）；
    **回合内候选**（in-turn）不走文本摘要，改为从被裁消息里确定性提取**动作
    账本**（:func:`build_in_turn_action_ledger`），与历史摘要分别成段注入 system
    提示尾段。

    Args:
        llm: 本 run 的 LLM 实例（摘要调用走它的 ``chat`` 接口，不另建客户端）。
        budget: :class:`RunContextBudget`（阈值 / 开关 / 保留轮次都来自它）。
        audit: 审计记录器（可无）。
        session_id: 会话 id（台账 / 审计用）。
        model_name: 模型名（审计用）。
        ctx: AgentContext（有则把压缩结果挂到 ``ctx.compression``，供 checker 落账）。
        protected_ids: 受保护区消息的对象 id 集合（checker 规则 C 的保护区：
            最近 5 轮日志消息 + 当前用户消息）；裁轮时**绝不丢弃**它们。
        current_turn_msg: run 起始那条用户消息（对象本身）。它的 ``id()`` 即
            「当前回合边界」：该消息所在的 span 及其后的所有 span 都属于当前
            用户回合。传 ``None`` ⇒ 没有边界信息 ⇒ 所有候选按历史处理（0.9.1
            行为，向后兼容直接构造的调用方）。
        reporter: 可选的 :class:`~shepherd.gateway.status.StatusReporter`（0.9.2 ·
            #601）。每次**确认应用**的压缩批次成功后经
            ``reporter.context_compressed(...)`` 发**一条**用户可见提示（飞书 =
            框架事件 post+md；CLI / journald = 状态行）。传 ``None`` ⇒ 不发
            （0.9.1 行为不变）；没有该方法 / 抛异常的 reporter 一律吞掉，绝不
            影响压缩结果、消息或回合（提示是旁路）。
    """

    def __init__(
        self,
        *,
        llm: Any,
        budget: RunContextBudget,
        audit: Any = None,
        session_id: str = "",
        model_name: str = "",
        ctx: Any = None,
        protected_ids: set[int] | None = None,
        current_turn_msg: dict[str, Any] | None = None,
        reporter: Any = None,
    ) -> None:
        self._llm = llm
        self._budget = budget
        self._audit = audit
        self._session_id = session_id
        self._model_name = model_name
        self._ctx = ctx
        self._reporter = reporter
        self._protected_ids: set[int] = set(protected_ids or ())
        #: run 起始用户消息（强引用持有 ⇒ 它的 ``id()`` 不会被回收复用）。
        self._current_turn_msg: dict[str, Any] | None = current_turn_msg
        #: 当前回合边界锚点（run 起始用户消息的对象 id；``None`` = 无边界信息）。
        self._current_turn_msg_id: int | None = (
            id(current_turn_msg) if current_turn_msg is not None else None
        )
        #: 成功压缩次数（写进日志行 / 审计）。
        self.count: int = 0
        #: 压缩器尝试次数（含无收益 / 跳过）。
        self.attempts: int = 0
        #: 封口：失败或无收益后本 run 不再尝试。
        self.blocked: bool = False
        #: 累积的「历史摘要」（多次压缩合并，不冲掉旧摘要）。
        self.summary: str = ""
        #: 已提交的回合内动作账本（按 tool_use_id 去重、保持首次出现顺序）。
        self._ledger: list[ActionLedgerEntry] = []
        #: 账本渲染文本（无账本 ⇒ 空串；system 提示据此决定是否注入新区块）。
        self._ledger_text: str = ""
        #: 上一次尝试时的估算（增长闸门锚点）。
        self._anchor_estimate: int | None = None
        self._compressor: Any = None

    @property
    def ledger_text(self) -> str:
        """已提交的动作账本渲染文本（无账本 ⇒ 空串）· Committed ledger block."""
        return self._ledger_text

    @property
    def ledger_entries(self) -> list[ActionLedgerEntry]:
        """已提交的动作账本条目（只读副本）· Committed ledger entries."""
        return list(self._ledger)

    # ── 判定 ─────────────────────────────────

    @property
    def enabled(self) -> bool:
        """压缩策略是否允许回合内压缩 · Is in-loop compression allowed?

        ``compression.enabled=false`` / ``disabled_reason`` 非空（如
        ``reasoning_replay``）/ 预算未解析 ⇒ ``False``（一次都不调用压缩器）。
        """
        return bool(
            self._budget.ok
            and self._budget.compression_enabled
            and not self._budget.disabled_reason
            and int(self._budget.threshold_tokens or 0) > 0
        )

    def should_attempt(self, estimated_tokens: int) -> bool:
        """这一轮该不该尝试压缩 · Should this turn attempt a compression?"""
        if not self.enabled or self.blocked:
            return False
        if self.attempts >= IN_LOOP_COMPRESS_MAX_ATTEMPTS:
            return False
        if estimated_tokens <= int(self._budget.threshold_tokens):
            return False
        if self._anchor_estimate is not None:
            floor = int(self._anchor_estimate * IN_LOOP_COMPRESS_GROWTH_RATIO)
            if estimated_tokens < floor:
                return False
        return True

    def _get_compressor(self) -> Any:
        """惰性构造 ``ContextCompressor`` —— 摘要调用复用本 run 的 ``llm``."""
        if self._compressor is None:
            from ..context.compressor import ContextCompressor

            llm = self._llm

            async def _summarize(messages: list[dict[str, Any]], system: str | None = None) -> str:
                result = await llm.chat(messages, tools=None, system=system)
                if isinstance(result, dict):
                    return str(result.get("content") or "")
                return str(result or "")

            self._compressor = ContextCompressor(
                _summarize,
                protected_recent_turns=max(1, int(self._budget.protect_last_n)),
                target_ratio=float(self._budget.target_ratio),
            )
        return self._compressor

    # ── 记账 ─────────────────────────────────

    def _record_batch(self, compress_result: Any) -> None:
        """把压缩批次落 ``compression_batches`` 台账（规则 B 的合法裁剪证据）.

        0.9.2 · #582：同一次落账带上动作账本的**两个守恒计数**
        （``dropped_tool_calls`` / ``accounted_tool_calls``），checker 的
        ``in_turn_tool_accounting`` 据此判等 —— 批次记录与计数不能分开写，
        否则 checker 有记录却读不到计数。
        """
        try:
            if self._ctx is not None:
                self._ctx.compression = compress_result
        except Exception:  # noqa: BLE001 - 记账失败不影响主流程
            pass
        logger_fn = getattr(self._audit, "log_compression_batch", None)
        if not callable(logger_fn):
            return
        try:
            logger_fn(
                session_id=self._session_id,
                compression_id=str(getattr(compress_result, "compression_id", "") or ""),
                turn_range=str(getattr(compress_result, "turn_range", "") or ""),
                summary_preview=str(getattr(compress_result, "summary", "") or "")[:200],
                dropped_tool_calls=int(
                    getattr(compress_result, "dropped_tool_calls", 0) or 0
                ),
                accounted_tool_calls=int(
                    getattr(compress_result, "accounted_tool_calls", 0) or 0
                ),
            )
        except Exception:  # noqa: BLE001
            pass

    def _notify_compressed(
        self,
        batch_result: Any,
        *,
        before_tokens: int,
        after_tokens: int,
        dropped_messages: int,
        dropped_tool_calls: int,
        accounted_tool_calls: int,
        ledger_entries: int,
    ) -> bool:
        """用户可见的「上下文已压缩」提示（0.9.2 · #601）· User-visible notice.

        **只**在确认应用之后调用（与 :meth:`_record_batch` 同点：messages / 摘要 /
        账本已提交）⇒ 每次成功压缩批次**恰好一条**；``no-gain`` / 摘要失败 / 账本
        构造异常 / 跳过 / 未达阈值都走不到这里。

        提示内容 = 结构化计数（批次 id / 前后估算词元 / 被裁消息数 / 被裁回合内
        工具调用数 / 账本条目数 / 轮次范围）；**不含**摘要正文、账本正文、工具
        参数或结果原文。

        旁路纪律：
        - 没有 reporter（``None``）⇒ 不发（0.9.1 行为不变）；
        - reporter 没有 ``context_compressed`` 方法（旧 / 自定义报告器）⇒ 不发；
        - reporter 抛异常 ⇒ 吞掉（提示发不出去，**绝不**影响已提交的压缩结果与
          回合）。

        Returns:
            ``True`` = 已交给 reporter 出口；``False`` = 没发 / 发出时抛了异常。
        """
        reporter = self._reporter
        if reporter is None:
            return False
        notify = getattr(reporter, "context_compressed", None)
        if not callable(notify):
            return False
        try:
            notify(
                compression_id=str(getattr(batch_result, "compression_id", "") or ""),
                before_tokens=int(before_tokens),
                after_tokens=int(after_tokens),
                dropped_messages=int(dropped_messages),
                dropped_tool_calls=int(dropped_tool_calls),
                accounted_tool_calls=int(accounted_tool_calls),
                ledger_entries=int(ledger_entries),
                turn_range=str(getattr(batch_result, "turn_range", "") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 提示是旁路：绝不影响压缩结果 / 回合
            print(
                f"[loop] ⚠️ compression notice not delivered: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
            return False
        return True

    def _record_decision(self, turn: int, summary: str, meta: dict[str, Any]) -> None:
        """审计决策（失败 / 无收益 / 封口等可观测记录）."""
        if self._audit is None:
            return
        try:
            self._audit.log_decision(
                session_id=self._session_id,
                turn_number=turn,
                decision_type="in_loop_compression",
                summary=summary,
                context_snapshot=json.dumps(meta, ensure_ascii=True, sort_keys=True),
                model_name=self._model_name,
            )
        except Exception:  # noqa: BLE001
            pass

    # ── 当前回合边界（0.9.2 · #582）──────────

    def _in_turn_span_index(
        self, spans: list[tuple[int, int, list[dict[str, Any]]]]
    ) -> int | None:
        """当前用户回合的第一个 span 下标 · First span of the current user turn.

        run 起始用户消息所在 span 及其后的**所有** span 都属于当前回合（run 中途
        注入的 nudge / steer 也是 user 角色，但**不能**把同一用户回合切成两半 ——
        所以边界只认 run 起始那条消息的对象标识，不认「最后一条 user 文本」）。
        没有边界信息（或那条消息已不在 messages 里）⇒ ``None``：所有候选按历史
        处理（0.9.1 行为；直接构造压缩器的调用方不受影响）。
        """
        if self._current_turn_msg_id is None:
            return None
        for idx, (_start, _end, turn_msgs) in enumerate(spans):
            if any(id(m) == self._current_turn_msg_id for m in turn_msgs):
                return idx
        return None

    # ── 账本 / 批次结果 ──────────────────────

    def _commit_ledger(
        self, fresh: list[ActionLedgerEntry]
    ) -> tuple[list[ActionLedgerEntry], str]:
        """把本次新裁掉的条目按 tool_use_id 去重后追加并续编序号（**不落库**）.

        只返回候选账本、不修改 ``self`` —— 调用方在预算检查通过、确认应用之后才
        提交（no-gain / 失败 / 异常时保持原账本，不能「messages 没变账本变了」）。
        去重口径：保持首次出现顺序，旧条目不动、新条目续编 ``#n``。
        """
        known = {e.tool_use_id for e in self._ledger}
        candidate: list[ActionLedgerEntry] = list(self._ledger)
        for entry in fresh:
            if entry.tool_use_id in known:
                continue
            known.add(entry.tool_use_id)
            entry.seq = len(candidate) + 1
            candidate.append(entry)
        return candidate, render_action_ledger(candidate)

    def _batch_result(
        self,
        *,
        compress_result: Any,
        dropped_msgs: list[dict[str, Any]],
        ledger_text: str,
        dropped_calls: int,
        accounted_calls: int,
    ) -> CompressionResult:
        """本批次的压缩结果（含回合内账本守恒计数）· Batch result with counts."""
        if isinstance(compress_result, CompressionResult):
            # 历史候选走过 LLM 摘要 ⇒ 复用它的结果，只补上两个守恒计数
            compress_result.dropped_tool_calls = int(dropped_calls)
            compress_result.accounted_tool_calls = int(accounted_calls)
            return compress_result
        return make_ledger_batch_result(
            original_tokens=_estimate_serialized_tokens(dropped_msgs),
            compressed_tokens=_estimate_serialized_tokens(ledger_text),
            dropped_tool_calls=dropped_calls,
            accounted_tool_calls=accounted_calls,
        )

    # ── 主入口 ───────────────────────────────

    async def maybe_compress(
        self,
        *,
        turn: int,
        messages: list[dict[str, Any]],
        system_base: str | None,
        turn_tools: list[dict[str, Any]] | None,
        check: ContextBudgetCheck,
        fallback_latest: str = "",
    ) -> tuple[list[dict[str, Any]], str, ContextBudgetCheck | None]:
        """本回合尝试一次回合内压缩 · Try one in-loop compression this turn.

        候选按当前用户回合边界二分（0.9.2 · #582）：

        * **历史候选**（prior-turn）⇒ 继续走 :meth:`ContextCompressor.compress_turns`
          的 LLM 文本摘要（0.9.1 行为不变）；
        * **回合内候选**（in-turn）⇒ 不走文本摘要，改为确定性**动作账本**；只有
          回合内候选时**跳过摘要 LLM 调用**（不得因为 ``new_summary`` 为空就放弃
          压缩）。

        Returns:
            ``(messages, summary, post_check)``：未压缩 ⇒ ``post_check=None`` 且
            ``messages`` 原样（账本也不动）；压缩生效 ⇒ 新的 messages / 新摘要 /
            压缩后估算。账本渲染文本走 :attr:`ledger_text`。
        """
        estimated = int(check.estimated_tokens or 0)
        if not self.should_attempt(estimated):
            return messages, self.summary, None

        # ``protect_last_n`` 的文档语义是**消息条数**（不是人类轮次）；按整轮换算，
        # 并受 Hermes 同款尾部 token 预算（窗口 2.5%，10K..25K）封顶，避免 20 条
        # 巨型 tool_result 把尾部撑爆。
        tail = max(
            1,
            tail_turn_count(
                messages,
                min_messages=max(1, int(self._budget.protect_last_n)),
                max_tail_tokens=tail_token_budget(self._budget.context_length),
            ),
        )
        spans = _turn_spans(messages)
        self.attempts += 1
        self._anchor_estimate = estimated

        # 裁剪区 = head 轮之后、tail 轮之前 —— 与
        # ``_keep_head_tail_turns(messages, head=3, tail=protect_last_n)`` 同一
        # 头尾策略（整轮保留 ⇒ tool_call/tool_result 成对不拆）；唯一附加：
        # **含日志保护区消息的轮次一律不裁**（checker 规则 C
        # reverse_completeness 要求最近 5 轮日志消息仍在请求里）。
        in_turn_start = self._in_turn_span_index(spans)
        prior_candidates: list[list[dict[str, Any]]] = []
        in_turn_candidates: list[list[dict[str, Any]]] = []
        drop_idx: set[int] = set()
        for idx in range(IN_LOOP_COMPRESS_HEAD_TURNS, len(spans) - tail):
            start, end, turn_msgs = spans[idx]
            if any(id(m) in self._protected_ids for m in turn_msgs):
                continue
            drop_idx.update(range(start, end))
            if in_turn_start is not None and idx >= in_turn_start:
                in_turn_candidates.append(turn_msgs)
            else:
                prior_candidates.append(turn_msgs)
        if not prior_candidates and not in_turn_candidates:
            # 轮次还不足 head+tail（或可裁区全在保护区内）⇒ 压了也删不掉任何
            # 消息：不调用压缩器；锚点已挪到今天，下次需 +25% 增长再试。
            return messages, self.summary, None

        # ── 回合内候选 → 确定性动作账本（**不过** LLM 文本摘要）──────────────
        # 先建账本（纯确定性、不花 token）：形状异常就当场停手，**不调用**摘要
        # 模型，也不裁剪任何候选。
        fresh_entries: list[ActionLedgerEntry] = []
        dropped_ids: list[str] = []
        dropped_calls = 0
        accounting = False
        if in_turn_candidates:
            try:
                fresh_entries, dropped_ids = build_in_turn_action_ledger(in_turn_candidates)
            except Exception as exc:  # noqa: BLE001 - 形状异常：不裁剪、不丢条目
                print(
                    f"[loop] ⚠️ in-turn action ledger build failed at turn {turn}: "
                    f"{type(exc).__name__}: {exc} — in-turn turns kept, no compression",
                    flush=True,
                )
                self._record_decision(
                    turn,
                    f"Turn {turn}: in-turn action ledger build failed "
                    f"({type(exc).__name__}) — in-turn candidates kept, messages unchanged",
                    {
                        "turn": turn,
                        "error": type(exc).__name__,
                        "in_turn_candidates": len(in_turn_candidates),
                        "estimated_tokens": estimated,
                    },
                )
                return messages, self.summary, None
            dropped_calls = len(dropped_ids)
            accounting = True

        # ── 历史候选 → 既有 LLM 文本摘要（唯一会调用摘要模型的路径）────────
        new_summary = ""
        compress_result: Any = None
        if prior_candidates:
            try:
                compress_result = await self._get_compressor().compress_turns(
                    prior_candidates,
                    _latest_user_message_text(messages, fallback_latest),
                )
            except Exception as exc:  # noqa: BLE001 - 压缩失败不挡主流程，也不重试
                self.blocked = True
                print(
                    f"[loop] ⚠️ in-loop compression failed at turn {turn}: "
                    f"{type(exc).__name__}: {exc} — no retry this run",
                    flush=True,
                )
                self._record_decision(
                    turn,
                    f"Turn {turn}: in-loop compression failed "
                    f"({type(exc).__name__}) — blocked for the rest of the run",
                    {"turn": turn, "error": type(exc).__name__, "estimated_tokens": estimated},
                )
                return messages, self.summary, None

            new_summary = str(getattr(compress_result, "summary", "") or "").strip()
            if new_summary in _COMPRESSOR_NOOP_SUMMARIES:
                new_summary = ""
            if not new_summary:
                # 历史候选没有被摘要覆盖 ⇒ 不能丢它们（保持 0.9.1 行为）
                return messages, self.summary, None

        trimmed = [m for i, m in enumerate(messages) if i not in drop_idx]
        candidate_ledger, candidate_ledger_text = self._commit_ledger(fresh_entries)
        # 被裁的回合内调用里，账本真的覆盖到的数量（供 checker 守恒校验）
        ledgered_ids = {e.tool_use_id for e in candidate_ledger}
        accounted_calls = (
            sum(1 for call_id in dropped_ids if call_id in ledgered_ids)
            if accounting
            else 0
        )

        if not new_summary and not candidate_ledger_text:
            # 既没有历史摘要也没有任何动作可记 ⇒ 丢掉这些消息就是无声丢记忆。
            if in_turn_candidates:
                self._record_decision(
                    turn,
                    f"Turn {turn}: in-turn candidates produced neither summary "
                    f"nor action ledger — messages unchanged",
                    {
                        "turn": turn,
                        "in_turn_turns": len(in_turn_candidates),
                        "estimated_tokens": estimated,
                    },
                )
            return messages, self.summary, None

        merged = (
            f"{self.summary}\n\n{new_summary}"
            if (self.summary and new_summary)
            else (new_summary or self.summary)
        )
        # 历史摘要 → 本轮动作账本，分别成段（没有账本时与 0.9.1 逐字一致）
        candidate_system = _compose_history_summary(
            system_base, merged, candidate_ledger_text
        )
        after_check = check_context_budget(
            trimmed,
            candidate_system,
            turn_tools,
            context_length=self._budget.context_length,
            max_tokens=self._budget.max_tokens,
            window_source=self._budget.window_source,
        )
        after = int(after_check.estimated_tokens or 0)
        if after >= estimated:
            # 无收益（摘要 + 账本 + 保留的头尾不比原文小）⇒ 不应用、封口、记录。
            # 账本**不提交**（保持原账本；不能「messages 没变但账本变了」）。
            self.blocked = True
            print(
                f"[loop] ⚠️ in-loop compression at turn {turn} yielded no gain "
                f"(before={estimated} after={after}) — blocked for the rest of the run",
                flush=True,
            )
            self._record_decision(
                turn,
                f"Turn {turn}: in-loop compression no gain "
                f"(before={estimated}, after={after}) — blocked for the rest of the run",
                {
                    "turn": turn,
                    "before": estimated,
                    "after": after,
                    "threshold": int(self._budget.threshold_tokens),
                    "in_turn_calls": dropped_calls,
                    "ledger_entries": len(candidate_ledger),
                },
            )
            return messages, self.summary, None

        # ── 确认应用：messages / 摘要 / 账本 / 批次台账一起提交 ─────────────
        self.count += 1
        self.summary = merged
        self._ledger = candidate_ledger
        self._ledger_text = candidate_ledger_text
        self._anchor_estimate = after
        batch_result = self._batch_result(
            compress_result=compress_result,
            dropped_msgs=[messages[i] for i in sorted(drop_idx)],
            ledger_text=candidate_ledger_text,
            dropped_calls=dropped_calls,
            accounted_calls=accounted_calls,
        )
        self._record_batch(batch_result)
        # 0.9.2 · #601：确认应用后发**一条**用户可见提示（与 _record_batch 同点）。
        # 旁路：reporter 缺失 / 抛异常都不影响已提交的压缩结果与回合；no-gain /
        # 摘要失败 / 账本构造异常 / 跳过 / 未达阈值走不到这里（发不出的一条都不发）。
        self._notify_compressed(
            batch_result,
            before_tokens=estimated,
            after_tokens=after,
            dropped_messages=len(drop_idx),
            dropped_tool_calls=dropped_calls,
            accounted_tool_calls=accounted_calls,
            ledger_entries=len(candidate_ledger),
        )
        print(
            f"[loop] 🗜️ in-loop compression #{self.count} at turn {turn}: "
            f"before={estimated} → after={after} tokens "
            f"(threshold={self._budget.threshold_tokens}, "
            f"protect_last_n={tail}, messages={len(messages)}→{len(trimmed)}"
            + (
                f", in_turn_calls={dropped_calls}, "
                f"ledger_entries={len(candidate_ledger)}"
                if dropped_calls
                else ""
            )
            + ")",
            flush=True,
        )
        self._record_decision(
            turn,
            f"Turn {turn}: in-loop compression #{self.count} "
            f"before={estimated} after={after} "
            f"threshold={self._budget.threshold_tokens}",
            {
                "turn": turn,
                "before": estimated,
                "after": after,
                "threshold": int(self._budget.threshold_tokens),
                "compression_count": self.count,
                "messages_before": len(messages),
                "messages_after": len(trimmed),
                "turn_range": str(getattr(batch_result, "turn_range", "") or ""),
                "in_turn_calls": dropped_calls,
                "accounted_tool_calls": accounted_calls,
                "ledger_entries": len(candidate_ledger),
            },
        )
        return trimmed, self.summary, after_check


def empty_reply_text(
    exit_reason: str | None,
    finish_reason: str = "",
    *,
    stop_reason: str = "",
    tool_count: int = 0,
) -> str:
    """空回复的**唯一真源**（四种病因分开文案）· Single source for an empty reply.

    🔴 合并了两套说法：``commands.empty_response``（「模型返回空内容」）与
    :func:`empty_response_explanation`。两种说法并存时，**预算耗尽**会被说成
    「模型返回空内容」—— 归因错误，用户据此做的下一步也是错的。

    四种病因 · Four causes:
      · ``EXIT_MAX_TURNS_EXHAUSTED`` ⇒ **轮次预算耗尽**（本轮没跑完，不是模型空手）；
      · ``EXIT_EMPTY_CONTENT`` + ``stop_reason == model_malformed_text_only``
        ⇒ 模型把推理文本 / 伪工具调用 XML 当正文返回（GitHub #191）—— 不是
        空手，也不是正常答复，原始畸形文本被拒交付 ⇒ 这一句替代空白；
        再按「本轮是否已执行过工具」（``tool_count``，GitHub #286）分叉：
        已执行过就**不能**说「intended work did not run」——那句是假话，
        应让用户核对已生效的部分并回复「继续」补完结论；
      · ``EXIT_EMPTY_CONTENT`` + ``finish_reason == "length"`` ⇒ 输出预算被思考吃满；
      · 其余空返回 ⇒ 真·空。

    文案唯一真源在 ``locales/*.yaml``（运行时单语言）。
    非空返回与正常收尾 ⇒ 空串（正常回合的投递路径**逐字不变**）。
    """
    if exit_reason == EXIT_MAX_TURNS_EXHAUSTED:
        return _locales.t("loop.max_turns_no_text")
    if exit_reason == EXIT_EMPTY_CONTENT:
        if stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY:
            if (tool_count or 0) > 0:
                return _locales.t(
                    "loop.malformed_text_only_after_tools",
                    tool_count=str(tool_count),
                )
            return _locales.t("loop.malformed_text_only")
        key = (
            "loop.empty_budget_exhausted"
            if finish_reason == FINISH_LENGTH
            else "loop.empty_genuine"
        )
        return _locales.t(key)
    return ""


def closeout_nudge_text() -> str:
    """预留收尾轮的框架消息 · Framework nudge for the reserved close-out turn.

    与末段提醒同一条纪律：文案在 ``locales/*.yaml``（``loop.closeout_nudge``），
    带 ``[framework-reminder]`` 来源前缀 ⇒ 被识别为框架注入而不是用户输入。
    空文案 ⇒ 调用方不注入（绝不追加一条空消息）。
    """
    return _locales.t("loop.closeout_nudge")


def abnormal_exit_envelope(
    exit_reason: str,
    text: str = "",
    tool_counts: dict[str, int] | None = None,
    *,
    max_turns: int = 0,
) -> str:
    """给**异常出口**包一层如实信封 · Honest envelope for abnormal exits.

    🔴 为什么必须换掉 ✅：预算耗尽 / 中断交回来的是**中途叙述**，盖上完成标识等于
    对用户撒谎（「跑崩了却盖了一个 ✅」，GitHub #17 的主结论）。信封做三件事：
      ① 第一行就说清结局（⏸ 轮次预算耗尽 / ⏹ 已停止），**不出现 ✅**；
      ② 附带**已完成工具摘要**（来自 ``tool_counts``，是本轮真实动作）；
      ③ 给出可执行的下一步（回复「继续」用新预算接着跑）。
    正文原样附在 ``---`` 之后 —— 不裁剪、不改写模型留下的话。

    Args:
        exit_reason: ``EXIT_*``；``EXIT_COMPLETED`` 或未知值 ⇒ 返回空串
            （调用方据此走**原来那条**投递路径，零回归）。
        text: 模型留下的部分结果（可为空）。
        tool_counts: 本轮真正执行过的工具计数。
        max_turns: 本次 run 的轮次预算（``exit_max_turns_notice`` 的插值）。

    Returns:
        信封文本；未命中异常出口 ⇒ ``""``。
    """
    if exit_reason == EXIT_MAX_TURNS_EXHAUSTED:
        header_lines = [
            _locales.t("loop.exit_max_turns_notice", max_turns=str(max_turns or 0))
        ]
    elif exit_reason == EXIT_INTERRUPTED:
        header_lines = [_locales.t("loop.exit_interrupted_notice")]
    elif exit_reason == EXIT_CONTEXT_OVERFLOW:
        header_lines = [_locales.t("loop.exit_context_overflow_notice")]
    else:
        return ""

    summary = tool_summary_text(tool_counts)
    if summary:
        header_lines.append(_locales.t("loop.tool_summary_line", tools=summary))
    if exit_reason == EXIT_MAX_TURNS_EXHAUSTED:
        # 只有预算耗尽可能「续跑」；中断是用户主动叫停，不该催他继续。
        header_lines.append(_locales.t("loop.exit_continue_hint"))

    body = (text or "").strip()
    if not body and exit_reason == EXIT_MAX_TURNS_EXHAUSTED:
        # 零文字预算耗尽：正文用与空回复同一句真源文案（说的是「轮次耗尽」，
        # 不是「模型返回空内容」）—— 绝不把空串交给投递层。
        body = empty_reply_text(exit_reason)

    header = "\n".join(header_lines)
    return f"{header}\n\n---\n\n{body}" if body else header


def empty_response_explanation() -> str:
    """空返回的用户可见解释句 · User-visible explanation for an empty run.

    🔴 存在的理由：「这一轮什么都没有」在用户侧不能是**空白** —— 空白既说不出
    病因（预算被思考吃满？真·空返回？轮次耗尽？），也让人没法决定下一步。
    消费方（网关投递层）在**回复为空**且本函数返回非空时，用这句话替代空白。

    薄封装：判据与文案都在 :func:`empty_reply_text`（单一真源），这里只把模块级
    的「最近一次 run」状态喂进去 —— 供**旧签名调用方**（没有 RunOutcome 可读）
    使用。正常收尾一律返回空串 ⇒ 正常回合的投递路径**逐字不变**（零回归）。
    """
    return empty_reply_text(_last_exit_reason, _last_empty_finish_reason)


def _poll_interrupt(provider: Any) -> str | None:
    """在检查点轮询中断请求 · Poll an interrupt request at a checkpoint.

    返回非空字符串 = 请求中断（内容是原因，进日志与审计）；``None`` = 没有请求。
    provider 抛异常**绝不影响 run**（与 steer 供给同款：可观测性问题不得让任务
    半途崩掉）；provider 返回非字符串真值 → 归一到 ``user_request``。
    """
    if provider is None:
        return None
    try:
        reason = provider()
    except Exception as exc:
        print(f"[interrupt] ⚠️ provider failed: {exc}", flush=True)
        return None
    if not reason:
        return None
    if isinstance(reason, str):
        return reason
    return "user_request"


# ── 运行中任务进度上报 · In-flight progress hook ────────────────────────
# 网关在忙碌回执里要显示「status: 5 min elapsed, iteration 3/10, running: read_file」
# （设计 docs/design/message-reliability.md A 档）。进度只在 loop 里知道，
# 所以留一个**模块级单向钩子**：网关注册，loop 只负责上报。
# 钩子异常被吞掉 —— 进度上报绝不影响主流程（advisory, never blocks）。

_progress_hook: Any = None


def set_progress_hook(hook: Any) -> None:
    """注册进度上报钩子（``hook(dict)``）· Register the progress sink.

    传 ``None`` 注销。单实例网关下一个进程只注册一个（模块级，与 reporter 同层）。
    """
    global _progress_hook
    _progress_hook = hook


def _emit_progress(**fields: Any) -> None:
    """上报一次进度（失败静默）· Emit progress, never raise."""
    hook = _progress_hook
    if hook is None:
        return
    try:
        hook(fields)
    except Exception as exc:  # pragma: no cover - 上报失败不影响主流程
        print(f"[steer] ⚠️ progress hook failed: {exc}", flush=True)


def sweep_background_notifications() -> str:
    """后台任务的**主动**通知（Agent 循环每轮边界调一次）· Active sweep.

    设计 §5.2 纪律 2「完成 / 失败必须可见」的**主动那一半**：

      · ``process(action="wait")`` 是**被动**的 —— 调用方得先来问；
      · 本函数是**主动**的 —— 每轮边界扫一遍句柄表，于是「后台任务结束了」
        不必等到下一次工具交互才可见。

    两条路**同时**发（缺一条都算没做到「可见」）：

      · 人类侧：句柄层内部经 :mod:`shepherd.tools.proc_notify` 的 sink 投递
        （成功 ⇒ 工具消息组；失败 / 失联 ⇒ 必达通道）；
      · 模型侧：本函数把文本返回给调用方注入上下文 —— 模型下一轮就能看到
        「我刚起的那个任务已经失败了」，而不是傻等或盲重跑。

    Returns:
        本轮新产生的通知文本块（无 ⇒ ``""``）。**绝不抛异常** ——
        通知层绝不是主通路的前提（sweep 坏了最多是「通知晚一轮」）。
    """
    try:
        from ..tools import proc_registry

        texts = proc_registry.get_registry().sweep()
    except Exception as exc:  # noqa: BLE001 - 通知失败绝不杀 run
        print(f"[proc] ⚠️ background sweep failed (通知晚一轮): {exc}", flush=True)
        return ""
    if not texts:
        return ""
    return (
        "🔔 后台任务通知 · background task notifications\n"
        "（这些任务由你之前用 `terminal(background=True)` 起，现已结束 —— "
        "**不必**再去 poll；要细节用 `process(action=\"log\", …)`）\n\n"
        + "\n\n".join(texts)
    )


@dataclass
class _HookedToolResult:
    """一次「带 Hook」的工具调用结果 · Result of one hook-aware tool call."""

    text: str
    blocked: bool = False
    elapsed_ms: float = 0.0


@dataclass
class _ToolCallOutcome:
    """一次工具调用在模型顺序提交阶段需要的一切 · Per-call commit payload."""

    text: str
    elapsed_ms: float = 0.0
    blocked: bool = False
    report_tool: bool = False
    note_guard: bool = True
    #: 框架判定为执行失败（与 :func:`_tool_result_status` 同一判据）。
    failed: bool = False
    #: 失败时的一行截断摘要（工具名 + 错误；成功为空串）。
    error_summary: str = ""


def _tool_result_status(result: Any) -> tuple[str, str]:
    """工具结果的状态归类（给 post hook 载荷用）· Status/error_type for post hooks.

    只有框架自己合成的执行失败串才有确定形状（``Error executing tool 'x': …``）；
    其余一律按 ``ok`` 处理 —— 不替工具猜它内部发生了什么。
    """
    if isinstance(result, str) and result.startswith("Error executing tool "):
        return "error", "tool_error"
    return "ok", ""


async def _execute_tool_with_hooks(
    hook_runner: HookRunner,
    registry: ToolRegistry,
    name: str,
    params: dict[str, Any],
    *,
    turn: int,
    call_id: str = "",
    on_start: Any = None,
    sequencer: ToolCallSequencer | None = None,
    order_index: int = 0,
) -> _HookedToolResult:
    """**唯一**工具执行入口 —— pre 守卫 → 执行 → post 审计 · Sole hook-aware entry.

    所有模型发起的工具调用都必须走这里（``core/loop.py`` 两个分支统一）：

    ① ``pre_tool_call`` 返回 ``block`` ⇒ **不执行**工具，返回明确阻断文本；
       ``on_start``（人类可见的「正在执行 X」播报）也**不调用** —— 被阻断的
       调用没有发生，播报它就是不实播报。
    ② 执行工具（计时只算工具本体，不含 Hook 开销）。
    ③ ``post_tool_call`` 只做观测：**永远不改变**工具结果。

    Hook 关闭时（``enabled: false`` / 未配置）``HookRunner`` 是 no-op，
    本函数行为与接入前逐字一致。

    并行组（``sequencer`` 非 ``None``，docs/design/tool-call-scheduling.md）：
    pre hook / on_start 在 STAGE_PRE_HOOK 内按模型顺序串行；registry 的前置
    门禁与审计落痕分别在 STAGE_PRE_EXEC / STAGE_POST_EXEC 串行（由
    :class:`RegistryOrderFence` 驱动）；post hook 在 STAGE_POST_HOOK 串行。
    **只有工具主体（dispatch + handler）在阶段之间真正重叠**。
    """
    if sequencer is not None:
        await sequencer.wait(STAGE_PRE_HOOK, order_index)
    try:
        try:
            decision = await hook_runner.pre_tool_call(
                tool_name=name, tool_input=params, turn=turn, call_id=call_id
            )
            if decision.action == "block":
                text = f"Hook {decision.hook_id or '?'} blocked tool {name}: {decision.message}".strip()
                print(f"[hooks] ⛔ {text}", file=sys.stderr, flush=True)
                if sequencer is not None:
                    # 阻断调用不会经过 execute / post hook：解开它占的顺序位。
                    await sequencer.abort(order_index)
                return _HookedToolResult(text=text, blocked=True, elapsed_ms=0.0)

            if on_start is not None:
                try:
                    on_start()
                except Exception as exc:  # noqa: BLE001 - 播报层坏掉不得挡住工具执行
                    print(
                        f"[hooks] ⚠️ tool-start callback failed (ignored): {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
        finally:
            if sequencer is not None:
                await sequencer.done(STAGE_PRE_HOOK, order_index)

        started = time.time()
        _exec_kwargs: dict[str, Any] = {}
        if sequencer is not None:
            _exec_kwargs["order_fence"] = RegistryOrderFence(sequencer, order_index)
        result = await registry.execute(name, params, **_exec_kwargs)
        elapsed_ms = (time.time() - started) * 1000

        if sequencer is not None:
            await sequencer.wait(STAGE_POST_HOOK, order_index)
        try:
            status, error_type = _tool_result_status(result)
            await hook_runner.post_tool_call(
                tool_name=name,
                tool_input=params,
                result=result,
                duration_ms=elapsed_ms,
                status=status,
                error_type=error_type,
                turn=turn,
                call_id=call_id,
            )
        except Exception as exc:  # noqa: BLE001 - 审计层永不影响工具结果
            print(
                f"[hooks] ⚠️ post hook dispatch failed (ignored): {exc}",
                file=sys.stderr,
                flush=True,
            )
        finally:
            if sequencer is not None:
                await sequencer.done(STAGE_POST_HOOK, order_index)

        return _HookedToolResult(text=result, elapsed_ms=elapsed_ms)
    except BaseException:
        # 异常路径必须解开本调用占的所有顺序位，否则后面排队的调用会永久等待。
        if sequencer is not None:
            await sequencer.abort(order_index)
        raise


async def _agent_loop_outcome_impl(
    user_message: str,
    config: dict[str, Any],
    registry: ToolRegistry | None = None,
    *,
    loader: SkillLoader | None = None,
    profile: str | None = None,
    session_history: list[dict[str, str]] | None = None,
    ctx: AgentContext | None = None,
    reporter: Any = None,
    session_id: str = "",
    steer_text: str | None = None,
    steer_provider: Any = None,
    interrupt_provider: Any = None,
    summary_wake: dict[str, Any] | None = None,
    identity: Any = None,
) -> RunOutcome:
    """Run a multi-turn agent interaction with tool calling.

    Registers the built-in tools (read_file, write_file, terminal), then
    loops up to the effective max turns —— resolved by
    :func:`resolve_max_turns` (``runtime.max_turns`` → ``max_turns`` →
    built-in default), calling the LLM and executing any
    tool calls the model returns.  When the model emits text without tool
    calls the loop stops and the text is returned.

    🔴 **返回结构化结局**（:class:`RunOutcome`），不是裸字符串：投递层要按
    ``exit_reason`` 分流（正常收尾才加 ✅，预算耗尽 / 中断走信封），而模块级
    ``last_exit_reason()`` 在同进程并发下会串台。需要旧签名的调用方用薄封装
    :func:`agent_loop`。

    Audit logging (Tier 2 + Tier 3) is performed if an AuditLogger is
    available through the registry.

    Args:
        user_message: The user input read from stdin.
        config: Parsed config.yaml as a dict (model, base_url, max_turns, etc.).
            The effective turn budget is read from ``runtime.max_turns`` with a
            top-level ``max_turns`` fallback —— see :func:`resolve_max_turns`.
        registry: Optional ToolRegistry.  If not provided, a new one is
            created and populated with the built-in tools.
        loader: Optional SkillLoader pre-loaded with skills.  When provided,
            matching skills are injected into the system prompt before the
            first LLM call.
        session_history: Optional list of previous messages (each with
            ``role`` and ``content`` keys) to prepend before the current
            user message, for session resumption.
        ctx: Optional AgentContext from ContextBuilder.build(). When
            provided, ``ctx.full_system`` is used as the system prompt
            (bypassing internal SOUL/skill loading) and ``ctx.messages``
            is prepended as history.
        steer_text: Optional one-shot mid-turn user message (§4.6). Wrapped
            with the OUT-OF-BAND markers and appended to the last
            ``tool_result`` block of the next turn — injected at most once.
        steer_provider: Optional zero-arg callable polled **each turn**; it
            returns a mid-turn user message (or ``None``). Used by the
            gateway, which may receive several follow-ups during one run —
            the per-turn poll is what makes repeated injection possible.
            Its exceptions are swallowed (steering never breaks the run).
            传入任一项即启用 steering（系统提示附加 channel note）。
        interrupt_provider: Optional zero-arg callable polled **at interrupt
            checkpoints** (before each LLM call, before each tool execution);
            a non-empty string return means "user asked to stop" — the run
            exits immediately and returns the **partial** result (text left by
            the model after the last completed tool batch). Exceptions are
            swallowed. 不传 = 行为与改动前逐字一致（无检查点开销）。
        summary_wake: **唤醒本体**的框架载荷（docs/design/story-authority.md §6.2）。
            非空 ⇒ 本次 run 处于**汇总模式**：工具集按策略收窄（只给读 + 汇报类，
            「写盘 / 执行 / 派发 / 建 Story」一律拿不到），因为唤醒本体是
            **有结果要处理**，不是**有活要干**。
            ``None`` / 空 ⇒ **接线前**：不置策略 ⇒ 工具集与改动前逐字相同。
            🔴 判据来自**入站载荷**（框架写、模型改不了），不是模型自述。

    Returns:
        The LLM's final text response.
    """
    # 每个 run 重置中断信号（模块级，供上层读取 —— 见 last_interrupt_reason）
    global _last_interrupt_reason, _last_exit_reason, _last_empty_finish_reason
    _last_interrupt_reason = None
    # 退出原因同样**run 起点重置**：上一轮的结局绝不串到这一轮（同一个前提：单 worker 串行）
    _last_exit_reason = None
    # 空返回的 finish reason 同层重置：`empty_response_explanation()` 的解释句
    # 只由**本次 run** 的病因决定（上一轮「预算耗尽」不得解释这一轮的空返回）。
    _last_empty_finish_reason = ""
    # 上下文里的结局同层清空：本次 run 若中途抛异常，上一轮的结局不得被当成这一轮的
    _current_outcome.set(None)

    # 每个 run 重置**本轮工具摘要**（模块级；run 起点即「本轮」的定义）
    # 🔴 与上面的中断信号同一形态：**run 起点重置** ⇒ 上一轮的事实绝不串到
    #    这一轮的回复上（设计 §八 补正「话题回复必含工具调用摘要」）。
    #    消费在投递层（本轮回复要进话题时追加），这里只管起点。
    try:
        from ..gateway import tool_digest as _tool_digest

        _tool_digest.begin()
    except Exception as exc:  # noqa: BLE001 - 摘要层坏掉**不得**让 run 起不来
        print(
            f"[tool-digest] ⚠️ 摘要寄存器重置失败（run 照常）: {exc}",
            file=sys.stderr, flush=True,
        )

    # Set up tool registry
    if registry is None:
        # 默认装配路径：内置工具 → MCP 外部工具 → 可见面（capabilities 三层判据）
        # Default assembly path: build → inject MCP tools → apply the visibility policy.
        registry = await _assemble_registry(
            config, profile=profile, identity=identity
        )
    if session_id:
        registry.set_session_id(session_id)
    # 0.8.0 · #213：审批作用域 ``session`` 的衰减边界 = 运行时 session id —— 与
    # ``registry.set_session_id`` 同一处（run 起点）写入；空串 ⇒ 没有 session grant。
    _set_guard_session_id(session_id or "")

    # ── 内核工具钩子（pre/post tool call · docs/design/agent-hooks.md）──────────
    # 🔴 构造即校验：``hooks.enabled: true`` 而配置非法 ⇒ **run 起点就失败**，
    #    绝不「以为有守卫、实际没有」。未配置 / enabled:false ⇒ no-op runner，
    #    行为与接线前逐字一致。
    hook_runner = HookRunner.from_profile_config(
        profile=profile or "",
        config=config,
        session_id=session_id or getattr(registry, "_session_id", ""),
        audit_logger=getattr(registry, "_audit_logger", None),
    )

    # ── 汇总模式工具集收窄（docs/design/story-authority.md §6.2）───────────────────
    # 「唤醒本体 = 收敛信息，不是派发动作」⇒ 唤醒那一刻把工具集收窄：
    # 不给 write_file / terminal / 派发类 / Story 创建，只给读 + 汇报类。
    # 🔴 **不是叫它别做，而是让它做不了** —— 收窄是结构性的，不依赖提示词自觉。
    #
    # 🔴 **显式置位（含 None）**：非汇总模式一律 ``set_policy(None)``。
    #    漏置一位 = 上一次 run 的策略残留到这一次（串味），那是最难查的一类 bug；
    #    显式清零让「本次 run 的工具集」只由「本次 run 的入站」决定。
    try:
        from ..flow import summary_mode as _summary_mode

        registry.set_policy(
            _summary_mode.policy_if_active(agent=profile or "", wake=summary_wake)
        )
    except Exception as exc:  # noqa: BLE001 - 收窄层坏掉**不得**让 run 起不来
        print(
            f"[summary-mode] ⚠️ tool-policy wiring failed (run proceeds as-is): {exc}",
            file=sys.stderr, flush=True,
        )

    llm = LLM.from_merged_config(config, profile)

    # ── ContextBuilder path (memory + group-aware injection) ──
    if ctx is not None:
        system_prompt = ctx.full_system if ctx.full_system else None
        messages: list[dict[str, Any]] = list(ctx.messages) if ctx.messages else []
        injected_names: set[str] = ctx.loaded_skills
    else:
        # ── Legacy path: SOUL + skill injection ──
        soul_md = _load_soul(profile)
        if soul_md:
            print(f"Loaded soul: {len(soul_md)} chars for {profile}")

        # Match and inject skills into the system prompt
        system_prompt: str | None = None
        injected_names: set[str] = set()
        if loader is not None:
            # With agentskills.io standard, skills are activated by the LLM
            # (via the skill tool, action="view") rather than trigger-word matching.
            # Inject the catalog so the agent knows what's available.
            catalog_skills = loader.list_skills()
            if catalog_skills:
                catalog_text = "## 可用技能\n\n"
                for s in catalog_skills:
                    catalog_text += f"- **{s.name}**: {s.description}\n"
                system_prompt = catalog_text

        # SOUL goes FIRST — before skills, so agent knows who it is
        if soul_md:
            if system_prompt:
                system_prompt = soul_md + "\n\n" + system_prompt
            else:
                system_prompt = soul_md

        messages: list[dict[str, Any]] = []

        # Prepend previous session messages (if resuming)
        if session_history:
            for msg in session_history:
                messages.append({
                    "role": msg["role"],
                    "content": [{"type": "text", "text": msg["content"]}],
                })

    messages.append(
        {"role": "user", "content": [{"type": "text", "text": user_message}]},
    )
    # ── 当前用户回合的边界锚点（0.9.2 · #582）─────────────────────────────
    # 记下 run 起始这条用户消息**对象本身**：回合内压缩用它定位「当前回合从
    # 哪个 span 开始」（该 span 及其后的所有 span 都属于当前回合）。不能用
    # 「最后一条 user 文本」当边界 —— 中途注入的 nudge / steer 也是 user 角色。
    _current_user_msg: dict[str, Any] = messages[-1]

    # ── 回合内压缩不可裁的「日志保护区」（GitHub #333 · checker 规则 C）──────
    # run 开始时的 messages = history（已落库）+ 当前用户消息。最近 5 轮日志
    # 消息（+ 当前用户消息）必须一直留在模型请求里，否则 reverse_completeness
    # 会报假告警 ⇒ 记下它们的对象 id，裁轮时跳过。
    _protected_ids: set[int] = {
        id(m) for m in messages[_protected_log_tail_start(messages) :]
    }

    max_turns: int = resolve_max_turns(config)
    #: 单个 tool_result 进入 next-turn messages 的字符上限（框架级兜底）.
    _tool_result_max_chars: int = resolve_tool_result_max_chars(config)
    #: 输出截断（``finish_reason=length``）后的续写次数上限 · Continuation cap.
    max_continuations: int = resolve_length_continuation_max(config)
    #: 预留收尾轮 · Reserved close-out turns —— 夹一次（必须 < 预算，否则「一次工具都不给」）
    _closeout_turns: int = min(resolve_closeout_turns(config), max(0, max_turns - 1))
    #: 主循环实际可用的轮数（预留收尾轮之前的部分）· Turns usable for real work.
    _main_turns: int = max(1, max_turns - _closeout_turns)
    tool_counts: dict[str, int] = {}
    # ── 工具失败与停止原因（GitHub #135）──────────────────────────────
    #: 框架判定为执行失败的调用次数（在**模型顺序提交**阶段计数 ⇒ 并行组下确定、不串轮）。
    _tool_failures: int = 0
    #: 最后一次失败的一行截断摘要（工具名 + 错误；不落完整 stderr）。
    _last_tool_error: str = ""
    #: 最近一个带工具调用的 turn 里是否出现过失败。
    #: 模型紧接着自己收尾（无 tool_calls）⇒ ``model_stop_after_tool_error``；
    #: 若模型先调了诊断工具再收尾 ⇒ 那个 turn 无错 ⇒ 正常 ``model_stop``。
    _last_tool_turn_had_error: bool = False
    empty_input_strikes: dict[str, int] = {}  # 退避：连续空 input 计数
    empty_retry_used: bool = False  # 空返回一次性重试标记：一轮对话只重试一次
    #: 畸形 content（推理包装 / 伪工具调用 XML，tool_calls=0）一次性重试标记
    #: —— 与 ``empty_retry_used`` 同款纪律：一轮对话只重试一次（GitHub #191）。
    #: GitHub #286：预算约束的是**连续**畸形（streak）—— 后续任一轮有工具真正
    #: 执行成功 ⇒ 重置为 False（恢复后再撞畸形仍可再重试一次）。
    malformed_retry_used: bool = False
    _continuation_used: int = 0  # 截断续写已用次数（上限 max_continuations）
    content: str = ""  # 防御：max_turns 为 0 时循环不执行，确保 content 有定义
    _reminders_sent: set[int] = set()  # 末段提醒：已触发过的档位（每档只发一次）
    _last_content: str = ""  # 末段兜底：最后一段「非空」的模型输出（出口 B 用）
    _last_finish_reason: str = ""  # 最后一轮的 finish_reason（空返回归因用）
    _budget_hint_sent: bool = False  # 70% 预算提示：每次 run 只报一次
    _closeout_nudged: bool = False  # 收尾轮的框架消息只注入一次
    #: 70% 用量那一轮（可观测性，不阻断）· The turn at which 70% of budget is spent.
    _budget_70pct_turn: int = max(1, int(round(max_turns * 0.7)))
    audit = getattr(registry, "_audit_logger", None)
    session_id = getattr(registry, "_session_id", "")
    # ── 本轮工具调用轨迹的起点 · Start offset of *this* run's trail ──────────
    # 注册表可能跨 run 复用（调用方注入同一个 registry）⇒ 用起点切片，保证
    # ``RunOutcome.tool_call_records`` **只含本轮**（上一轮的调用不得成为这一轮的
    # 「有对应痕迹」）。非标准注册表（替身）⇒ 起点按 0，且取值时兜成 ``None``。
    try:
        _trail_start = len(registry.get_tool_call_records())
    except Exception:  # noqa: BLE001 - 替身注册表没有该接口
        _trail_start = 0
    # model 在 merged config 里是 dict（{default, provider, ...}），取 default 字符串
    # model is a dict in merged config — extract the model name string.
    _model_cfg = config.get("model", "unknown")
    model_name = (
        _model_cfg.get("default", "unknown")
        if isinstance(_model_cfg, dict)
        else _model_cfg
    )
    _reporter = reporter or get_reporter()

    # ── 在途回合台账记录器（GitHub #172）──────────────────────────────
    # 由网关在 ctx 上挂 ``turn_recorder``（TurnRecorder）：模型轮次 / 部分输出 /
    # 工具轨迹增量落 runtime.db。缺省 None（直接调用 loop 的既有路径逐字不变）。
    _turn_recorder = getattr(ctx, "turn_recorder", None) if ctx is not None else None

    # ── P1 context integrity check (model-visible means logged) ──
    # 每次 llm.chat() 前捕获模型将看到的上下文并与日志对比（非阻断）
    # Non-blocking: any failure only prints a warning, never affects the loop.
    _context_checker = None
    if audit and session_id:
        try:
            from ..context.checker import ContextChecker
            _context_checker = ContextChecker(audit_logger=audit)
        except Exception as exc:  # pragma: no cover
            print(
                f"[context-check] ⚠️ checker init failed: {exc}",
                file=sys.stderr, flush=True,
            )
    _tool_schemas = registry.get_schemas()
    # ── 形状守卫的「当前可用工具名」快照（GitHub #191）──────────────────
    # 伪工具调用 XML 的标签名拿它来认（另加常见伪标签）。与 ``_tool_schemas``
    # 同源：策略收窄后不可见的工具名也不该再被当成合法调用形态。
    _available_tool_names: tuple[str, ...] = tuple(
        str(_s.get("name", ""))
        for _s in (_tool_schemas or [])
        if isinstance(_s, dict) and _s.get("name")
    )
    # ── 上下文预算闸：每个 run 只解析一次窗口/输出预算（不每 turn 查 catalog）──
    _run_budget = resolve_run_context_budget(config)

    # ── 回合内压缩（GitHub #333）：每 run 一个实例，状态只活在本 run 内 ──────
    # 阈值 / 开关 / 保留轮次都来自上面那份 RunContextBudget（唯一算子
    # ``context/window.py``）。摘要进 system 提示尾段：``_system_prompt_base``
    # 是基础提示（永不改），``_history_summary`` 是唯一的「历史摘要」区。
    _in_loop_compressor = _InLoopCompressor(
        llm=llm,
        budget=_run_budget,
        audit=audit,
        session_id=session_id,
        model_name=model_name,
        ctx=ctx,
        protected_ids=_protected_ids,
        current_turn_msg=_current_user_msg,
        # 0.9.2 · #601：确认应用压缩后经既有 StatusReporter 发一条用户可见提示
        # （飞书 framework_event → post+md；CLI/journald 状态行；无受众 no-op）
        reporter=_reporter,
    )
    _system_prompt_base: str = system_prompt or ""
    _history_summary: str = ""
    _last_estimate_logged: int | None = None

    # ── steering 状态（本次 run 内）─────────────────────────────────
    # 一次性参数 `steer_text`（设计文档 §4.6 形参）＋ 每轮轮询的
    # `steer_provider`（支持**多次注入**：用户连发多条补充时，每一轮
    # tool_result 都还能追加）。
    # 🔵 channel note **懒注入**：只有真的注入了 steer 才附加到系统提示
    #    （附加发生在同一轮 —— 下一次 llm.chat() 与标记同时可见）。没有
    #    steer 的会话系统提示**逐字不变**（零回归）；Hermes 是每次会话恒定
    #    注入，这里收紧一档，收益相同而不动存量提示。
    _steer_one_shot: str | None = steer_text or None
    _steer_note_applied = False
    # ── 中断状态（本次 run 内）─────────────────────────────────
    # 一旦请求生效就**粘住**：同一 run 的后续检查点全部直接退出，不会「停了一下
    # 又继续跑」。原因字符串用于日志与审计（可回答「谁在什么时候要求停下」）。
    _interrupt_reason: str | None = None
    _interrupt_turn: int = 0

    # ── 空转守卫（本次 run 内）──────────────────────────────────
    # 分级：连续 3/5 次提醒 → 连续 8 次或累计 10 次不执行 → 连续 12 次/累计 14 次收手。
    # 计数逻辑与文案都在 core/tool_loop_guard.py（有单测），这里只接线。
    _tool_loop_guard = ToolLoopGuard.from_config(config)
    _tool_loop_notice: str = ""

    # ── 结局构造器 · Outcome builder ─────────────────────────────────────────
    # 每个出口都从这里出：一次填齐 RunOutcome（返回值）+ 模块级全局量（旧签名兜底），
    # 避免「改了返回值忘了全局量」或反过来的双份真相漂移。
    def _finish(
        _text: str,
        _reason: str,
        _remaining: int,
        _context_budget: dict[str, Any] | None = None,
        _stop_reason: str | None = None,
    ) -> RunOutcome:
        global _last_exit_reason
        _last_exit_reason = _reason
        _stop = _stop_reason or stop_reason_for_exit_reason(_reason)
        # 本轮真实调用轨迹（**只含本轮**）；注册表没有该接口 ⇒ None（不可得）
        try:
            _trail: list[Any] | None = list(registry.get_tool_call_records()[_trail_start:])
        except Exception:  # noqa: BLE001 - 非标准注册表 ⇒ 轨迹不可得
            _trail = None
        _outcome = RunOutcome(
            text=_text or "",
            exit_reason=_reason,
            tool_counts=dict(tool_counts),
            remaining=max(0, int(_remaining)),
            max_turns=max_turns,
            finish_reason=_last_finish_reason,
            interrupted_reason=_interrupt_reason,
            context_budget=_context_budget,
            stop_reason=_stop,
            tool_failures=_tool_failures,
            last_tool_error=_last_tool_error,
            tool_call_records=_trail,
        )
        # 并发安全的那一份：按上下文（线程 / 任务）存放，供「只看得到字符串」的
        # 调用方（审计路径）跑完再问一句 —— 不读模块级量，就不会串台。
        _current_outcome.set(_outcome)
        print(
            f"[loop] outcome: exit={_reason}, stop={_stop}, "
            f"text_len={len(_outcome.text)}, "
            f"tools={sum(tool_counts.values())}, tool_failures={_tool_failures}, "
            f"remaining={_outcome.remaining}"
            f"/{max_turns}, closeout_reserved={_closeout_turns}",
            flush=True,
        )
        return _outcome

    for _turn in range(max_turns):
        # ── 预留收尾轮：最后 N 轮不给工具 ──────────────────────────────────
        # 设计：docs/design/core-loop.md §十一。`tools` 为 `None` ⇒ 请求体**省略**
        # 该字段（`core/llm.py` 两个方言都是 `if tools:` 才拼），比传 `[]` 安全：
        # 部分 OpenAI 兼容层对空数组会 400，省略则是所有 provider 都接受的形态。
        _is_closeout = _turn >= _main_turns
        # ── 中断检查点 1/2：本轮 LLM 调用前 ──
        # 请求已生效 ⇒ 立刻退出（不再浪费一次推理），返回部分结果。
        _interrupt_reason = _poll_interrupt(interrupt_provider)
        if _interrupt_reason is not None:
            _interrupt_turn = _turn + 1
            print(
                f"[interrupt] ⏹ request honoured at LLM checkpoint "
                f"(turn {_turn + 1}): {_interrupt_reason!r}",
                flush=True,
            )
            break

        turn_start = time.time()
        # ── 后台任务通知（**主动推**）· Background-task notifications ──
        # 设计 §5.2 纪律 2：进程结束时主动推一条 —— 不必等到下一次工具交互。
        # 两条路**同时**走：人类侧由句柄层内部经 sink 投递（成功进工具消息组、
        # 失败走必达通道）；模型侧就是下面这条注入 —— 于是模型下一轮就能看到
        # 「我刚起的那个任务已经失败了」，而不是傻等或再 poll 一次。
        # 注入形态与末段提醒同一槽位（额外追加一条 user 消息，不改写 tool_result、
        # 不阻断任何工具调用）；sweep 自身失败绝不杀 run（通知层不是通路前提）。
        _bg_note = sweep_background_notifications()
        if _bg_note:
            messages.append(
                {"role": "user", "content": [{"type": "text", "text": _bg_note}]}
            )
            print(
                f"[proc] 🔔 injected background notification(s) into turn {_turn + 1} "
                f"({len(_bg_note)} chars)",
                flush=True,
            )
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="background_notification",
                    summary=f"Turn {_turn + 1}: injected background notification(s)",
                    context_snapshot=_bg_note[:STEER_MAX_CHARS],
                    model_name=model_name,
                )
        # 进度上报：本轮迭代数（忙碌回执的 `iteration n/max` 用）
        _emit_progress(iteration=_turn + 1, max_turns=max_turns, tool="")

        # ── 预留收尾轮：注入一条框架消息，并要求**不带工具** · Close-out turn ──
        # 顺序：先追加 nudge（模型这一轮就能看到「只说话、别调工具」），再发请求。
        # nudge 只注入一次（后续收尾轮不再重复占位）—— 它是提示，不是对话。
        if _is_closeout and not _closeout_nudged:
            _closeout_nudged = True
            _nudge = closeout_nudge_text()
            if _nudge:
                messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text": _nudge}],
                })
            print(
                f"[loop] 🏁 close-out turn {_turn + 1}/{max_turns} "
                f"(tools omitted, text required; reserved={_closeout_turns})",
                flush=True,
            )
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="closeout_turn",
                    summary=(
                        f"Turn {_turn + 1}: reserved close-out turn — tools omitted, "
                        f"model forced to produce text"
                    ),
                    context_snapshot=(_nudge or "")[:STEER_MAX_CHARS],
                    model_name=model_name,
                )

        # ── 回合内压缩（GitHub #333 · 主修）──────────────────────────────────
        # 位置：``llm.chat()`` 前、**溢出闸之前**。估算与预算闸**同一份**
        # （system + messages + 本轮 tool schemas）；超过 ``threshold_tokens``
        # 且策略允许 ⇒ 压缩历史：摘要进 system 提示**尾段**（单一「历史摘要」区，
        # 多次压缩合并保留旧摘要），messages 只留头 head 轮 + 尾 protect_last_n
        # 轮整轮（tool_call/tool_result 配对不被拆散）。策略关 / disabled_reason
        # 非空 ⇒ 压缩器一次都不被调用（行为逐字不变）。
        _turn_tools = None if _is_closeout else _tool_schemas
        _budget_check: ContextBudgetCheck | None = None
        if _run_budget.ok:
            _budget_check = check_context_budget(
                messages,
                system_prompt,
                _turn_tools,
                context_length=_run_budget.context_length,
                max_tokens=_run_budget.max_tokens,
                window_source=_run_budget.window_source,
            )
            _comp_messages, _comp_summary, _comp_post = (
                await _in_loop_compressor.maybe_compress(
                    turn=_turn + 1,
                    messages=messages,
                    system_base=_system_prompt_base,
                    turn_tools=_turn_tools,
                    check=_budget_check,
                    fallback_latest=user_message,
                )
            )
            if _comp_post is not None:
                messages = _comp_messages
                _history_summary = _comp_summary
                system_prompt = _compose_history_summary(
                    _system_prompt_base,
                    _history_summary,
                    _in_loop_compressor.ledger_text,
                )
                _budget_check = _comp_post
                _last_estimate_logged = _budget_check.estimated_tokens
            elif _last_estimate_logged is None:
                _last_estimate_logged = int(_budget_check.estimated_tokens or 0)
            else:
                _est_now = int(_budget_check.estimated_tokens or 0)
                _est_prev = int(_last_estimate_logged or 0)
                if (
                    _est_prev > 0
                    and abs(_est_now - _est_prev) / _est_prev
                    > IN_LOOP_ESTIMATE_LOG_RATIO
                ):
                    print(
                        f"[loop] 📐 context estimate turn {_turn + 1}: "
                        f"{_est_now} tokens (prev {_est_prev}, "
                        f"{(_est_now - _est_prev) / _est_prev * 100:+.0f}%, "
                        f"threshold {_run_budget.threshold_tokens})",
                        flush=True,
                    )
                    _last_estimate_logged = _est_now

        # ── P1 捕获点：llm.chat() 前对比模型上下文与日志 ──
        # 放在回合内压缩**之后** ⇒ checker 看到的是压缩后的最终上下文，
        # 压缩裁剪有 compression_batches 台账为证，不会被误报成上下文泄漏。
        # Capture point: compare model-visible context against the log.
        if _context_checker is not None:
            try:
                _context_checker.check_before_chat(
                    session_id=session_id,
                    turn=_turn + 1,
                    messages=messages,
                    system_prompt=system_prompt,
                    tools=_tool_schemas,
                    user_message=user_message,
                    ctx=ctx,
                )
            except Exception as exc:  # pragma: no cover
                print(
                    f"[context-check] ⚠️ check failed: {exc}",
                    file=sys.stderr, flush=True,
                )

        # ── 上下文预算闸（llm.chat() 前，所有 turn 含 closeout 都查）──────────
        # 估算覆盖 system prompt + 整份 messages（含 tool_result / tool_calls）
        # + 本次请求实际携带的 tool schemas。超限 ⇒ 不调用 provider，
        # 结构化异常出口（EXIT_CONTEXT_OVERFLOW）并说明数字与窗口来源。
        if not _run_budget.ok:
            _unresolved_meta: dict[str, Any] = {
                "estimated_tokens": 0,
                "max_tokens": 0,
                "context_length": 0,
                "overflow": True,
                "window_source": _run_budget.window_source,
                "error": _run_budget.error,
            }
            print(
                f"[loop] ⛔ context overflow at turn {_turn + 1}: "
                f"context window unresolved ({_run_budget.error}) — "
                f"llm.chat not called (fail-closed)",
                flush=True,
            )
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="context_overflow",
                    summary=(
                        f"Turn {_turn + 1}: context window unresolved "
                        f"({_run_budget.error}) — provider not called (fail-closed)"
                    ),
                    context_snapshot=json.dumps(_unresolved_meta, ensure_ascii=True),
                    model_name=model_name,
                )
            return _finish(
                context_budget_unresolved_text(_run_budget),
                EXIT_CONTEXT_OVERFLOW,
                max_turns - (_turn + 1),
                _unresolved_meta,
            )
        # 到这里 ``_run_budget.ok`` 必为真（否则上面已 fail-closed 返回）⇒ 回合内
        # 压缩块已算过 ``_budget_check``（压缩生效 ⇒ 压缩后的 after_check）。
        assert _budget_check is not None
        if _budget_check.overflow:
            _budget_meta = _budget_check.to_json()
            print(
                f"[loop] ⛔ context overflow at turn {_turn + 1}: "
                f"estimated={_budget_check.estimated_tokens} + "
                f"max_tokens={_budget_check.max_tokens} > "
                f"window={_budget_check.context_length} "
                f"(source={_budget_check.window_source}) — llm.chat not called",
                flush=True,
            )
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="context_overflow",
                    summary=(
                        f"Turn {_turn + 1}: context overflow — estimated="
                        f"{_budget_check.estimated_tokens} + max_tokens="
                        f"{_budget_check.max_tokens} > window="
                        f"{_budget_check.context_length} "
                        f"(source={_budget_check.window_source}); provider not called"
                    ),
                    context_snapshot=json.dumps(_budget_meta, ensure_ascii=True),
                    model_name=model_name,
                )
            return _finish(
                context_overflow_text(_budget_check),
                EXIT_CONTEXT_OVERFLOW,
                max_turns - (_turn + 1),
                _budget_meta,
            )

        result = await llm.chat(
            messages,
            # 收尾轮省略 tools（不是传 `[]`）：provider 兼容面最宽。
            tools=_turn_tools,
            system=system_prompt,
        )
        turn_latency_ms = (time.time() - turn_start) * 1000

        content: str = result["content"]
        tool_calls: list[dict[str, Any]] = result["tool_calls"]
        # 收尾轮**忽略**返回的 tool_calls：请求里根本没有工具定义，个别兼容层仍可能
        # 吐出工具块 —— 那是脏数据，不能让它把「强制产出文本」变成又一次工具循环。
        if _is_closeout and tool_calls:
            print(
                f"[loop] ⚠️ close-out turn returned {len(tool_calls)} tool_call(s) "
                f"without tool definitions — ignored",
                flush=True,
            )
            tool_calls = []
        # ── 可观测性字段（设计 §D1「判据先行」）────────────────────────────
        # 缺了这两个字段，`content_len=0` 分不清「模型返回为空」与「输出预算被
        # 思考吃满」—— 后者才是真实病因（实测：out=4096 恰好等于 max_tokens，
        # 内容全在思考里，答案区为空）。解析层保证两键恒在（缺省 "" / 0），
        # 这里再兜一层，兼容注入的旧版 agent_fn / 测试替身。
        finish_reason: str = result.get("finish_reason", "") or ""
        # 「最后一轮的 finish_reason」：所有出口都用它归因（空返回 / 预算耗尽），
        # 与 `RunOutcome.finish_reason` 同源 —— 出口侧不再各自抓一遍。
        _last_finish_reason = finish_reason
        reasoning_len: int = int(result.get("reasoning_len", 0) or 0)
        # token 计数（在日志前取，日志里要打印；审计用的还是同一个值）
        tokens_in = result.get("usage", {}).get("input_tokens", 0)
        tokens_out = result.get("usage", {}).get("output_tokens", 0)

        # ── 入口规范化（GitHub #256）──────────────────────────────────────
        # 在写历史 / 交付之前拆分 reasoning 与可见正文：
        #   · 伪工具调用 ⇒ 畸形（绝不剥掉后把剩余内容当答案交付）；
        #   · 可见正文 + reasoning wrapper ⇒ 剥 wrapper 留正文；
        #   · wrapper-only / 规范化后为空 ⇒ 畸形（重试一次 → 拒交付）；
        #   · tool_calls > 0 ⇒ assistant 历史只写规范化正文（不污染下一轮）。
        _raw_content = content or ""
        _normalized = normalize_assistant_content(_raw_content, _available_tool_names)
        content = _normalized.visible
        _malformed_kind = (
            _normalized.malformed_kind if _raw_content and not tool_calls else ""
        )
        _wrapper_kind = _malformed_kind or (
            _normalized.wrapper_kinds[0] if _normalized.wrapper_kinds else ""
        )
        _provider, _api_style = _result_channel_fields(result, llm)
        # 末段兜底：保留最后一段「非空」的模型输出（**规范化后的可见正文**）——
        # 出口 B（预算耗尽）用它；畸形 / wrapper-only 的 visible 是空串 ⇒
        # **不**记进 _last_content（兜底同样不得把畸形文本交出去）。
        if content and not _malformed_kind:
            _last_content = content

        # 台账：模型轮次 + 最近一段非空输出（SIGTERM 后的「部分回复」留档）
        if _turn_recorder is not None:
            try:
                _turn_recorder.note_model_turn(turn=_turn + 1, partial_text=content or "")
            except Exception:  # noqa: BLE001 - 台账是旁路，绝不影响 run
                pass

        # 逐轮日志：turn / content 长度 / tool_calls 数量 / 工具名 / finish /
        # 思考长度 / token 计数 / 延迟。既有字段顺序与取值**逐字不变**，
        # 只在中间补上新增的可观测字段（设计 §验收 2「正向对照」）。
        _tool_names = [tc["name"] for tc in tool_calls]
        print(
            f"[loop] turn {_turn + 1}: content_len={len(_raw_content)}, "
            f"tool_calls={len(tool_calls)}"
            + (f" ({', '.join(_tool_names)})" if _tool_names else "")
            + f", finish={finish_reason or 'n/a'}, reasoning_len={reasoning_len}, "
            f"out_tokens={tokens_out}, in_tokens={tokens_in}, "
            f"latency={turn_latency_ms:.0f}ms"
            + (f", wrapper={_wrapper_kind}" if _wrapper_kind else ""),
            flush=True,
        )

        # ── 70% 预算提示（**只做可观测**）· Budget-70% hint (observability only) ──
        # 一次 run 只报一次，进日志 + 审计：让「这个任务烧掉了多少预算」在事后
        # 可查。🔴 不追加进上下文、不改写任何消息 —— 模型看得到的提醒只有末段三档
        # （REMINDER_THRESHOLDS）；这里也**不假装**能阻止模型忽略提醒（报告自己
        # 的证据就证明了提醒会被忽略，真正的解法是收尾轮 + 续跑）。
        if (
            not _budget_hint_sent
            and max_turns > 1
            and _turn + 1 >= _budget_70pct_turn
        ):
            _budget_hint_sent = True
            print(
                f"[loop] 📊 budget 70%+ used: turn {_turn + 1}/{max_turns} "
                f"({100.0 * (_turn + 1) / max_turns:.0f}%), "
                f"tokens in={tokens_in} out={tokens_out}, tools={sum(tool_counts.values())}",
                flush=True,
            )
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="budget_usage",
                    summary=(
                        f"Turn {_turn + 1}/{max_turns}: 70%+ of the turn budget used "
                        f"(tokens in={tokens_in} out={tokens_out}, "
                        f"tools={sum(tool_counts.values())})"
                    ),
                    model_name=model_name,
                )

        # Tier 3: metrics per turn
        if audit:
            audit.log_metrics(
                session_id=session_id,
                turn_number=_turn + 1,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                latency_ms=turn_latency_ms,
                tool_calls_count=len(tool_calls),
                model_name=model_name,
            )

        if tool_calls:
            # ── tool_calls > 0 时的 wrapper 出现（GitHub #256）──────────────
            # wrapper 文本不进 assistant 历史（上一行的 content 已规范化），
            # 但**不静默丢弃**：计数 + 结构化日志 + audit（无正文/CoT）。
            if _wrapper_kind:
                _event_meta = wrapper_event_meta(
                    provider=_provider,
                    api_style=_api_style,
                    model=model_name,
                    finish_reason=finish_reason,
                    wrapper_kind=_wrapper_kind,
                    action="stripped",
                    content_len=len(_raw_content),
                )
                record_wrapper_event(_event_meta, tool_turn=True)
                if audit:
                    audit.log_decision(
                        session_id=session_id,
                        turn_number=_turn + 1,
                        decision_type="malformed_text_tool_turn",
                        summary=(
                            f"Turn {_turn + 1}: wrapper text ({_wrapper_kind}) on a "
                            f"tool-call turn — stripped from assistant content "
                            f"before history persistence"
                        ),
                        context_snapshot=json.dumps(
                            _event_meta, ensure_ascii=True, sort_keys=True
                        ),
                        model_name=model_name,
                    )
            # Tier 2: decision audit — tool choice
            if audit:
                tool_names = [tc["name"] for tc in tool_calls]
                decision_summary = (
                    f"Turn {_turn + 1}: chose tool(s) {', '.join(tool_names)}"
                )
                if content:
                    decision_summary = f"{content[:200]} | {decision_summary}"
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="tool_choice",
                    summary=decision_summary,
                    context_snapshot=content[:2000] if content else "",
                    model_name=model_name,
                )

            # Build assistant message with text (if any) and tool-use blocks
            assistant_blocks: list[dict[str, Any]] = []
            # Anthropic 带 thinking 时：thinking 块（含 signature）必须**原样**
            # 放在 assistant 消息最前面回传 —— 少一块，下一轮回 tool_use 请求会被
            # 直接拒（400），工具链断在半路。OpenAI 方言不产出该字段，天然为空。
            _thinking = result.get("thinking_blocks") or []
            if isinstance(_thinking, list):
                assistant_blocks.extend(b for b in _thinking if isinstance(b, dict))
            if content:
                assistant_blocks.append({"type": "text", "text": content})
            for tc in tool_calls:
                assistant_blocks.append({
                    "type": "tool_use",
                    "id": tc["id"],
                    "name": tc["name"],
                    "input": tc["input"],
                })
            messages.append({"role": "assistant", "content": assistant_blocks})

            # ── 分段调度 · Grouped tool-call scheduling ────────────────────
            # 设计：docs/design/tool-call-scheduling.md
            # 按模型顺序切段：连续「并发安全」调用 = parallel 组；其余 = single
            # 组（单例 + 顺序屏障）；组之间严格串行。parallel 组用滚动池
            # （runtime.max_parallel_tool_calls，默认 4，1 = 串行）。结果严格按
            # 模型原顺序提交；interrupt / 空转守卫 / 审批 / 审计 / hooks 仍在
            # 模型顺序上串行，只有 dispatch + 工具主体真正重叠。
            tool_result_blocks: list[dict[str, Any]] = []
            _tool_interrupted = False
            _max_parallel = resolve_max_parallel_tool_calls(config)
            _groups = plan_tool_groups(
                tool_calls,
                lambda _tc: registry.is_concurrency_safe(
                    str(_tc.get("name", "")), _tc.get("input", {})
                ),
            )

            def _hooked_outcome(
                _hooked: _HookedToolResult,
                _tc_name: str,
                _report_tool: bool,
            ) -> _ToolCallOutcome:
                """把 ``_execute_tool_with_hooks`` 的返回包成提交负载（含失败标记）。

                失败判据与 post hook / :func:`_tool_result_status` 同一真源
                （``Error executing tool `` 前缀）—— 不替工具猜它内部发生了什么。
                """
                _failed = _tool_result_status(_hooked.text)[0] == "error"
                return _ToolCallOutcome(
                    text=_hooked.text,
                    elapsed_ms=_hooked.elapsed_ms,
                    blocked=_hooked.blocked,
                    report_tool=_report_tool,
                    failed=_failed,
                    error_summary=(
                        _summarize_tool_error(_tc_name, _hooked.text)
                        if _failed else ""
                    ),
                )

            async def _run_call(
                _call_idx: int,
                _call_order: int,
                _call_seq: ToolCallSequencer | None,
            ) -> _ToolCallOutcome:
                """执行一个 tool_call（并发任务体）：进度 → 输入校验 → hooks/执行。"""
                tc = tool_calls[_call_idx]
                tc_input = tc.get("input", {})
                tc_name = tc["name"]
                # 进度上报：当前正在执行的工具（忙碌回执的 `running: {tool}` 用）
                _emit_progress(iteration=_turn + 1, max_turns=max_turns, tool=tc_name)

                # Guard: DeepSeek 间歇性返回空 input → 退避重试
                # 但全可选参数的工具（如 story(action='list')）允许 input={}
                # 只拦截有 required 参数但 input 为空/缺失的情况
                if not isinstance(tc_input, dict):
                    # input 完全不是 dict（None、string 等）→ 拦截
                    empty_input_strikes[tc_name] = empty_input_strikes.get(tc_name, 0) + 1
                    strike = empty_input_strikes[tc_name]
                    if strike >= 3:
                        tool_output = (
                            f"FATAL: tool '{tc_name}' called with non-dict input {strike} times in a row. "
                            f"Stop retrying this tool. Use a different approach or ask the user for help."
                        )
                        print(f"[tool] 🛑 '{tc_name}' non-dict input ×{strike} — hard stop", flush=True)
                    else:
                        tool_output = (
                            f"Error: tool '{tc_name}' called with invalid input type (expected dict, got {type(tc_input).__name__}). "
                            f"Please retry with proper parameters."
                        )
                        print(f"[tool] ⚠️ '{tc_name}' invalid input type — asking LLM to retry", flush=True)
                    if _call_seq is not None:
                        await _call_seq.abort(_call_order)
                    return _ToolCallOutcome(text=tool_output)
                if not tc_input:
                    # input 是空 dict {}：检查工具是否有 required 参数
                    tool_def = registry._tools.get(tc_name, {})
                    required_params = tool_def.get("input_schema", {}).get("required", [])
                    if required_params:
                        # 有必填参数但 input 为空 → 拦截
                        empty_input_strikes[tc_name] = empty_input_strikes.get(tc_name, 0) + 1
                        strike = empty_input_strikes[tc_name]
                        if strike >= 3:
                            tool_output = (
                                f"FATAL: tool '{tc_name}' called with empty input {strike} times in a row. "
                                f"Required: {', '.join(required_params)}. "
                                f"Stop retrying this tool. Use a different approach or ask the user for help."
                            )
                            print(f"[tool] 🛑 '{tc_name}' empty input ×{strike} (required: {required_params}) — hard stop", flush=True)
                        elif strike >= 2:
                            tool_output = (
                                f"WARNING: tool '{tc_name}' called with empty input again (attempt #{strike}). "
                                f"You MUST provide: {', '.join(required_params)}. Check this tool's schema in the tool list."
                            )
                            print(f"[tool] ⚠️ '{tc_name}' empty input ×{strike} — escalated warning", flush=True)
                        else:
                            tool_output = (
                                f"Error: tool '{tc_name}' called with empty/missing input. "
                                f"Required parameters: {', '.join(required_params)}. Please retry with proper parameters."
                            )
                            print(f"[tool] ⚠️ '{tc_name}' called with empty input — asking LLM to retry", flush=True)
                        if _call_seq is not None:
                            await _call_seq.abort(_call_order)
                        return _ToolCallOutcome(text=tool_output)
                    # 全可选参数工具，{} 是合法调用 → 正常执行
                    empty_input_strikes[tc_name] = 0
                    # 🔴 收窄的工具**不上报**（docs/design/story-authority.md §6.2）：``tool_called`` 会向
                    #    人类播报「正在执行 X」，而 X 不会执行 —— 那是不实播报。
                    #    无策略时 ``allows`` 恒 True ⇒ 行为逐字不变。
                    # 🔴 **未注册**的名字同理（白名单收窄后 / 模型幻觉）：它根本没有可执行体，
                    #    报成「✅ 已执行」同样是不实播报 ⇒ 只有**注册表里真有**才算一次工具调用。
                    _report_tool = registry.allows(tc_name) and tc_name in registry._tools
                    _hooked = await _execute_tool_with_hooks(
                        hook_runner,
                        registry,
                        tc_name,
                        {},
                        turn=_turn + 1,
                        call_id=tc["id"],
                        on_start=(
                            lambda: _reporter.tool_called(
                                tc_name, {}, force=tc_name in APPROVAL_TOOLS,
                                call_id=tc["id"],
                            )
                        ) if _report_tool else None,
                        sequencer=_call_seq,
                        order_index=_call_order,
                    )
                    return _hooked_outcome(_hooked, tc_name, _report_tool)
                empty_input_strikes[tc_name] = 0  # 成功则重置
                # 未注册（被白名单收窄 / 模型幻觉）= 没有可执行体 ⇒ 不计数、不播报
                _report_tool = registry.allows(tc_name) and tc_name in registry._tools
                _hooked = await _execute_tool_with_hooks(
                    hook_runner,
                    registry,
                    tc_name,
                    tc_input,
                    turn=_turn + 1,
                    call_id=tc["id"],
                    on_start=(
                        lambda: _reporter.tool_called(
                            tc_name, tc_input, force=tc_name in APPROVAL_TOOLS,
                            call_id=tc["id"],
                        )
                    ) if _report_tool else None,
                    sequencer=_call_seq,
                    order_index=_call_order,
                )
                return _hooked_outcome(_hooked, tc_name, _report_tool)

            #: 本次工具批次里是否出现过执行失败（模型顺序提交时累加）。
            _turn_had_tool_error = False
            #: 本次工具批次里**真正执行成功**的工具数（GitHub #286）——
            #: 用来判定「模型已从畸形输出恢复」⇒ 重置畸形重试预算。
            _turn_tools_applied = 0
            for _group in _groups:
                if _tool_loop_notice or _tool_interrupted:
                    break
                _size = len(_group.indices)
                _cap = _max_parallel if _group.kind == "parallel" else 1
                _cap = max(1, min(int(_cap), _size)) if _size else 1
                # 只有真的可能重叠（parallel 组 且 size>1 且 cap>1）才上顺序围栏；
                # 其余情况 _seq=None ⇒ 与调度器落地前的老路径逐字一致。
                _seq: ToolCallSequencer | None = (
                    ToolCallSequencer(_size)
                    if (_group.kind == "parallel" and _size > 1 and _cap > 1)
                    else None
                )
                _outcomes: dict[int, _ToolCallOutcome] = {}
                _reminders: dict[int, str] = {}
                _inflight: dict[asyncio.Task[Any], int] = {}
                _next_launch = 0
                _next_commit = 0

                while True:
                    # ① 补池：按模型顺序启动调用（池满 / 中断 / 熔断即停）
                    while (
                        _next_launch < _size
                        and len(_inflight) < _cap
                        and not _tool_interrupted
                        and not _tool_loop_notice
                    ):
                        _order = _next_launch
                        _idx = _group.indices[_order]
                        tc = tool_calls[_idx]
                        tc_input = tc.get("input", {})
                        tc_name = tc["name"]
                        # ── 中断检查点 2/2：每个工具执行前 ──
                        # 请求已生效 ⇒ 不再启动新的副作用操作（写文件 / 发消息 / 改数据）；
                        # 剩余工具**不执行**（没执行就没有半截结果），已完成的工具结果保留。
                        _interrupt_reason = _poll_interrupt(interrupt_provider)
                        if _interrupt_reason is not None:
                            _interrupt_turn = _turn + 1
                            _tool_interrupted = True
                            break
                        # ── 空转守卫（分级 · 见 core/tool_loop_guard.py）───────────
                        # 现场：模型拿不到工具结果（协议层丢消息）时会**原样再调一次**，
                        # 一路跑到 max_turns。守卫按「工具 + 规范化参数」双计数：
                        # 连续 3/5 次只提醒；连续 8 次或累计 10 次不执行（回合成结果）；
                        # 连续 12 次或累计 14 次才真的收手。
                        _verdict = _tool_loop_guard.observe(tc_name, tc_input)
                        if _verdict.halted:
                            _tool_loop_notice = (
                                f"已自动停止：工具 `{tc_name}` 用相同参数已经调用 "
                                f"{_verdict.count} 次（本次 run 内累计 {_verdict.total} 次），"
                                f"没有任何新信息。\n"
                                f"参数：`{canonical_args(tc_input)[:300]}`\n"
                                f"这通常意味着工具返回值没有让模型拿到有效信息（或工具本身"
                                f"在空转）。请换一种做法，或把工具输出贴给用户确认。"
                            )
                            print(
                                f"[loop] 🛑 tool loop halt ×{_verdict.count} "
                                f"(total={_verdict.total}, {tc_name}, same args) "
                                f"at turn {_turn + 1}",
                                flush=True,
                            )
                            if audit:
                                audit.log_decision(
                                    session_id=session_id,
                                    turn_number=_turn + 1,
                                    decision_type="tool_loop_breaker",
                                    summary=(
                                        f"Turn {_turn + 1}: {tc_name} called "
                                        f"{_verdict.count}× identical (total "
                                        f"{_verdict.total}); run halted"
                                    ),
                                    context_snapshot=canonical_args(tc_input)[:STEER_MAX_CHARS],
                                    model_name=model_name,
                                )
                            break
                        if _verdict.denied:
                            # 不执行，但**不杀 run**：回一条合成结果，让模型自己改路。
                            print(
                                f"[loop] ⛔ tool loop blocked ×{_verdict.count} "
                                f"(total={_verdict.total}, {tc_name}, same args) "
                                f"at turn {_turn + 1}",
                                flush=True,
                            )
                            if audit:
                                audit.log_decision(
                                    session_id=session_id,
                                    turn_number=_turn + 1,
                                    decision_type="tool_loop_blocked",
                                    summary=(
                                        f"Turn {_turn + 1}: {tc_name} blocked after "
                                        f"{_verdict.count}× identical (total {_verdict.total})"
                                    ),
                                    context_snapshot=canonical_args(tc_input)[:STEER_MAX_CHARS],
                                    model_name=model_name,
                                )
                            _outcomes[_order] = _ToolCallOutcome(
                                text=_verdict.reminder, note_guard=False
                            )
                            if _seq is not None:
                                await _seq.abort(_order)
                            _next_launch += 1
                            continue
                        if _verdict.reminder:
                            _reminders[_order] = _verdict.reminder
                        _next_launch += 1
                        _task = asyncio.create_task(_run_call(_idx, _order, _seq))
                        _inflight[_task] = _order

                    # ② 顺序提交：只提交模型顺序上已就绪的前缀（tool_call_id 配对）
                    while _next_commit < _size and _next_commit in _outcomes:
                        _order = _next_commit
                        _idx = _group.indices[_order]
                        tc = tool_calls[_idx]
                        tc_input = tc.get("input", {})
                        tc_name = tc["name"]
                        _outcome = _outcomes[_order]
                        # 🔴 被 Hook 阻断的调用 = **没有执行** ⇒ 不计数、不播报 tool_done
                        #    （与「收窄」同一条纪律：过程事实不替模型遮掩，也不虚报）。
                        if _outcome.report_tool and not _outcome.blocked:
                            tool_counts[tc_name] = tool_counts.get(tc_name, 0) + 1
                            if not _outcome.failed:
                                _turn_tools_applied += 1
                            _reporter.tool_done(
                                tc_name, tc_input,
                                elapsed_ms=_outcome.elapsed_ms,
                                result=_outcome.text,
                                force=tc_name in APPROVAL_TOOLS,
                                call_id=tc["id"],
                            )
                            # 台账：已执行工具轨迹（只记名字/成败/耗时 —— 不落参数与结果全文）
                            if _turn_recorder is not None:
                                try:
                                    _turn_recorder.note_tool(
                                        tc_name,
                                        ok=not _outcome.failed,
                                        elapsed_ms=_outcome.elapsed_ms,
                                    )
                                except Exception:  # noqa: BLE001
                                    pass
                        tool_output = _outcome.text
                        # ── 工具失败计数（#135）：只在**模型顺序提交**处累加 ──────
                        # 并行组（#159）完成顺序不定，但提交严格按模型顺序 ⇒
                        # 计数 / 最后一个错误摘要都是确定的、不串轮。
                        if _outcome.failed:
                            _turn_had_tool_error = True
                            _tool_failures += 1
                            _last_tool_error = _outcome.error_summary
                        # 结果回传守卫：结果变了 ⇒ 拿到了新信息，累计计数清零；
                        # 连续第 3/5 次则把提醒**追加**在结果之后（不替换真实输出）。
                        if _outcome.note_guard:
                            _tool_loop_guard.note_result(tc_name, tc_input, tool_output)
                            _reminder = _reminders.get(_order)
                            if _reminder:
                                tool_output = f"{tool_output}\n\n{_reminder}"
                        tool_result_blocks.append({
                            "type": "tool_result",
                            "tool_use_id": tc["id"],
                            "content": cap_tool_result_content(
                                tool_output, _tool_result_max_chars
                            ),
                        })
                        _next_commit += 1

                    # ③ 等在途调用：完成一个收一个（下一轮再补池 / 再提交）
                    if not _inflight:
                        break
                    _done, _ = await asyncio.wait(
                        list(_inflight.keys()),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    _first_error: BaseException | None = None
                    for _done_task in _done:
                        _order = _inflight.pop(_done_task)
                        try:
                            _outcomes[_order] = _done_task.result()
                        except BaseException as _exc:  # noqa: BLE001
                            if _first_error is None:
                                _first_error = _exc
                    if _first_error is not None:
                        # 调度器异常语义：停止新派发、等已启动、重抛第一个错误。
                        for _pending_task in list(_inflight):
                            _pending_task.cancel()
                        if _inflight:
                            await asyncio.gather(
                                *_inflight.keys(), return_exceptions=True
                            )
                        raise _first_error

            if _tool_loop_notice:
                # 熔断：这一批工具不再执行，跳出主循环统一收尾
                break

            if _tool_interrupted:
                # 工具批次半途中断 → 跳出主循环，统一走下面的「中断出口」
                print(
                    f"[interrupt] ⏹ request honoured at tool checkpoint "
                    f"(turn {_turn + 1}): {len(tool_result_blocks)}/"
                    f"{len(tool_calls)} tool(s) completed, the rest not executed",
                    flush=True,
                )
                break

            # 本批工具**全部按模型顺序提交完毕** ⇒ 记住这一轮有没有工具失败：
            # 下一轮模型若不调工具直接收尾 ⇒ stop_reason=model_stop_after_tool_error；
            # 若先调诊断工具再收尾 ⇒ 新的工具批次无错 ⇒ model_stop。
            _last_tool_turn_had_error = _turn_had_tool_error

            # GitHub #286：本轮有工具**真的执行成功** ⇒ 模型已从畸形输出恢复，
            # 重置畸形重试预算 —— 预算约束的是**连续**畸形（streak），不是
            # per-run 一次性额度。否则早期用过一次 retry，后面再撞一次畸形
            # 就会把一个健康的长 run 直接掐死（55/200 轮、已执行 67 次工具）。
            if _turn_tools_applied > 0:
                malformed_retry_used = False

            # 工具批次跑完 → 当前无工具在跑（忙碌回执的 `running:` 归位）
            _emit_progress(iteration=_turn + 1, max_turns=max_turns, tool="")

            # ── steering 注入（忙碌中用户补充 / 纠正）────────────────
            # 设计 §4.5：挂到**最后一个 tool_result 末尾** —— role 交替安全
            # 槽位，模型下一轮 LLM 调用就能看到，边执行边调整。
            # 只有这一对确切标记才被当作真实用户消息（防注入）。
            _steer_now: str | None = None
            if steer_provider is not None:
                try:
                    _steer_now = steer_provider()
                except Exception as exc:  # 供给失败绝不杀 run
                    print(f"[steer] ⚠️ provider failed: {exc}", flush=True)
                    _steer_now = None
            if not _steer_now and _steer_one_shot:
                _steer_now, _steer_one_shot = _steer_one_shot, None
            if _steer_now and tool_result_blocks:
                _steer_suffix = "\n\n" + format_steer(_steer_now)
                _prev_content = str(tool_result_blocks[-1].get("content", ""))
                if len(_prev_content) + len(_steer_suffix) > _tool_result_max_chars:
                    # 给 steer 标记预留完整空间，先把前面的工具内容重新夹到余量里
                    # （标记块自身必须完整，否则模型不认这对边界）。
                    _room = _tool_result_max_chars - len(_steer_suffix)
                    _prev_content = (
                        cap_tool_result_content(_prev_content, _room)
                        if _room > 0
                        else ""
                    )
                _final_content = _prev_content + _steer_suffix
                if len(_final_content) > _tool_result_max_chars:
                    # 兜底：steer 文本本身超过上限时仍保证写入 messages 的字段受限。
                    _final_content = cap_tool_result_content(
                        _final_content, _tool_result_max_chars
                    )
                tool_result_blocks[-1]["content"] = _final_content
                # 台账：中途注入的用户补充（SIGTERM 时一起留档，避免「补充静默丢失」）
                if _turn_recorder is not None:
                    try:
                        _turn_recorder.note_steer(_steer_now)
                    except Exception:  # noqa: BLE001
                        pass
                # channel note 懒注入：与标记**同一轮**生效（下一次 llm.chat()
                # 就能看到「只信这对标记」的教学），没 steer 的会话提示不动。
                if not _steer_note_applied:
                    _steer_note_applied = True
                    _steer_note = steer_channel_note()
                    # 基础提示追加 + 重新拼接「历史摘要」尾段（有摘要时摘要仍留尾段）。
                    _system_prompt_base = (
                        f"{_system_prompt_base}\n\n{_steer_note}"
                        if _system_prompt_base
                        else _steer_note
                    )
                    system_prompt = _compose_history_summary(
                        _system_prompt_base, _history_summary
                    )
                print(
                    f"[steer] 📨 injected mid-turn message into turn {_turn + 1} "
                    f"tool_result ({len(_steer_now)} chars)",
                    flush=True,
                )
                # 🔴 注入必须落 audit（可审计）
                if audit:
                    audit.log_decision(
                        session_id=session_id,
                        turn_number=_turn + 1,
                        decision_type="steer_injection",
                        summary=(
                            f"Turn {_turn + 1}: injected mid-turn user message "
                            f"({len(_steer_now)} chars)"
                        ),
                        context_snapshot=_steer_now[:STEER_MAX_CHARS],
                        model_name=model_name,
                    )

            messages.append({"role": "user", "content": tool_result_blocks})

            # ── 末段提醒（事件驱动，每档一次）──────────────────────
            # remaining = 本轮用完之后还剩几轮（不含已用完的这轮）。
            # 用 **精确相等** 而非 `<=`：`<=` 会让「剩余 5 轮」同时命中 8 和 4
            # 两档（歧义），且补触发会让模型看到重复内容。
            # `break` 保证一轮最多注一条；`_reminders_sent` 保证每档只发一次。
            # 提醒是**额外追加**的一条 user 消息：不改写 tool_result、
            # 不阻断任何工具调用（advisory, never blocks）。
            _remaining = max_turns - (_turn + 1)
            for _threshold in REMINDER_THRESHOLDS:
                if _remaining == _threshold and _threshold not in _reminders_sent:
                    _text = reminder_text(_threshold)
                    if _text:
                        _reminders_sent.add(_threshold)
                        messages.append({
                            "role": "user",
                            "content": [{"type": "text", "text": _text}],
                        })
                        print(
                            f"[loop] ⏱️ reminder injected: {_threshold} turns remain "
                            f"(turn {_turn + 1})",
                            flush=True,
                        )
                    break  # 一轮最多注一条
            continue

        # No tool calls — return the text response
        # ── 空返回分流（设计 §D3）· Split by finish_reason ────────────────
        # 判据是 ``finish_reason``，不是「content 为空」这一条：
        #   ① ``length`` ⇒ **输出预算被思考吃满**（模型确实产出了 token，只是
        #      全在思考里、答案区为空）。对这一类**原样重试必然再犯** —— 同样的
        #      上下文、同样的预算（实测 18.0s → 18.2s，两次都撞满 4096 然后放弃）。
        #      ⇒ 改为**续写**：附一条「直接给结论」的框架消息再调一次，
        #      次数上限 ``runtime.length_continuation_max``（默认 1，`0` = 关闭）。
        #   ② 其余（真·空 / 无 finish 信息）⇒ 保留原有的一次性原样重试。
        # 收尾轮**不重试不续写**：那两轮是用预算换「多一次机会」的机制，而收尾轮
        # 本身就是最后的机会 —— 再 `continue` 只会把收尾轮烧在重试上，最后仍是
        # 空串交给投递层（正是要修的那个病）。
        # 规范化后为空但**畸形命中**（wrapper-only / 伪工具调用）不是「空返回」：
        # 不走续写 / 空返回重试，统一交给下面的畸形分支（带 steer 重试 → 拒交付）。
        if (
            not content
            and not _malformed_kind
            and finish_reason == FINISH_LENGTH
            and not _is_closeout
        ):
            if _continuation_used < max_continuations:
                _continuation_used += 1
                _continuation_text = length_continuation_text()
                if _continuation_text:
                    # 额外追加一条 user 消息（与末段提醒同一槽位纪律：不改写
                    # 任何既有消息、不阻断、不带工具调用）。带框架前缀 ⇒ 被识别
                    # 为框架注入而非用户输入。
                    messages.append({
                        "role": "user",
                        "content": [{"type": "text", "text": _continuation_text}],
                    })
                    print(
                        f"[loop] ✂️ output budget exhausted at turn {_turn + 1} "
                        f"(finish=length, reasoning_len={reasoning_len}, "
                        f"out_tokens={tokens_out}) — continuation "
                        f"{_continuation_used}/{max_continuations}",
                        flush=True,
                    )
                    if audit:
                        audit.log_decision(
                            session_id=session_id,
                            turn_number=_turn + 1,
                            decision_type="length_continuation",
                            summary=(
                                f"Turn {_turn + 1}: output budget exhausted "
                                f"(finish=length, reasoning_len={reasoning_len}); "
                                f"asked the model to answer directly "
                                f"(continuation {_continuation_used}/"
                                f"{max_continuations})"
                            ),
                            context_snapshot=_continuation_text[:STEER_MAX_CHARS],
                            model_name=model_name,
                        )
                    continue
        elif not content and not _malformed_kind and not empty_retry_used and not _is_closeout:
            # 真·空返回重试：DeepSeek 间歇性返回空 content + 无 tool_calls
            # 一轮对话只重试一次（continue 复用循环体重新调 LLM），避免无限循环
            empty_retry_used = True
            print(
                f"[loop] 🔁 empty response at turn {_turn + 1} — retrying once",
                flush=True,
            )
            continue

        # 收尾轮仍然不说话：**不重试、不判空返回**，让它走完剩余收尾轮 / 落到
        # 预算耗尽出口 —— 那才是真实病因（轮次用完了），而不是「模型返回空内容」。
        if not content and not _malformed_kind and _is_closeout:
            print(
                f"[loop] ⚠️ close-out turn {_turn + 1} produced no text "
                f"(tools already omitted) — budget exit will report the cause",
                flush=True,
            )
            continue

        # ── 畸形 content 形状守卫（GitHub #191）────────────────────────────
        # 模型把推理文本 / 伪工具调用 XML 放进 content 且 tool_calls=0 时，
        # 旧判据会把它当正常最终答复（exit=completed, stop=model_stop）交出去，
        # 而模型想做的操作一件都没执行。处置镜像 empty_retry_used：
        #   ① 首次命中（且不是收尾轮）⇒ 带 steer 重试一次（不把畸形文本写进
        #      上下文 —— 那会变成 in-context 范例，诱发下一次同样输出）；
        #   ② 重试后仍畸形 / 收尾轮命中 ⇒ **不交付原始畸形文本**：exit 走既有
        #      empty_content 语义（异常出口、无 ✅），stop_reason 给可区分的
        #      model_malformed_text_only ⇒ 投递层用病因文案替代空白。
        #   ③ #286：预算按**连续**畸形计 —— 中间只要有工具执行成功就重置
        #      （见上面的 `_turn_tools_applied`）；连续两次仍畸形 ⇒ fail-closed。
        if _malformed_kind:
            _event_fields: dict[str, Any] = {
                "provider": _provider,
                "api_style": _api_style,
                "model": model_name,
                "finish_reason": finish_reason,
                "wrapper_kind": _malformed_kind,
                "content_len": len(_raw_content),
            }
            if not malformed_retry_used and not _is_closeout:
                malformed_retry_used = True
                _retry_steer = malformed_text_retry_text()
                if _retry_steer:
                    messages.append({
                        "role": "user",
                        "content": [{"type": "text", "text": _retry_steer}],
                    })
                _event_meta = wrapper_event_meta(**_event_fields, action="retried")
                record_wrapper_event(_event_meta)
                print(
                    f"[loop] 🧪 malformed text-only reply at turn {_turn + 1} "
                    f"({_malformed_kind}, content_len={len(_raw_content)}, "
                    f"tool_calls=0) — retrying once with a steer",
                    flush=True,
                )
                if audit:
                    audit.log_decision(
                        session_id=session_id,
                        turn_number=_turn + 1,
                        decision_type="malformed_text_retry",
                        summary=(
                            f"Turn {_turn + 1}: content looks like "
                            f"{_malformed_kind} with tool_calls=0 — not a final "
                            f"answer; retrying once with a steer"
                        ),
                        # #256：只记结构化元数据（provider/api_style/model/
                        # finish_reason/wrapper_kind/action/length），**不记**
                        # 原始 wrapper 正文或 CoT。
                        context_snapshot=json.dumps(
                            _event_meta, ensure_ascii=True, sort_keys=True
                        ),
                        model_name=model_name,
                    )
                continue
            _event_meta = wrapper_event_meta(**_event_fields, action="withheld")
            record_wrapper_event(_event_meta)
            print(
                f"[loop] ⛔ malformed text-only reply at turn {_turn + 1} "
                f"({_malformed_kind}, content_len={len(_raw_content)}, tool_calls=0) "
                f"— raw text withheld (stop={STOP_MODEL_MALFORMED_TEXT_ONLY})",
                flush=True,
            )
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="malformed_text_rejected",
                    summary=(
                        f"Turn {_turn + 1}: content still looks like "
                        f"{_malformed_kind} with tool_calls=0 — raw text "
                        f"withheld, stop_reason="
                        f"{STOP_MODEL_MALFORMED_TEXT_ONLY}"
                    ),
                    context_snapshot=json.dumps(
                        _event_meta, ensure_ascii=True, sort_keys=True
                    ),
                    model_name=model_name,
                )
            _last_empty_finish_reason = finish_reason
            return _finish(
                "",
                EXIT_EMPTY_CONTENT,
                max_turns - (_turn + 1),
                _stop_reason=STOP_MODEL_MALFORMED_TEXT_ONLY,
            )

        # ── 可见正文 + reasoning wrapper：剥掉 reasoning，交付可见正文（#256）──
        # 旧行为（#254 前）会把混合形态整段判畸形并重试 / 拒交付；现在按
        # 「剥 reasoning 留正文」处置尾：可见正文已写进 content，这里只记事件。
        if _normalized.wrapper_kinds:
            _event_meta = wrapper_event_meta(
                provider=_provider,
                api_style=_api_style,
                model=model_name,
                finish_reason=finish_reason,
                wrapper_kind=_wrapper_kind,
                action="stripped",
                content_len=len(_raw_content),
            )
            record_wrapper_event(_event_meta)
            if audit:
                audit.log_decision(
                    session_id=session_id,
                    turn_number=_turn + 1,
                    decision_type="malformed_text_normalized",
                    summary=(
                        f"Turn {_turn + 1}: stripped {_wrapper_kind} reasoning "
                        f"wrapper from visible content before persistence / "
                        f"delivery"
                    ),
                    context_snapshot=json.dumps(
                        _event_meta, ensure_ascii=True, sort_keys=True
                    ),
                    model_name=model_name,
                )

        # Tier 2: final text response
        if audit and content:
            audit.log_decision(
                session_id=session_id,
                turn_number=_turn + 1,
                decision_type="text_response",
                summary=content[:500],
                model_name=model_name,
            )

        _print_tool_summary(tool_counts)
        if not content:
            # ── 空返回：**不得**标成「正常收尾」（设计 §D4 判据归位）────────
            # 判据归位之后，消费方（网关投递层）才能回答「这一轮为什么没有内容」
            # 并用一句解释替代空白（`empty_reply_text` 的唯一真源）。
            _last_empty_finish_reason = finish_reason
            _cause = (
                "output budget exhausted (finish=length)"
                if finish_reason == FINISH_LENGTH
                else "LLM returned empty text with no tool calls (after retry)"
            )
            print(
                f"[loop] ⚠️ exit=empty_content at turn {_turn + 1}: {_cause}",
                flush=True,
            )
            return _finish(content, EXIT_EMPTY_CONTENT, max_turns - (_turn + 1))
        # 正常收尾：模型给出了最终文本回复（只有这一条出口算「这一轮结束了」）
        # 停止原因（#135）：上一批工具失败之后模型**没做任何诊断**就直接收了
        # ⇒ ``model_stop_after_tool_error``（review 可据此区分「模型失败即全停」与
        # 正常结束）；先调过诊断工具再收尾 ⇒ 上面已把标记清零 ⇒ ``model_stop``。
        _stop_reason = (
            STOP_MODEL_STOP_AFTER_TOOL_ERROR
            if _last_tool_turn_had_error
            else STOP_MODEL_STOP
        )
        if _is_closeout:
            print(
                f"[loop] ✅ close-out turn produced the final text "
                f"({len(content)} chars) — run completed inside the reserved turn",
                flush=True,
            )
        return _finish(
            content,
            EXIT_COMPLETED,
            max_turns - (_turn + 1),
            _stop_reason=_stop_reason,
        )

    # ── 空转熔断出口 · Tool-loop breaker exit ─────────────────────────────
    # 不给「最后一段文本」：那会让用户误以为这一轮正常结束。直接给停下来的理由
    # 与可核对的事实（工具名 + 参数），让人能判断是工具坏了还是模型跑偏了。
    if _tool_loop_notice:
        _print_tool_summary(tool_counts)
        print(
            f"[loop] 🛑 exit=tool_loop_repeated at turn {_turn + 1}",
            flush=True,
        )
        return _finish(_tool_loop_notice, EXIT_TOOL_LOOP_REPEATED, 0)

    # ── 中断出口（显式 /stop）· Interrupt exit ────────────────────────────
    # 返回**部分结果**：模型最后留下的文本（没有则回退到最近一段非空输出）。
    # 与 max_turns 出口同一条纪律：不编造、不拼接工具输出 —— 用户要的是「停下来
    # 并告诉我进行到哪了」，不是一份事后拼出来的假报告。
    if _interrupt_reason is not None:
        _print_tool_summary(tool_counts)
        _partial = content or _last_content
        _completed_tools = sum(tool_counts.values())
        _last_interrupt_reason = _interrupt_reason
        print(
            f"[loop] ⏹ exit=interrupted at turn {_interrupt_turn}: "
            f"reason={_interrupt_reason!r}, {_completed_tools} tool call(s) completed, "
            f"partial text {len(_partial or '')} chars",
            flush=True,
        )
        # 🔴 中断事件落 audit（可审计：谁在什么时候让哪个 run 停下、留下多少进度）
        if audit:
            audit.log_decision(
                session_id=session_id,
                turn_number=_interrupt_turn,
                decision_type="interrupt",
                summary=(
                    f"Turn {_interrupt_turn}: interrupted by explicit user request "
                    f"({_interrupt_reason}); partial result returned "
                    f"({_completed_tools} tool call(s) completed)"
                ),
                context_snapshot=_interrupt_reason[:STEER_MAX_CHARS],
                model_name=model_name,
            )
        return _finish(
            _partial,
            EXIT_INTERRUPTED,
            max_turns - max(_interrupt_turn, 1),
        )

    # Max turns exhausted — return whatever content we have
    # 打标：这一轮是**预算耗尽**收尾，交回去的最后一段非空输出可能是中间态文字，
    # 上层产出守卫据此跳过 / 降级校验（复盘 §五 P0-C）。
    _print_tool_summary(tool_counts)
    if not content:
        # 区分两种「兜底」情形，便于事后排查（不编造内容、不拼接工具输出）。
        if _last_content:
            print(
                f"[loop] ⚠️ exit=max_turns_exhausted: {max_turns} turns used, "
                f"content empty, returned _last_content ({len(_last_content)} chars)",
                flush=True,
            )
        else:
            print(
                f"[loop] ⚠️ exit=max_turns_exhausted: {max_turns} turns used, "
                f"content empty, no fallback available",
                flush=True,
            )
    # 兜底：content 是**最后一轮**的返回值 —— 若最后一轮在调工具，它是空字符串，
    # 模型连一句话都没留下就返回了。此时回退到「最后一段非空输出」（通常是
    # 中间结论，如「已完成 X，接下来…」），比空字符串有价值得多。
    # 🔴 连中途叙述都没有（零文字预算耗尽）⇒ 用与空回复同一句真源文案补齐：
    #    文案说的是「轮次耗尽」，**空串绝不交给投递层**（设计 §十一）。
    _final_text = content or _last_content
    if not _final_text:
        _final_text = empty_reply_text(EXIT_MAX_TURNS_EXHAUSTED)
    return _finish(_final_text, EXIT_MAX_TURNS_EXHAUSTED, 0)


async def agent_loop_outcome(
    user_message: str,
    config: dict[str, Any],
    registry: ToolRegistry | None = None,
    *,
    loader: SkillLoader | None = None,
    profile: str | None = None,
    session_history: list[dict[str, str]] | None = None,
    ctx: AgentContext | None = None,
    reporter: Any = None,
    session_id: str = "",
    steer_text: str | None = None,
    steer_provider: Any = None,
    interrupt_provider: Any = None,
    summary_wake: dict[str, Any] | None = None,
    identity: Any = None,
) -> RunOutcome:
    """跑一轮并返回结构化结局 —— 带 MCP run 租约的公开入口 · Public run entry.

    行为与 :func:`_agent_loop_outcome_impl` 一致；这一层只多做一件事：**每次 run
    持有 MCP 管理器租约**（``acquire_run`` → ``finally: release_run``），于是：

      - run 期间该 Profile 的 MCP 连接不会被空闲 TTL 关掉（长任务保活）；
      - 正常收尾 / 异常 / 取消（``CancelledError``）都归还租约；
      - 无 ``mcp.servers`` 配置、非 AGENT 身份、或装配没有 profile ⇒ 不碰经理单例
        （「没用 MCP = 零副作用」）。

    参数语义同 :func:`_agent_loop_outcome_impl`（含 ``identity``：只有 AGENT 身份
    的装配才拿 MCP 工具）。
    """
    from ..mcp.tool_registration import acquire_run_lease, release_run_lease

    lease = await acquire_run_lease(profile, config=config, identity=identity)
    try:
        return await _agent_loop_outcome_impl(
            user_message,
            config,
            registry=registry,
            loader=loader,
            profile=profile,
            session_history=session_history,
            ctx=ctx,
            reporter=reporter,
            session_id=session_id,
            steer_text=steer_text,
            steer_provider=steer_provider,
            interrupt_provider=interrupt_provider,
            summary_wake=summary_wake,
            identity=identity,
        )
    finally:
        # 归还路径不产生真正挂起点（见 release_run_lease 文档）⇒ 取消路径上也能还清
        await release_run_lease(lease)


async def agent_loop(
    user_message: str,
    config: dict[str, Any],
    registry: ToolRegistry | None = None,
    *,
    loader: SkillLoader | None = None,
    profile: str | None = None,
    session_history: list[dict[str, str]] | None = None,
    ctx: AgentContext | None = None,
    reporter: Any = None,
    session_id: str = "",
    steer_text: str | None = None,
    steer_provider: Any = None,
    interrupt_provider: Any = None,
    summary_wake: dict[str, Any] | None = None,
    identity: Any = None,
) -> str:
    """跑一轮，只返回正文（旧签名 · Legacy signature）。

    与 :func:`agent_loop_outcome` 是**同一条实现**的两种出口：这里只取
    ``outcome.text``，行为与改动前逐字一致。需要按退出原因分流（投递层加不加 ✅、
    包不包 ⏸ / ⏹ 信封）的调用方请直接用 :func:`agent_loop_outcome` —— 读模块级
    :func:`last_exit_reason` 在并发下会串台（设计 docs/design/core-loop.md §十一）。
    """
    outcome = await agent_loop_outcome(
        user_message,
        config,
        registry=registry,
        loader=loader,
        profile=profile,
        session_history=session_history,
        ctx=ctx,
        reporter=reporter,
        session_id=session_id,
        steer_text=steer_text,
        steer_provider=steer_provider,
        interrupt_provider=interrupt_provider,
        summary_wake=summary_wake,
        identity=identity,
    )
    return outcome.text


async def agent_loop_with_audit(
    user_message: str,
    config: dict[str, Any],
    registry: ToolRegistry | None = None,
    *,
    loader: SkillLoader | None = None,
    profile: str | None = None,
    session_history: list[dict[str, str]] | None = None,
    ctx: AgentContext | None = None,
    reporter: Any = None,
    session_id: str = "",
    steer_text: str | None = None,
    steer_provider: Any = None,
    interrupt_provider: Any = None,
    summary_wake: dict[str, Any] | None = None,
    identity: Any = None,
) -> tuple[str, list[Any]]:
    """Run the agent loop and also return the tool call audit trail.

    Same behavior as :func:`agent_loop`, but additionally returns the list of
    ``ToolCallRecord`` objects collected during this run, so that
    ``PostLoopGuard`` can cross-validate the response against the flow
    manifest's required tool calls.

    ``steer_text`` / ``steer_provider`` 与 :func:`agent_loop` 同义，原样透传：
    flow 场景（有 manifest）同样支持忙碌中注入，注入本身落 audit trail
    （``decision_type="steer_injection"``，与工具调用同一条审计链）。

    ``interrupt_provider`` 亦原样透传：显式中断（``/stop``）在检查点生效时
    返回部分结果，并落 ``decision_type="interrupt"`` 审计记录；调用方可用
    :func:`last_interrupt_reason` 判断本次 run 是否为「用户要求停下」（据此
    跳过 PostLoopGuard 的自查重试，别把部分结果覆盖掉）。

    Returns:
        (response_text, audit_trail): LLM 回复 + ToolCallRecord 列表
    """
    if registry is None:
        # 与 ``agent_loop`` 同一真源、同一条默认装配路径（避免只修一条路径）
        # Same single source and assembly path as ``agent_loop``.
        registry = await _assemble_registry(
            config, profile=profile, identity=identity
        )
    if session_id:
        registry.set_session_id(session_id)
    # 0.8.0 · #213：审批作用域 ``session`` 的衰减边界 = 运行时 session id（同一 run 起点）。
    _set_guard_session_id(session_id or "")

    content = await agent_loop(
        user_message,
        config,
        registry=registry,
        loader=loader,
        profile=profile,
        session_history=session_history,
        ctx=ctx,
        reporter=reporter,
        session_id=session_id,
        steer_text=steer_text,
        steer_provider=steer_provider,
        interrupt_provider=interrupt_provider,
        summary_wake=summary_wake,
        identity=identity,
    )
    return content, registry.get_tool_call_records()


def _print_tool_summary(counts: dict[str, int]) -> None:
    """Print a summary of tool invocations to stderr."""
    if not counts:
        print("[shepherd] No tools were used.", file=sys.stderr)
        return
    total = sum(counts.values())
    parts = [f"{name}: {n}" for name, n in sorted(counts.items())]
    print(
        f"[shepherd] Tools used ({total} total): " + ", ".join(parts),
        file=sys.stderr,
    )


def _load_soul(profile: str | None) -> str:
    """Load soul.md for *profile* from standard locations.

    Search order:
      1. <cwd>/soul.md
      2. ~/.shepherd/profiles/<profile>/soul.md
    """
    import os
    candidates = [os.path.join(os.getcwd(), "soul.md")]
    if profile:
        candidates.append(
            os.path.expanduser(f"~/.shepherd/profiles/{profile}/soul.md")
        )

    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r") as f:
                    return f.read().strip()
            except Exception:
                pass
    return ""
