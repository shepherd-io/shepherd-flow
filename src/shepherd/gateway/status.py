"""StatusReporter — multi-platform status output layer with i18n.

Provides an abstract base for emitting gateway status events with
pluggable platform adapters (CLI, Feishu, Flute, Journald, Null) and
locale-aware translations.

LocaleManager 已抽到 `shepherd.locales`（含 en 回退 + `locales check` 同步校验）。
本模块 re-export 保持向后兼容。

Design: docs/design/ack-and-status.md
Design: docs/design/ack-and-status.md
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..locales import LocaleManager
from ..message_form import CONTENT_MARKDOWN, CONTENT_PLAIN, RichForm
from . import card_topic, chat_policy, feishu_cot, group_topic, story_card
from .adapter_base import edit_limit_per_message, has_edit_capability
from .delivery import KIND_FRAMEWORK_EVENT, MAX_MSG_LEN
from .error_notice import format_run_error_notice

logger = logging.getLogger(__name__)

# 审批类工具列表：状态必须提前可见（绕过节流窗口）· Approval-gated tools whose
# status must be visible BEFORE the approval card (bypass the throttle window).
# 扩展新审批工具（code.modify / plugin.install 等）时在此追加。
#
# 🔴 粒度是「工具名」，而命中本集合的后果**不止「可见性」**（2026-09-27 更正）：
#   命中 ⇒ `core/loop.py` 以 ``force=True`` 上报 ⇒ ①封组、**自成一条消息**
#   （不并入工具消息组）②**保留 ✅ 完成行**（方案 B 只杀非 force 的完成行）。
#   故本集合只放**整体都需要人类授权**的工具。
#
#   反例（已移出）：``cron`` 是单工具多 action，只有 ``remove`` 需审批 —— 放进
#   本集合会让只读的 ``list`` / ``show`` 也自成一条消息、多一条完成行。原注释
#   记作「仅影响可见性，无行为变更」，该判断不成立。移出后 remove 的审批可见性
#   不受影响：它由审批引擎独立发卡（``tools/cron_tool.py`` ·
#   ``action='cron.remove'``，600s + ``approval_guard``），与状态层无关。
#
# Granularity is per **tool name**, and membership does more than un-throttle:
# it makes the reporter see ``force=True`` ⇒ its own message (not grouped with
# other tool lines) + a retained ✅ done line. Only tools gated **as a whole**
# belong here. `cron` was removed (only its `remove` action is gated; that
# approval is delivered by the approval engine, not by this set).
# story_archive 同为工具名粒度：归档**闸门命中时**才发授权卡（未完成 / 本会话新建
# ⇒ 见 tools/story_archive.py），但闸门判据在 called 阶段拿不到 ⇒ 一律提前可见
# （与 cron 同款取舍：多一条可忽略的 ⏳ 行，换来「状态先于授权卡」必达）。
# story_archive is also per-tool granularity: only gated archives send a card, but
# the gate cannot be evaluated at `called` time — same trade-off as `cron`.
#
# 🔴 **本集合现由动作级声明派生**（P3 修订 · docs/design/tool-system.md §5.2）：
#   判据 = 「**每一个**动作都要人类审批」（:func:`tool_policy.approval_tools`），
#   真源在各工具定义的 ``"policy"`` 里（``approval="P0"``）。⇒ 「哪些工具进本集合」
#   不再是一份手抄名单，也不可能与审批引擎读到的声明漂移。
#   ⚠️ 混合工具（如 cron：只有 remove 要审批）**不进本集合** —— 与上面那条 2026-09-27
#      的更正一致（工具级投影取「整体需授权」，动作级真源问
#      ``tool_policy.approval_required``）。
# This set is now **derived from the per-action declarations**: membership means
# "every action of this tool needs a human". Mixed tools stay out.
#
# 🔴 **惰性求值（PEP 562）—— 模块导入期不 import ``shepherd.tools``**：
#    ``gateway.status`` 被 ``gateway/__init__`` 导入，而 ``gateway`` 又在
#    ``shepherd.cron`` 的初始化链条里（``cron.__init__`` → ``cron.scheduler`` →
#    ``cron.delivery`` → ``gateway.delivery_channels`` → ``gateway/__init__``）。
#    模块级 ``from ..tools import tool_policy`` 会在那一刻把**整个 tools 包**拉
#    进来（``tools/__init__`` → ``tools.cron_tool`` → ``cron.scheduler``，而后者
#    还是半初始化：它卡在自己的 ``from . import delivery``）⇒ ``ImportError``。
#    实测症状：``import shepherd.cron`` / ``import shepherd._feishu_bridge`` 直接
#    失败，以 ``-m`` 方式启动独立执行体也整条起不来（子进程 rc≠0），
#    174 个模块里 8 个 import 冒烟不过。
#    ⇒ 真源不变（仍是 :func:`shepherd.tools.tool_policy.approval_tools`），只把
#      **读的时机**挪到调用方第一次访问 ``status.APPROVAL_TOOLS`` 那一刻，并缓存。
# Lazy (PEP 562): importing this module must not drag the whole ``tools`` package
# into the ``shepherd.cron`` initialisation chain (that would close an import cycle).
_APPROVAL_TOOLS: frozenset[str] | None = None


def approval_tools() -> frozenset[str]:
    """审批类工具集（**派生自动作级声明**，首次调用时解析并缓存）· Lazy + cached.

    ⚠️ 与 :data:`APPROVAL_TOOLS` 同一个值 —— 模块内部一律用本函数（不依赖
       「谁先访问过模块属性」这种隐式顺序），外部消费者继续读 ``status.APPROVAL_TOOLS``。
    """
    global _APPROVAL_TOOLS
    if _APPROVAL_TOOLS is None:
        from ..tools import tool_policy

        _APPROVAL_TOOLS = tool_policy.approval_tools()
    return _APPROVAL_TOOLS


def __getattr__(name: str) -> Any:
    """模块级惰性属性（PEP 562）· Lazy module attribute.

    让 ``from shepherd.gateway.status import APPROVAL_TOOLS``（以及 ``status.APPROVAL_TOOLS``）
    与改前**逐字同款可用**，只是取值推迟到第一次访问。
    """
    if name == "APPROVAL_TOOLS":
        return approval_tools()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# 查询类工具（db_query 形态）arg 预览正则 · Query-class arg preview regexes.
# 目标表名提取优先级 · Target-table extraction priority:
#   a. sqlite_master 结构查询 → name='xxx' 的目标表名（schema 查询意图）
#   b. 普通查询 → FROM/JOIN 后第一个主表名（多表取第一个）
#   c. 提取失败 → SQL 折叠空白后前 40 字符（预览总长仍受 60 截断约束）
_SQL_SQLITE_MASTER_RE = re.compile(r"\bsqlite_master\b", re.IGNORECASE)
_SQL_TARGET_NAME_RE = re.compile(
    r"""\bname\s*=\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""", re.IGNORECASE
)
_SQL_FROM_RE = re.compile(r"\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]*)", re.IGNORECASE)

# 动作模板占位符 · Action-template placeholders (设计 §2.8.3).
#   ``{key}``         —— 必填：缺参 ⇒ KeyError ⇒ 回落通用字段扫描（既有行为不变）
#   ``{key:默认值}``  —— 带默认值：缺参/空值 ⇒ 取默认值（**不得**回落成「查看列表」
#                        这类零信息文本 —— 那等于不给人类判断依据）
# 相邻的占位符构成一个**片段组**：按 ``_ARG_FRAGMENT_SEP`` 连接、空片段丢弃。
# 一个模板可因此承载多个「有判别价值的参数」（如 story(action="list") 的 status + verbose）。
_TPL_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^{}]*))?\}")

#: 片段组连接符（仅用于相邻占位符之间；全空 ⇒ 整组为空，不留悬空分隔符）
_ARG_FRAGMENT_SEP = " · "

# 通用字段扫描的候选键（**固定顺序** —— 键序不参与呈现，设计 §2.8.3）：
# 按「人类最想知道哪个字段」排序，而不是按模型传参的键序。
# 后三项是各自工具的**载荷字段**（看板工具的任务号 / clarify 的提问 /
# delegate_task 的目标）：不登记就只能按字典序碰运气，会把「x」这类上下文碎片
# 顶上来，也会让同一组参数的呈现随键序漂移。
_GENERIC_ARG_KEYS = (
    "command", "path", "query", "content", "message", "title", "url", "pattern",
    "goal", "question", "task_id",
)

#: **结构类参数**（不参与通用字段扫描）· Structural args excluded from the scan.
#: ``action`` 是动作模板的**选择器**，已经体现在 label + 动作模板里；回落扫描再
#: 复述一遍只是噪音（``story(action="view")`` 缺 ``story_id`` 时应回落成空串，
#: 而不是把 "view" 当成有信息量的预览）。合并工具（§3.4）后这条口径变得**必需**：
#: 否则每个「模板缺必填参」的调用都会在工具行尾巴上多出一个动作名。
_STRUCTURAL_ARG_KEYS: frozenset[str] = frozenset({"action"})


def _arg_value_token(value: Any) -> str:
    """占位符取值 → 语言文件 ``tool.arg_label.*`` 的查表 token。

    - 布尔 ⇒ ``"true"`` / ``"false"``（小写，YAML 里必须写成带引号的键）
    - 其余 ⇒ ``str(value)``
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)

# Tool icons are language-independent: keep them in code, not in locale files.
# Locale tool.label.* carries only the pure word; _tool_label assembles
# the display label as "{icon} {word}".
TOOL_ICONS: dict[str, str] = {
    "read_file": "📖",
    "write_file": "🖋️",
    "search_files": "🔍",
    # 只读目录清单（list_dir · 0.8.0 · #232）：📂 空闲 —— 📁 属 project_list、🗂️ 属
    # story_archive / workspace，不共用（单动作 ⇒ 无动作级图标）。
    "list_dir": "📂",
    # 只读 git 检查（git · 0.8.0 · #232）：🌿 空闲 —— 六动作共用工具级图标
    "git": "🌿",
    "patch": "🩹",
    "terminal": "💻",
    "process": "⚙️",
    "web_search": "🌐",
    "web_extract": "📄",
    "send_message": "💬",
    "clarify": "❓",
    "text_to_speech": "🔊",
    # 技能工具（单工具五动作 · §3.4 合并）—— 图标沿用原「技能集」的 📚
    "skill": "📚",
    "fact_store": "🧠",
    "fact_feedback": "👍",
    "execute_code": "🐍",
    "db_query": "🗄️",
    "delegate_task": "🤝",
    # ── 看板工具图标已移除 · Kanban tool icons removed ──
    # 曾为一个「已实现 · 未接线」的看板工具面预留 9 个图标。该能力已废弃：
    # 工具从未接进注册表，数据表恒空，且技能/感知层持续把「看板」当既有能力
    # 注入模型 —— 属于僵尸层。需要任务分派请走 Story → Task → 牧笛。
    # 不保留占位：占位会让下一个读代码的人以为它只是「还没接」。
    #
    # ── story 家族（§3.4 合并 · 12 个逐动词工具 → 5 个）────────────────────
    # 只登记**工具级**图标：动作级替换见下面的 TOOL_ACTION_ICONS（查看类例外）。
    # story 沿用旧「需求集」的 📋（六动作共用，view 由动作图标换成 👀）；
    # story_flow 用 🚦（「流程走到哪一步」）—— 全库空闲，无撞车。
    "story": "📋",
    "story_flow": "🚦",
    "story_delete": "🗑️",
    "story_archive": "🗂️",
    "story_approval": "🔐",
    # issue 新名（过渡期同图标；旧名继续可用）
    "issue": "📋",
    "issue_flow": "🚦",
    "issue_delete": "🗑️",
    "issue_archive": "🗂️",
    "issue_approval": "🔐",
    "project_create": "🏗️",
    "project_list": "📁",
    # 群 → 项目绑定（bind_project）：🔗 = 把群和项目连起来
    "bind_project": "🔗",
    "todo": "📋",
    # 后加工具的图标（工具注册表 ↔ 图标表必须同增同减；覆盖由单测守护）
    "cron": "⏰",
    "list_flute_agents": "🎵",
    "write_signal": "📡",
    # 记忆写入通道（remember）：💡 = 「点亮一条自己的经验」。
    # 与 fact_store 的 🧠 区分 —— 同属记忆，但一个是沉淀的事实、一个是 Agent 自己下的结论。
    "remember": "💡",
    # 跨实例只读会话检索（session_search）：🔎 与 search_files 的 🔍 区分
    # —— 一个搜文件内容、一个搜历史会话。
    "session_search": "🔎",
    # 工作区落点与临时区生命周期（workspace 工具）：🗂️ = 三类落点分格存放。
    # 与 story_archive 共图（归档/落点同属「收起来」），工具名仍可判别。
    "workspace": "🗂️",
    # 项目知识库只读入口（knowledge 工具）：📔 = 翻开的项目笔记。
    # 与 read_file 的 📖 / skill 的 📚 区分 —— 一个读文件、一个读技能、一个读项目库。
    "knowledge": "📔",
    # 牧笛收尾**声明**（投递归属）：声明 = 交出去的那条终结答复 ⇒ 终点旗。
    "declare_closure": "🏁",
    # 智能体工具（#231）：派发/等待/结果收集 —— 🤖 = 「一个独立的智能体」，
    # 与 delegate_task 的 🤝（把任务交出去的动作）区分（🤝 原本被两者共用）。
    "subagent": "🤖",
}

# 🔴 动作图标是**例外**，不是常态：默认显示**工具图标**；只有「查看类」动作
#    做特殊替换（查看 👀 / 列表 📋 —— 与既有工具复用，不按工具新造）。
#    为什么收窄到这个口径：按「意义不同就替换」会**无限膨胀**（每个工具每动作
#    一个图标）且与文案符号撞车 —— ⏱️ 就同时表示「等待」和「超时」。
#    判据：tests/test_status_reporter.py::TestProcessToolActionLabelsIcons
#          （非查看类动作必须回落工具图标：process.wait / process.kill）
#
# ⚠️ 存量说明：`story_approval`（早期合并式审批工具）与已并入 `skill` 的
#    `skill_publish` 曾登记逐动作图标 —— 属**早期存量，不再扩大**。
#    （`skill` 合并后 `skill_publish` 那组自然消失。）
#    Legacy note: story_approval's per-action icons predate this rule and are
#    grandfathered; no new per-action icons beyond the view/list family.
# The action-icon choice is language-independent (shared by zh and en).
TOOL_ACTION_ICONS: dict[str, dict[str, str]] = {
    "story_approval": {
        "request": "⏳",
        "decide": "✅",
        "resume": "▶️",
        "list": "📋",
    },
    "story": {
        # 六动作合并工具：只把「查看一条 Story」换成 👀（查看类例外），
        # 其余动作（create / list / bind / flow_bind / owner）回落工具图标 📋。
        "view": "👀",
    },
    "issue": {
        "view": "👀",
    },
    "skill": {
        "view": "👀",
        "list": "📋",
    },
    "knowledge": {
        # 查看类例外：读入口文件换成 👀；search 回落工具图标 📔（检索不是「查看」）。
        "view": "👀",
    },
    "process": {
        "list": "📋",
        "poll": "👀",
        "log": "👀",
    },
}


# ═══════════════════════════════════════════════════════
# 模型主动调用的持久化工具 ⇒ 框架事件 · Persistent tools ⇒ framework events
# ═══════════════════════════════════════════════════════
# 设计 design-message-visual-tiers-v1.0 §二：框架事件有**两个来源** ——
#   ① 机制层：框架自动动作（run_feishu 的 ``_notify_*`` 系列）
#   ② 模型层：**智能体主动调用的持久化工具**（本集合）
# 两类都必须走框架事件形态（``post`` + ``md`` 高辨识），否则用户会把「系统的
# 持久变更」读成「助手处理中的回执」。
# 🔴 事故（本集合的由来）：``🗂️ 需求: 归档 story-b483744f`` 以工具进度灰字呈现
#    ⇒ 用户认不出这是系统事件（v1.0 只覆盖了来源 ①，漏了来源 ②）。
#
# 判据（一句话）：「这次调用**改变了系统的持久状态**吗？」
#   是 ⇒ 框架事件（:func:`is_persistent_change` 为真）
#   否（失败 / 拒绝 / 未落持久对象）⇒ 工具进度灰字（保持轻量，不升级）
FRAMEWORK_EVENT_TOOLS: tuple[str, ...] = (
    "story",
    "story_flow",
    "story_archive",
    "story_delete",
)

# 这批工具的框架事件**已由工具自身回调发出**（``tools/story_flow._notify`` →
# 网关 ``_deliver_out(kind=framework_event)``）⇒ 状态层只做静默（不补发第二条）：
#   · story_flow(action="advance")   成 / 败两分支都发（advanced / advance_rejected）
#   · story_flow(action="complete")  仅成功分支发（completed）；拒绝分支无事件 ⇒ 不成事件
#     （回落路径由适配器定：逐行输出型 CLI／journald 仍打印完成行；
#      飞书按方案 B 不发非 force 完成行 —— 拒绝理由由 Agent 回复正文承载）
FRAMEWORK_EVENT_CALLBACK_TOOLS: frozenset[str] = frozenset(
    {"story_flow"}
)


def _canonical_event_tool(tool_name: str) -> str:
    """把工具名折算成本层认的**规范名**（别名 → 声明名）· Canonicalize an alias.

    ``issue*`` 是 ``story*`` 的新名字（真源 :data:`shepherd.tools.tool_policy.TOOL_ALIASES`）：
    别名描述宣称「参数与行为完全一致」⇒ 框架事件层必须**逐字等价**。所以入口统一
    折算成规范名，事件表 / 信号表 / 卡片意图表仍只登记**一份**规范名（不抄第二套键表）。

    ⚠️ 惰性 import —— 与 :func:`approval_tools` 同一个理由：模块导入期不得把整个
       ``tools`` 包拉进 ``cron`` 的初始化链条（那会闭合导入环）。

    Args:
        tool_name: 工具名（模型实际调用名，可能是别名）。

    Returns:
        规范名（``issue*`` ⇒ ``story*``）；未登记的别名原样返回（不影响其他工具）。
    """
    from ..tools import tool_policy

    return tool_policy.canonical_tool(tool_name)


#: 各工具的「持久变更」信号 · Persistent-change signals per tool.
#: 命中 ⇒ **系统持久对象已变更** ⇒ 框架事件；未命中 ⇒ 不成事件
#: （回落路径由适配器定：逐行输出型照打印完成行；飞书不发非 force 完成行）。
#: 值里的候选用 ``==`` 比较（``True`` 不算命中字符串，反之亦然）。
_PERSISTENT_CHANGE_SIGNALS: dict[str, tuple[tuple[str, tuple[Any, ...]], ...]] = {
    # story(action="create") 只认**建 Story**：建 phase / task 属结构细化（过程性、高频），
    # 把过程信息也做醒目 = 噪音²，反而淹没真事件 ⇒ 不成事件（故不成醒目事件）。
    # 回落路径由适配器定：逐行输出型 CLI／journald 仍打印该调用；
    # 飞书按方案 B 不发非 force 完成行 ⇒ 结构细化在飞书侧静默（有意接受）。
    #
    # ⚠️ 信号判据是**结果字段级**（不是动作级）：合并后 ``story`` 承载六个动作，
    #    只有 create-建-Story 的返回值带 ``created="story"`` ⇒ 其余动作
    #    （list / view / bind / flow_bind / owner）自然不命中、不升级成事件。
    #    ``story_flow`` 同理：progress 的返回值不含 advanced/completed ⇒ 不命中。
    #    ⇒ 合并**没有**放宽「谁算持久变更」这条口径（判据逐条对齐旧九兄弟）。
    "story": (("created", ("story",)),),
    "story_archive": (("status", ("archived", "reopened")),),
    "story_delete": (("status", ("deleted",)),),
    "story_flow": (("advanced", (True,)), ("completed", (True,))),
}


def is_persistent_change(tool_name: str, data: dict | None) -> bool:
    """这次工具调用**改变了系统的持久状态**吗 · Did the call change persistent state?

    Args:
        tool_name: 工具名（未登记的持久化工具 ⇒ ``False``）。
        data: 工具返回 JSON（解析后）；``None`` / 非 dict / 带 ``error`` ⇒ ``False``。

    Returns:
        命中该工具的持久变更信号 ⇒ ``True``（⇒ 框架事件）；否则 ``False``。
    """
    if not isinstance(data, dict) or data.get("error"):
        return False
    tool_name = _canonical_event_tool(tool_name)
    for field, expected in _PERSISTENT_CHANGE_SIGNALS.get(tool_name, ()):
        value = data.get(field)
        for candidate in expected:
            if type(value) is type(candidate) and value == candidate:
                return True
    return False


def parse_tool_json(result: str) -> dict | None:
    """解析工具返回的 JSON 对象（非 JSON / 非对象 ⇒ ``None``）· Parse tool JSON."""
    if not result or not isinstance(result, str):
        return None
    text = result.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def callback_notified(tool_name: str, data: dict | None) -> bool:
    """工具回调是否**已**为该调用发出框架事件 · Did the tool callback already notify?

    配套 :data:`FRAMEWORK_EVENT_CALLBACK_TOOLS`：``True`` ⇒ 状态层静默（不补发）。
    """
    if not isinstance(data, dict):
        return False
    if _canonical_event_tool(tool_name) == "story_flow":
        # ``story_flow._notify``：advance 成 / 败两分支都发
        #   （advanced（含 all_done） / advance_rejected）；complete 仅成功分支发
        #   （completed）—— complete 的**硬拒绝**不发事件 ⇒ 回落进度行（拒绝要看得见）。
        # ⚠️ 合并后同一工具三个动作共用一个判据，判据必须**逐条对齐旧九兄弟**：
        #    · progress 的返回值不含 advanced / completed ⇒ 自然不命中；
        #    · advance 的拒绝与 complete 的拒绝都带 ``rejected: True``，靠
        #      ``hard_reject``（只有 complete 的拒绝有）把两者分开 ——
        #      否则 complete 的拒绝会被误判成「已发过事件」而静默丢失 ❌ 行。
        if data.get("completed") is True:
            return True
        if data.get("advanced") is not None:
            return True
        return data.get("rejected") is True and data.get("hard_reject") is not True
    return False


#: 框架事件投递点（网关注入）· Framework-event sink, injected by the gateway.
#: 形如 ``fn(chat_id, text) -> None``；网关用 ``_deliver_out(..., kind=framework_event)``
#: 注入 —— **与 Agent 回复同一投递层**（形态判定 / 降级 / 审计 / Outbound Guard
#: 都不被绕过 · 设计 §四）。未注入 ⇒ 回落适配器直发（形态不降级，见
#: :meth:`FeishuStatusReporter._emit_framework_event`）。
_framework_event_sink: Optional[Callable[[str, str], None]] = None


def set_framework_event_sink(fn: Optional[Callable[[str, str], None]]) -> None:
    """注入框架事件投递点 · Inject the framework-event sink (gateway init).

    Args:
        fn: ``fn(chat_id, text) -> None``；传 ``None`` 注销（测试 / 单实例网关）。

    ⚠️ 与 ``_notify_*`` 系列同一条路径：网关侧 = ``_deliver_out(kind=KIND_FRAMEWORK_EVENT)``
    ⇒ 框架事件必然 ``post`` + ``md``（高辨识）。
    """
    global _framework_event_sink
    _framework_event_sink = fn


def get_framework_event_sink() -> Optional[Callable[[str, str], None]]:
    """当前框架事件投递点（未注入 ⇒ ``None``）· Current sink."""
    return _framework_event_sink


#: 需求生命周期卡片**出站口**（网关注入）· Story-card sink, injected by the gateway.
#: 形如 ``fn(chat_id, form, *, event, story_id) -> bool``：``True`` = 卡片已发出
#: （或同一事件在去重窗口内已发过）；``False`` = 没发出去 ⇒ 状态层回落**既有文本
#: 事件**（消息绝不丢，设计 §5.3）。
#:
#: 为什么是注入而不是状态层直发：状态层不知道「话题锚点怎么取、卡片怎么渲染、
#: 卡片走哪条 API」—— 那些都是网关/适配器的事。这里只交出**意图**（RichForm）。
_story_card_sink: Optional[Callable[..., bool]] = None


def set_story_card_sink(fn: Optional[Callable[..., bool]]) -> None:
    """注入生命周期卡片出站口 · Inject the story-card sink (gateway init).

    Args:
        fn: ``fn(chat_id, form, *, event=..., story_id=...) -> bool``；
            传 ``None`` 注销（测试 / 非飞书网关）。
    """
    global _story_card_sink
    _story_card_sink = fn


def get_story_card_sink() -> Optional[Callable[..., bool]]:
    """当前生命周期卡片出站口（未注入 ⇒ ``None``）· Current story-card sink."""
    return _story_card_sink


#: 工具组**封组信号**接收器（网关注入）· Tool-group break-signal sink.
#: 形如 ``fn(kind, target) -> None``。**投递点**每投出一条消息就回传一次
#: （``delivery.DeliveryEngine`` 的 ``on_delivered``）——「一条独立的消息出现在
#: 聊天里」本身就是**中断事件**，工具组必须在此封组（设计 §2.8.2 ③）：
#:
#:   · 回复正文 / 框架事件 / 独立进度提示（长任务心跳、忙碌回执）⇒ 封组
#:   · 于是**组内演进、组间分隔**：时间线顺，两组工具调用不会交错
#:
#: 未注入 ⇒ 零副作用（无编辑能力的平台与本信号无关）。
_tool_group_break_sink: Optional[Callable[[str, str], None]] = None


def set_tool_group_break_sink(
    fn: Optional[Callable[[str, str], None]]
) -> None:
    """注入工具组封组信号接收器 · Inject the tool-group break sink.

    Args:
        fn: ``fn(kind, target) -> None``；传 ``None`` 注销（测试 / 单实例网关）。
    """
    global _tool_group_break_sink
    _tool_group_break_sink = fn


def get_tool_group_break_sink() -> Optional[Callable[[str, str], None]]:
    """当前封组信号接收器（未注入 ⇒ ``None``）· Current sink."""
    return _tool_group_break_sink


def notify_tool_group_break(kind: str = "", target: str = "") -> None:
    """投递点回传：某条消息已投出 ⇒ 通知报告器封组 · Delivery-point callback.

    与 ``_run_processing_hook`` 同一纪律：**接收器异常静默吞掉** —— 分组是体验
    增强，**绝不能**成为消息投递通路上的新故障点（投一条消息而已，不该因它失败）。
    """
    sink = _tool_group_break_sink
    if sink is None:
        return
    try:
        sink(kind, target)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════
# 回合归属（过程面选路）· Turn origin — which channel/conversation this turn is
# ═══════════════════════════════════════════════════════
#
# 为什么需要它：报告器是**进程级**的（一个网关一个实例），而工具行该去哪一路
# **每回合不同** —— 飞书报告器能硬绑 `chat_id`，牧笛不能（牧笛的会话号每条入站
# 都不一样，而且入站里状态机会话号是 `legacy_conversation_id`（旧帧的
# `conversation_id`），拿来上报进度必然 404；进度要用**统一会话号** `cv_…`，
# 即统一帧的 `conversation_id` / `unified_conv_id`）。
#
# 所以「本回合是哪条通道、哪个会话、对端是人还是智能体」必须随**上下文**走：
#
#   · 飞书 / 定时 / 单测回合 ⇒ 取默认值（``platform=""``）⇒ 牧笛报告器 **no-op**
#   · 牧笛入站 ⇒ ``run_feishu._on_flute_message`` 置位（对端 ＋ 会话 ＋ 角度）
#
# 🔴 **``contextvars``，不是进程级全局**：同一进程里两条通道可以并发（实测：人类
#   回合跑 ``msg-worker`` 线程、牧笛回合跑 ``flute-poll`` 线程），进程级全局会被
#   另一条通道覆盖 ⇒ 工具行落到别人的会话上。与 ``tools.send_message._round_*``
#   同一处置：值随线程 / 任务传播（``run_feishu._run_async`` 的
#   ``copy_context()`` 完成跨线程交接）。
# 🔴 报告器实例上**不存可变状态**：它是共享单例，存了就等于把并发隔离拆掉。


def origin_is_agent(origin: str) -> bool:
    """``origin`` 是否指向**另一个智能体**（A2A 角度）· Is the peer an agent?

    **唯一定义（A2A 角度只此一处）**：``run_feishu._flute_origin_is_agent`` /
    ``run_feishu._flute_reply_disposition`` ① / ``TurnOrigin.peer_is_agent`` /
    跨平台回落闸门 ``core._inbound_is_a2a`` 全部走这同一个轴（``origin`` 以
    ``flute:`` 开头）。归属未知（空串 / 其它前缀）⇒ ``False``（**不发明角度**）。
    """
    return str(origin or "").startswith("flute:")


@dataclass(frozen=True)
class TurnOrigin:
    """本回合的入站归属（过程面选路用）· Where this turn came from.

    Attributes:
        platform: ``"flute"`` = 牧笛入站；``""`` = 判不出 / 非牧笛（默认）。
        chat_id: 牧笛对端（发消息用的 target 形态）；会话号未知时的兜底解析入口。
        conversation_id: **统一会话号** ``cv_…``（服务端进度接口的键）；未知 ⇒ ``""``。
        peer_is_agent: 对端是**另一个智能体**（A2A）⇒ 过程面没有人类观众。
    """

    platform: str = ""
    chat_id: str = ""
    conversation_id: str = ""
    peer_is_agent: bool = False

    def has_audience(self) -> bool:
        """这一路**有没有人**看得见过程面 · Is there a human on this turn?

        三个条件同时成立才算「有观众」：① 牧笛通道 ② 拿得到会话（会话号或对端，
        交给适配器解析 —— 本层**不发明会话**）③ 对端不是智能体。
        """
        if self.platform != "flute":
            return False
        if self.peer_is_agent:
            return False
        return bool(self.conversation_id or self.chat_id)


_NO_TURN = TurnOrigin()

#: 本回合的入站归属（唯一置位者 = 牧笛入站的回合边界，见模块注释）。
_turn_origin: contextvars.ContextVar[TurnOrigin] = contextvars.ContextVar(
    "shepherd_status_turn_origin", default=_NO_TURN
)


def note_turn_origin(
    platform: str,
    *,
    chat_id: str = "",
    conversation_id: str = "",
    peer_is_agent: bool = False,
) -> Any:
    """置位**本回合**的入站归属，返回要交还 :func:`clear_turn_origin` 的 token.

    位置 = 回合开始（入站回调里、把活交给执行线程**之前**）。每个回合重新置位
    ⇒ 上一轮崩在半路留下的归属绝不会被本轮当成自己的。
    """
    return _turn_origin.set(
        TurnOrigin(
            platform=str(platform or ""),
            chat_id=str(chat_id or ""),
            conversation_id=str(conversation_id or ""),
            peer_is_agent=bool(peer_is_agent),
        )
    )


def clear_turn_origin(token: Any) -> None:
    """清掉本回合的入站归属（回合结束，``token`` = :func:`note_turn_origin` 的返回）.

    传 ``None`` / 无效 token ⇒ 静默忽略（旁路清理失败不该炸回合）。
    """
    if token is None:
        return
    try:
        _turn_origin.reset(token)
    except (ValueError, RuntimeError):
        # token 已被别的上下文 reset 过（或跨上下文交还）⇒ 终态已是「无归属」
        pass


def current_turn_origin() -> TurnOrigin:
    """本回合的入站归属（判不出来 ⇒ 空归属，``has_audience()`` 为 False）。

    🔴 读到的是**本线程 / 本任务**上下文的那个值 —— 并发的另一条通道不会把自己的
    会话写进这里（与 ``tools.send_message.round_conversation()`` 同一条纪律）。
    """
    return _turn_origin.get()


# ═══════════════════════════════════════════════════════
# StatusReporter — abstract base
# ═══════════════════════════════════════════════════════

class StatusReporter(ABC):
    """Platform-agnostic status output abstraction.

    Subclasses implement ``emit()`` for platform-specific delivery.
    Convenience methods use ``self.locales.t(...)`` for translations.

    Factory: ``StatusReporter.create(platform="cli", locale="zh")``
    """

    #: 开关灰度口径（Profile 名；空 = 实例层）。网关构造后注入本体名 ——
    #: 只有「按模式分流」的报告器（飞书）真的读它，放基类是为了让注入点有类型。
    agent: str = ""

    #: 操作人显示名（生命周期卡片底部 note）。网关在解析出 ``profile.name`` 后注入；
    #: 只有飞书读它（卡片是飞书形态），放基类同样只为让**注入点**有类型。
    #: 空 ⇒ 卡片文案回退「智能体」（``story_card.operator_label``，不得显示空白）。
    operator_name: str = ""

    def __init__(self, locale: str = "en"):
        self.locales = LocaleManager(locale)

    # ── Abstract ──────────────────────────────────

    @abstractmethod
    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        """Emit a status message at the given level.

        Args:
            level: ``'info'``, ``'warn'``, ``'error'``, ``'gateway'``,
                ``'memory'``, ``'tool'``, ``'response'``, ``'gate'``.
            message: Human-readable status text.
        """

    # ── Convenience methods ───────────────────────

    def gateway_start(self, profile: str) -> None:
        """Emitted when the gateway boots for a profile."""
        self.emit("gateway", self.locales.t("gateway.start", profile=profile))

    def message_received(self, preview: str) -> None:
        self.emit("info", self.locales.t("gateway.message_received", preview=preview[:120]))

    def routing_to(self, profile: str) -> None:
        self.emit("gateway", self.locales.t("gateway.routing_to", profile=profile))

    def context_ready(self, tokens: int, budget: int) -> None:
        pct = (tokens / budget * 100) if budget > 0 else 0
        self.emit("info", self.locales.t("gateway.context_ready", tokens=tokens, pct=pct))

    def context_compressed(
        self,
        *,
        compression_id: str = "",
        before_tokens: int = 0,
        after_tokens: int = 0,
        dropped_messages: int = 0,
        dropped_tool_calls: int = 0,
        accounted_tool_calls: int = 0,
        ledger_entries: int = 0,
        turn_range: str = "",
    ) -> bool:
        """用户可见的「上下文已压缩」提示（0.9.2 · #601）· Compression notice.

        只在 in-loop 压缩**确认应用**后发（``core/loop.py`` 的
        ``_InLoopCompressor`` 确认应用分支，与 ``_record_batch`` 同点）；每次成功
        压缩批次**恰好一条**。

        内容 = **结构化计数**（批次 id / 压缩前后估算词元 / 被裁消息数 / 被裁回合
        内工具调用数 / 账本条目数 / 轮次范围）—— 绝不带摘要正文、动作账本正文、
        工具参数或结果原文，也不含密钥：这是给人看的进度信号，不是上下文转储。

        通道口径（设计 §3.7）：

        * 飞书（:class:`FeishuStatusReporter` 覆写）：``emit(...,
          framework_event=True)`` ⇒ 走既有统一投递层（``kind=framework_event``
          ⇒ post+md，可见、不受节流、不占模型 ``messages``）；无会话 / 无适配器 /
          A2A 回合 / 牧笛回合 ⇒ no-op；
        * CLI / journald（本基类）：普通状态行（``level="gateway"``）；
        * 牧笛 / null / 不支持该能力的通道：no-op（**不回落**成模型消息 ——
          no-op 就是 no-op，绝不把提示塞进对话）。

        Returns:
            ``True`` = 已交给报告器出口（不代表平台一定送达）；``False`` = 本通道
            没发（无人类受众 / 不支持该能力，no-op）。
        """
        self.emit(
            "gateway",
            self._context_compressed_text(
                compression_id=compression_id,
                before_tokens=before_tokens,
                after_tokens=after_tokens,
                dropped_messages=dropped_messages,
                dropped_tool_calls=dropped_tool_calls,
                accounted_tool_calls=accounted_tool_calls,
                ledger_entries=ledger_entries,
                turn_range=turn_range,
            ),
            framework_event=True,
        )
        return True

    def _context_compressed_text(
        self,
        *,
        compression_id: str = "",
        before_tokens: int = 0,
        after_tokens: int = 0,
        dropped_messages: int = 0,
        dropped_tool_calls: int = 0,
        accounted_tool_calls: int = 0,
        ledger_entries: int = 0,
        turn_range: str = "",
    ) -> str:
        """渲染压缩提示正文（只含结构化计数）· Render the notice text.

        文案唯一真源是 ``locales/*.yaml`` 的 ``gateway.context_compressed``；
        空字段按 ``"-"`` 呈现（不发明数字）。
        """
        return self.locales.t(
            "gateway.context_compressed",
            compression_id=str(compression_id or "-"),
            before_tokens=int(before_tokens or 0),
            after_tokens=int(after_tokens or 0),
            dropped_messages=int(dropped_messages or 0),
            dropped_tool_calls=int(dropped_tool_calls or 0),
            accounted_tool_calls=int(accounted_tool_calls or 0),
            ledger_entries=int(ledger_entries or 0),
            turn_range=str(turn_range or "-"),
        )

    def memory_injected(self, user_count: int, agent_count: int) -> None:
        self.emit("memory", self.locales.t("memory.injected", user_count=user_count, agent_count=agent_count))

    def memory_extract(self, *, candidates: int = 0, stored: int = 0, duplicates: int = 0, filtered: int = 0) -> None:
        self.emit("memory", self.locales.t("memory.extracted",
            candidates=candidates, stored=stored, duplicates=duplicates, filtered=filtered))

    def memory_retrieval(self, count: int) -> None:
        self.emit("memory", self.locales.t("memory.retrieval", count=count))

    def _tool_label(self, tool_name: str, args: dict | None = None, *, plain: bool = False) -> str:
        """Return the display label for a tool name, falling back to the raw name.

        Icons live in code (language-independent) and locale files carry only
        the pure word; the label is assembled as ``f"{icon} {word}"``.

        Args:
            tool_name: Tool name for the locale word lookup and icon mapping.
            args: Tool arguments. When ``args["action"]`` matches a key in
                ``TOOL_ACTION_ICONS[tool_name]``, the action-specific icon
                overrides the tool icon (查看类动作 —— 见 ``TOOL_ACTION_ICONS``
                上方的口径：动作图标是例外，默认回落工具图标).
            plain: When True, return the icon-free label used by approval
                tools (``tool.label_plain.{tool_name}`` first, then the plain
                word) - the approval template's hourglass/checkmark replaces
                the tool icon.

        Returns:
            ``"{icon} {word}"`` when an icon is registered; otherwise the bare
            word (raw tool name when the locale has no entry).
        """
        if plain:
            plain_key = f"tool.label_plain.{tool_name}"
            plain_label = self.locales.t(plain_key)
            if plain_label != plain_key:
                return plain_label
        word = self._tool_word(tool_name)
        if plain:
            return word
        icon = self._tool_icon(tool_name, args)
        return f"{icon} {word}" if icon else word

    def _tool_word(self, tool_name: str) -> str:
        """Pure-text word from ``tool.label.{tool}``, or the raw tool name.

        Locale files carry no icons: icons are language-independent and live
        in code (``TOOL_ICONS`` / ``TOOL_ACTION_ICONS``).
        """
        label_key = f"tool.label.{tool_name}"
        label = self.locales.t(label_key)
        return label if label != label_key else tool_name

    def _tool_icon(self, tool_name: str, args: dict | None = None) -> str | None:
        """Code-owned icon: action-level override, then the tool icon.

        Returns ``None`` for unregistered tools - the caller renders no icon.
        """
        if isinstance(args, dict):
            action = args.get("action")
            if isinstance(action, str) and action:
                action_icons = TOOL_ACTION_ICONS.get(tool_name)
                if action_icons and action in action_icons:
                    return action_icons[action]
        return TOOL_ICONS.get(tool_name)

    def _arg_preview(self, tool_name: str, args: dict | None) -> str:
        """Format tool arguments as a short preview string.

        优先查 ``tool.action.{tool_name}`` 模板（用 args 格式化），未命中
        再走通用字段扫描（command/path/query 等）。

        模板支持**带默认值的占位符**（``{status:所有}``）与**相邻占位符片段组**
        （设计 §2.8.3：不同参数组合必须渲染出不同文本）—— 详见
        :meth:`_render_action_template`。

        Args:
            tool_name: Tool name, used to look up an action template.
            args: Tool arguments dict.

        Returns:
            A short preview string (may be empty).
        """
        # 无参调用同样走模板：静态模板（「查看列表」一族）不含占位符，必须能渲染
        # —— 早退回空串会让这类工具留悬空冒号（「技能: 」），模板形同虚设。
        args = args or {}
        # 1q. Query-class tools (db_query shape): args carry both db + sql →
        #     code branch supersedes any locale action template (db/sql are
        #     both required for db_query, so this always wins for it).
        #     查询类工具（db_query 形态）：db + sql 同时存在时 arg 预览由代码
        #     分支生成（{db}.db · {查询对象}），不再走 tool.action 模板；
        #     其余工具行为完全不变。
        db_val = args.get("db")
        sql_val = args.get("sql")
        if isinstance(db_val, str) and isinstance(sql_val, str) and sql_val.strip():
            return self._query_arg_preview(db_val, sql_val)
        # 1. Action template from locale (e.g. story_delete → "删除 {story_id}")
        action_key = f"tool.action.{tool_name}"
        action_tpl = self.locales.t(action_key)
        if action_tpl != action_key:
            rendered = self._try_render_template(tool_name, action_tpl, args)
            if rendered is not None:
                return rendered
        # 1b. Action sub-branch template for multi-action tools (single tool,
        #     many actions — e.g. skill → tool.action.skill.create
        #     = "新建 {name}"). Top-level template is a dict (LocaleManager returns
        #     the key for non-string values) or missing → branch by args["action"].
        #     单工具多动作：一级模板是 dict 或缺失时按 args[action] 分支二级模板
        action_val = args.get("action")
        if isinstance(action_val, str) and action_val:
            sub_key = f"{action_key}.{action_val}"
            sub_tpl = self.locales.t(sub_key)
            if sub_tpl != sub_key:
                rendered = self._try_render_template(tool_name, sub_tpl, args)
                if rendered is not None:
                    return rendered
        # 2. Generic field scan (original logic) — friendly preview for list/dict
        for key in _GENERIC_ARG_KEYS:
            if key in args and key not in _STRUCTURAL_ARG_KEYS:
                return self._preview_value(args[key])
        # Fallback: one representative key-value pair. **键序不参与呈现**（设计
        # §2.8.3）⇒ 按字典序取首个键，而不是 ``next(iter(args))``：同一组参数
        # 换个键序必须渲染出同一行文字。
        for first_key in sorted(k for k in args if k not in _STRUCTURAL_ARG_KEYS):
            return self._preview_value(args[first_key])
        return ""

    def _try_render_template(self, tool_name: str, tpl: str, args: dict) -> str | None:
        """渲染动作模板；模板**真的缺必填参数**（KeyError）时返回 ``None``。

        调用方据此回落通用字段扫描 —— 「缺参回落」是模板的既有语义（如
        ``story(action="create")`` 创建场景没有 story_id），不能静默渲染成半截文字。

        Returns:
            渲染并截断到 60 字的文本；或 ``None``（模板需要缺失的必填参数）。
        """
        try:
            rendered = self._render_action_template(tool_name, tpl, args)
        except (KeyError, IndexError, ValueError):
            return None
        if len(rendered) > 60:
            rendered = rendered[:57] + "..."
        return rendered

    def _render_action_template(self, tool_name: str, tpl: str, args: dict) -> str:
        """渲染动作模板：带默认值的占位符 ＋ 相邻占位符片段组（设计 §2.8.3）。

        - 无占位符（静态模板，如「查看列表」）⇒ 原样返回，空 args 也照常渲染
        - ``{key:默认值}``：缺参/空值 ⇒ 取默认值，**不**回落成零信息文本
        - 相邻占位符 = 一个片段组 ⇒ 按「 · 」连接、空片段丢弃
          （``查看列表（{status:所有}{verbose:}）`` ⇒ ``查看列表（open · 含完整标题）``）
        - 取值一律经 :meth:`_preview_value` 友好化 ⇒ **不铺原始 JSON**

        Raises:
            KeyError: ``{key}``（必填占位符）缺参 —— 由调用方决定是否回落。
        """
        matches = list(_TPL_PLACEHOLDER_RE.finditer(tpl))
        if not matches:
            return tpl
        out: list[str] = []
        pos = 0
        i = 0
        while i < len(matches):
            first = matches[i]
            out.append(tpl[pos:first.start()])
            run = [first]
            j = i + 1
            while j < len(matches) and matches[j].start() == run[-1].end():
                run.append(matches[j])
                j += 1
            frags = []
            for m in run:
                frag = self._arg_fragment(tool_name, m.group(1), m.group(2), args)
                if frag:
                    frags.append(frag)
            out.append(_ARG_FRAGMENT_SEP.join(frags))
            pos = run[-1].end()
            i = j
        out.append(tpl[pos:])
        return "".join(out)

    def _arg_fragment(self, tool_name: str, key: str, default: str | None, args: dict) -> str:
        """单个占位符 → 片段文本（``""`` = 该片段不参与呈现）。

        - ``default is None``（``{key}``）：必填，缺参抛 ``KeyError``
        - ``{key:默认值}``：缺参/空值 ⇒ 默认值；默认值本身为空 ⇒ 片段为空
        - 取值优先查语义标签 ``tool.arg_label.{tool}.{key}.{取值}``（**空标签 =
          默认值 ⇒ 不显示**，``verbose=false`` 与不传同形；``true`` 才出现），
          未登记则走通用友好化渲染。
        """
        if default is None:
            if key not in args or args[key] is None:
                raise KeyError(key)
            value = args[key]
        else:
            value = args.get(key)
            if value is None or value == "":
                value = default
            if value == "":
                return ""      # 该参数的默认值就是「不呈现」（如 verbose 缺省）
        label_key = f"tool.arg_label.{tool_name}.{key}.{_arg_value_token(value)}"
        label = self.locales.t_or_none(label_key)
        if label is not None:
            return label       # 语义标签优先于技术值（含「空标签 = 不显示」）
        return self._preview_value(value)


    def _query_arg_preview(self, db: str, sql: str) -> str:
        """Query-class arg preview — ``{db}.db · {query target}`` (db_query).

        目标按优先级提取 · Target extracted by priority:
          a. sqlite_master 结构查询 → name='xxx' 的目标表名（schema 查询意图）
          b. 普通查询 → FROM/JOIN 后第一个主表名（多表取第一个）
          c. 提取失败 → SQL 折叠空白后前 40 字符（仍受 60 字符总截断约束）
        """
        table = ""
        if _SQL_SQLITE_MASTER_RE.search(sql):
            m = _SQL_TARGET_NAME_RE.search(sql)
            if m:
                table = m.group(1)
        if not table:
            m = _SQL_FROM_RE.search(sql)
            if m:
                table = m.group(1)
        if not table:
            folded = re.sub(r"\s+", " ", sql).strip()
            table = folded[:40]
        db_name = db[:-3] if db.endswith(".db") else db
        return self._clip(f"{db_name}.db · {table}", 60)

    def _preview_value(self, val: Any) -> str:
        """Format a single arg value for a short preview.

        list → 数量摘要（N 项，不贴 Python repr）；
        dict → 前 2 个 key=value（嵌套 list/dict 缩写为 k=...）；
        标量 → 字符串截断 60 字符。Friendly preview for tool arg values —
        lists show item count instead of raw Python repr.
        """
        if isinstance(val, list):
            return self.locales.t("tool.arg_list_count", n=len(val))
        if isinstance(val, dict):
            if not val:
                return "{}"
            parts = []
            for k, v in list(val.items())[:2]:
                if isinstance(v, (list, dict)):
                    parts.append(f"{k}=...")
                else:
                    s = str(v)
                    if len(s) > 30:
                        s = s[:27] + "..."
                    parts.append(f"{k}={s}")
            return ", ".join(parts)
        s = str(val)
        if len(s) > 60:
            s = s[:57] + "..."
        return s

    def tool_digest_line(self, tool_name: str, args: dict | None = None) -> str:
        """一行「工具名: 做了什么」（工具调用摘要用）· One-line tool digest item.

        形态**与进度播报逐字相同**（``tool.called`` 同一个模板、同一对
        渲染函数）—— 这是刻意的：摘要不是另写一套说法，而是把人类在运行期
        看到过的那一行**收束**起来（设计 §八「必含工具调用摘要」）。
        真源只有一处 ⇒ 改文案不会出现「进度行说 A、摘要说 B」。

        Args:
            tool_name: 工具名。
            args: 工具参数（用于 label 的 action 图标与参数预览）。

        Returns:
            ``"{label}: {arg}"``；参数预览为空 ⇒ 只给 ``label``
            （**不留悬空的冒号** —— 那一行没有「做了什么」可说）。
        """
        label = self._tool_label(tool_name, args)
        arg = self._arg_preview(tool_name, args)
        if not arg:
            return label
        return self.locales.t("tool.called", label=label, arg=arg)

    def tool_called(self, tool_name: str, args: dict | None = None, *, force: bool = False, call_id: str = "") -> None:
        """工具开始上报 · Report "a tool started".

        Args:
            call_id: 工具调用 id（核心循环的 ``tc["id"]``）—— **可选、默认空串**。
                原生 CoT 模式用它把 ``TOOL_CALL_START`` / ``TOOL_CALL_END`` /
                ``TOOL_CALL_RESULT`` 配成同一次调用；空串 ⇒ 消费方自己兜底
                （旧调用零影响，逐字同款）。
        """
        # 审批工具（force=True）：⏳ 前缀 + 无图标 label_plain（⏳ 替代工具图标）
        # Approval tools: hourglass + plain label; normal tools: label only, no hourglass
        if force:
            label = self._tool_label(tool_name, args, plain=True)
            arg = self._arg_preview(tool_name, args)
            self.emit("tool", self.locales.t("tool.called_approval", label=label, arg=arg), force=True)
        else:
            label = self._tool_label(tool_name, args)
            arg = self._arg_preview(tool_name, args)
            self.emit("tool", self.locales.t("tool.called", label=label, arg=arg), force=False)

    def tool_done(self, tool_name: str, args: dict | None = None, *, elapsed_ms: float = 0, result: str = "", force: bool = False, call_id: str = "") -> None:
        """工具完成上报 · Report "a tool finished"（``call_id`` 语义见 ``tool_called``）."""
        # 审批工具（force=True）：无图标 label_plain + done 模板（✅ 替代工具图标）
        # Approval tools: plain label + done template; normal tools keep current behavior
        label = self._tool_label(tool_name, args, plain=force)
        arg = self._arg_preview(tool_name, args)
        preview = self._result_preview(tool_name, result)
        self.emit("tool", self.locales.t(
            "tool.done", label=label, arg=arg, result=preview
        ), force=force)

    # ── 工具组（仅「一条消息、内容演进」的平台需要）· Tool-group hook ─────────
    # 设计 docs/design/ack-and-status.md §2.8.2 ③：中断事件分隔工具组。
    # 逐行输出型（CLI / journald）没有「组」的概念 ⇒ 基类默认 no-op；
    # 有编辑能力、走「一条消息」形态的报告器覆写它（FeishuStatusReporter）。

    def break_tool_group(self, kind: str = "", target: str = "") -> None:
        """封组 —— 中断事件分隔工具组（默认 no-op）· Close the tool group.

        Args:
            kind: 中断事件种类（仅用于留痕/排障）。
            target: 该消息的会话（跨会话的消息不打断本会话的组）。
        """

    # ── 框架事件（模型主动调用的持久化工具）· Framework events (model-invoked tools) ──

    def framework_tool_event(
        self, tool_name: str, args: dict | None = None, *, result: str = ""
    ) -> bool:
        """模型主动调用的持久化工具 ⇒ 框架事件 · Persistent tool ⇒ framework event.

        设计 design-message-visual-tiers-v1.0 §二「两个来源」之②：**模型层**。

        Returns:
            ``True`` —— 已按框架事件处理 ⇒ 调用方**不得**再发工具进度灰字
            （含「事件已由工具回调发出」的静默情形）。
            ``False`` —— 未造成持久变更 / 非持久化工具 ⇒ 回落普通进度行。
        """
        tool_name = _canonical_event_tool(tool_name)
        if tool_name not in FRAMEWORK_EVENT_TOOLS:
            return False
        data = parse_tool_json(result)
        if tool_name in FRAMEWORK_EVENT_CALLBACK_TOOLS:
            # 事件由工具回调发出（见常量注释）⇒ 只静默，不补发第二条
            return callback_notified(tool_name, data)
        if not is_persistent_change(tool_name, data):
            return False
        text = self._framework_event_text(tool_name, data or {})
        if text is None:
            return False
        self.emit("tool", text, framework_event=True)
        return True

    def _framework_event_text(self, tool_name: str, data: dict) -> str | None:
        """框架事件文案（四要素：发生了什么 + 关键事实 + ⚠️ 影响 + 你可以）· Four-element copy.

        全部取自 ``locales``（运行时单语言，禁止代码内硬编码双语）；未登记文案
        ⇒ ``None``（调用方回落进度行，绝不因缺文案丢事件内容）。
        """
        tool_name = _canonical_event_tool(tool_name)
        if tool_name == "story":
            flow = data.get("flow") or ""
            flow_line = (
                self.locales.t(
                    "story.auto_created_flow",
                    flow=flow,
                    phases=data.get("phases_created", 0),
                )
                if flow
                else self.locales.t("story.tool_no_flow")
            )
            return self.locales.t(
                "story.tool_created",
                title=data.get("title", ""),
                story_id=data.get("id", ""),
                flow_line=flow_line,
            )
        if tool_name == "story_archive":
            story_id = data.get("story_id", "")
            if data.get("status") == "reopened":
                # 🔀 reopen 有两种落点（036 · 阶段 3.5）：没有主 Flow ⇒ 只到待办，
                # 事件文案必须说清「还没法开始」，不能复用「继续推进下一步」。
                key = (
                    "story.tool_reopened_unbound"
                    if str(data.get("new_status") or "") == "open"
                    else "story.tool_reopened"
                )
                return self.locales.t(
                    key,
                    title=data.get("story_title", ""),
                    story_id=story_id,
                )
            focus_line = self.locales.t(
                "story.tool_archive_focus_released"
                if data.get("focus_unbound")
                else "story.tool_archive_focus_kept"
            )
            return self.locales.t(
                "story.tool_archived",
                title=data.get("story_title", ""),
                story_id=story_id,
                focus_line=focus_line,
            )
        if tool_name == "story_delete":
            return self.locales.t(
                "story.tool_deleted", story_id=data.get("story_id", "")
            )
        return None

    def _result_preview(self, tool_name: str, result: str) -> str:
        """Build a short result preview for the done line.

        JSON 输出解析后提取关键字段（错误 / story_flow 的 advanced·rejected·
        completed·rejected·checkpoint status / 通用 status），普通文本走 30 字符截断。
        JSON outputs are parsed to extract key fields (errors, story_flow
        advanced/rejected/completed/checkpoint status, generic status);
        plain text falls back to 30-char truncation.

        Args:
            tool_name: Tool name (drives story-family extraction).
            result: Raw tool output string.

        Returns:
            A short preview string with a leading space, or ``""`` when empty.
        """
        if not result:
            return ""
        result = result.strip()
        if result.startswith("{"):
            try:
                data = json.loads(result)
            except (ValueError, TypeError):
                data = None
            if isinstance(data, dict):
                summary = self._json_result_summary(tool_name, data)
                if summary:
                    return " " + summary
        # Plain text / unparseable JSON → 30-char truncation (existing behavior)
        if len(result) > 30:
            return " " + result[:30] + "…"
        return " " + result

    def _json_result_summary(self, tool_name: str, data: dict) -> str:
        """Extract a short summary from a JSON tool result dict (data only).

        只提取工具自身返回的数据字段（reason/error/标题等），不做语言翻译——
        运行时保持单语言，不引入双语混排。Only extracts data fields from the
        tool's own output (reason/error/title), no translation — keeps runtime
        single-language without mixed-language values.

        Args:
            tool_name: Tool name, used for story-specific extraction.
            data: Parsed JSON dict.

        Returns:
            A short summary string, or ``""`` if nothing worth showing.
        """
        # 1. Error — always surface · 错误永远值得显示
        err = data.get("error")
        if err:
            err = str(err)
            if len(err) > 40:
                err = err[:37] + "..."
            return f"⚠️ {err}"
        # 2. story_flow(action="advance"): advanced / rejected
        #    合并后 advance / complete / progress 三动作共用一个分支 ——
        #    判据是**结果字段**（三个动作的返回字段互不重叠）⇒ 行为与旧三工具逐条等价。
        if tool_name == "story_flow":
            if data.get("advanced") is True:
                to_phase = data.get("to_phase") or {}
                if isinstance(to_phase, dict) and to_phase.get("title"):
                    return f"→ {to_phase['title']}"
                return "✓ advanced"
            if data.get("rejected") is True:
                return "❌ " + self._clip(str(data.get("reason", "rejected")), 40)
            if data.get("advanced") is False:
                return "❌ not advanced"
            # 3. story_flow(action="complete"): completed / rejected
            if data.get("completed") is True:
                title = data.get("story_title")
                if title:
                    return f"✓ {title}"
                # 036 上线前补口：完成落在 resolved（执行完成、等待验收），
                # 不再写成「已完成 done」—— done 只由人类验收产生。
                return "✓ resolved"
            if data.get("rejected") is True:
                return "❌ " + self._clip(str(data.get("reason", "rejected")), 40)
            # 4. story_flow(action="progress"): checkpoint status
            cs = data.get("checkpoint_status")
            if cs:
                return f"✓ {cs}"
            st = data.get("status")
            if st:
                return f"✓ {st}"
        # 5. Generic JSON: common status fields → otherwise compact JSON
        for key in ("success", "ok", "status", "result", "message"):
            val = data.get(key)
            if val is not None and str(val).strip():
                return self._clip(str(val), 30)
        compact = json.dumps(data, ensure_ascii=False)
        return self._clip(compact, 30)

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        """Truncate *text* to *limit* chars with ``...`` suffix when cut."""
        if len(text) > limit:
            return text[: limit - 3] + "..."
        return text

    def response_ready(self, chars: int) -> None:
        self.emit("response", self.locales.t("response.ready", chars=chars))

    def gate_extracted(self, count: int) -> None:
        self.emit("gate", self.locales.t("gate.extracted", count=count))

    def error_occurred(self, error: str) -> None:
        self.emit("error", self.locales.t("error.occurred", error=error))

    def turn_failed(self, error: BaseException) -> bool:
        """失败回合的用户可见提示 —— 单一 owner（GitHub #555）.

        一次失败的回合**只发一条**用户可见消息：本方法把「友好、分类、本地化的
        系统提示」（:func:`shepherd.gateway.error_notice.format_run_error_notice`）
        送到用户看得见的会话。**返回值 = 这条提示是否已经送达用户通道**：

        - ``True``  ⇒ 调用方**不得**再发 ``(Agent error: …)`` 响应回落
          （否则同一回合两条消息 —— 这正是 #555 报的现象）；
        - ``False`` ⇒ 本层没送到（没有用户通道 / 发送失败 / A2A 回合无人类观众
          / 牧笛回合人类在牧笛那一侧）⇒ 调用方照旧交回响应回落 ——
          **非飞书平台仍然有响应**。

        基类（CLI / journald / null）：只走既有 status 输出（日志面），不占用
        用户会话 ⇒ 恒 ``False``（响应回落照旧）。
        """
        self.emit("error", format_run_error_notice(error, self.locales))
        return False

    def warning_issue(self, message: str) -> None:
        self.emit("warn", self.locales.t("warning.issue", message=message))

    # ── Backward-compatible aliases ──────────────

    def route(self, profile: str) -> None:
        """Alias for ``routing_to`` (legacy compatibility)."""
        self.routing_to(profile)

    def done(self, *, chars: int = 0, elapsed_s: float = 0) -> None:
        """Alias for ``response_ready`` (legacy compatibility)."""
        self.response_ready(chars=chars)

    def error(self, error: str) -> None:
        """Alias for ``error_occurred`` (legacy compatibility)."""
        self.error_occurred(error)

    # ── Factory ───────────────────────────────────

    @staticmethod
    def create(
        platform: str = "cli",
        locale: str = "en",
        *,
        adapter: Any = None,
        chat_id: str | None = None,
        throttle_sec: float = 5.0,
        enabled: bool = True,
        stream: Any = None,
    ) -> StatusReporter:
        """Create a platform-appropriate StatusReporter.

        Args:
            platform: ``'cli'`` | ``'feishu'`` | ``'flute'`` | ``'journald'`` | ``'null'``
            locale: ``'en'`` or ``'zh'``.
            adapter: Required for ``'feishu'`` / ``'flute'`` — the platform
                adapter instance (``flute`` 需它声明 ``report_tool_progress``).
            chat_id: Required for ``'feishu'`` — the target chat ID.
                （``'flute'`` 不收：牧笛的目标会话**每回合不同**，来自回合上下文。）
            throttle_sec: Throttle window in seconds (feishu only).
            enabled: If False, the reporter is silent.
            stream: Output stream (cli/journald only).

        Returns:
            A ``StatusReporter`` subclass instance.
        """
        if platform == "cli":
            return CLIStatusReporter(locale=locale, enabled=enabled, stream=stream or sys.stderr)
        elif platform == "feishu":
            return FeishuStatusReporter(locale=locale, adapter=adapter, chat_id=chat_id, throttle_sec=throttle_sec)
        elif platform == "flute":
            # 牧笛：目标会话**不在这里定**（每回合不同）—— 归 回合上下文
            # （``note_turn_origin`` / ``current_turn_origin``）决定。
            return FluteStatusReporter(locale=locale, adapter=adapter)
        elif platform == "journald":
            return JournaldStatusReporter(locale=locale, enabled=enabled, stream=stream or sys.stderr)
        elif platform == "null":
            return NullStatusReporter(locale=locale)
        else:
            raise ValueError(f"Unknown platform: {platform}")


# ═══════════════════════════════════════════════════════
# CLIStatusReporter
# ═══════════════════════════════════════════════════════

class CLIStatusReporter(StatusReporter):
    """Terminal output — emoji prefix + ANSI color + stderr.

    Args:
        locale: Language code.
        enabled: If False, reporter is a no-op.
        stream: Output stream (default stderr).
    """

    # ANSI color codes
    _COLORS: dict[str, str] = {
        "info":     "\033[36m",   # cyan
        "gateway":  "\033[34m",   # blue
        "memory":   "\033[35m",   # magenta
        "tool":     "\033[32m",   # green
        "response": "\033[37m",   # white
        "gate":     "\033[36m",   # cyan
        "warn":     "\033[33m",   # yellow
        "error":    "\033[31m",   # red
    }
    _RESET = "\033[0m"

    _EMOJI: dict[str, str] = {
        "info":     "🔵",
        "gateway":  "🔄",
        "memory":   "💾",
        "tool":     "🔧",
        "response": "✅",
        "gate":     "🔓",
        "warn":     "⚠️",
        "error":    "❌",
    }

    def __init__(self, locale: str = "en", *, enabled: bool = True, stream=sys.stderr):
        super().__init__(locale=locale)
        self.enabled = enabled
        self._stream = stream

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        if not self.enabled:
            return
        color = self._COLORS.get(level, "")
        emoji = self._EMOJI.get(level, "•")
        ts = time.strftime("%H:%M:%S")
        reset = self._RESET if color else ""
        line = f"{color}[{ts}] {emoji} {message}{reset}"
        print(line, file=self._stream, flush=True)


# ═══════════════════════════════════════════════════════
# FeishuStatusReporter
# ═══════════════════════════════════════════════════════

# ── 工具组：一条消息、内容演进 · Tool group · one evolving message ────────
# 设计 docs/design/ack-and-status.md §2.8.2 ②③④：
#   · 平台适配器**有编辑能力**（``edit_message``，见 ``has_edit_capability``）
#     ⇒ 工具行**累积进一条消息**（内容演进），节流的是**编辑频率**、不丢内容
#   · **封组事件**（审批行 / 独立消息 / 框架事件 / 回复正文 / 错误 / 超长）⇒ 封组，
#     下一条工具行**开新组** ⇒ 组内演进、组间分隔
#   · **编辑失败**（适配器已 3 次尝试）⇒ 未刷出的行**逐条发出**（不丢内容）＋ 封组 ＋ 留痕
#   · **无编辑能力**的平台 ⇒ 逐条发（形态与改动前一致），沿用既有窗口节流
#: 编辑频率节流（秒）—— 默认 **3.0s**（环境变量可调，见下）。
#:
#: 🔴 为什么不照抄 Hermes 的 0.8s：**两边节流的东西不同** ——
#:   · Hermes 节流的是 **token 流式预览**（打字机手感 ⇒ 要快；依据是 Telegram ~1 次编辑/秒）
#:   · 这里节流的是 **工具进度行**（要"别刷屏 ＋ 别撞飞书单条消息 20 次编辑上限"）
#: 飞书那条硬上限决定"单条消息能覆盖多久" = 间隔 × 20：
#:   · 1.5s ⇒ 30s（约二十几次调用就换消息 —— 实测观感）
#:   · 3.0s ⇒ 60s（换消息次数约减半，每条消息承载的行数约翻倍）
#: 代价只是**进度可见延迟**上限（尾边沿补刷 ⇒ 内容不丢）。
DEFAULT_TOOL_GROUP_EDIT_INTERVAL_SEC = 3.0

#: 「攒够就刷」的行数阈值 —— 对齐 Hermes 的 ``buffer_threshold``（那边是"每 24 个
#: 可见字符刷一次"的 debounce 启发式，注释里写明它**不是**平台限制检查）。
#: 只有间隔会在快节奏时**空等**：攒够这么多行就**立刻**刷，不等窗口。
DEFAULT_TOOL_GROUP_FLUSH_LINES = 5

#: 环境变量出口 —— 边界必须**可见可配**（与 ``tools/tool_limits.py`` 同一纪律）
TOOL_GROUP_EDIT_INTERVAL_ENV = "SHEPHERD_TOOL_GROUP_EDIT_INTERVAL"
TOOL_GROUP_FLUSH_LINES_ENV = "SHEPHERD_TOOL_GROUP_FLUSH_LINES"


def tool_group_edit_interval() -> float:
    """工具组编辑间隔（秒）· 环境变量 ``SHEPHERD_TOOL_GROUP_EDIT_INTERVAL`` 可调。"""
    raw = os.environ.get(TOOL_GROUP_EDIT_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_TOOL_GROUP_EDIT_INTERVAL_SEC
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TOOL_GROUP_EDIT_INTERVAL_SEC
    return value if value > 0 else DEFAULT_TOOL_GROUP_EDIT_INTERVAL_SEC


def tool_group_flush_lines() -> int:
    """攒够几行立刻刷 · 环境变量 ``SHEPHERD_TOOL_GROUP_FLUSH_LINES`` 可调。"""
    raw = os.environ.get(TOOL_GROUP_FLUSH_LINES_ENV, "").strip()
    if not raw:
        return DEFAULT_TOOL_GROUP_FLUSH_LINES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TOOL_GROUP_FLUSH_LINES
    return value if value > 0 else DEFAULT_TOOL_GROUP_FLUSH_LINES

#: 工具组累积内容长度上限 —— 对齐投递层分段上限（超长 ⇒ 自动封组 + 开新组）。
_TOOL_GROUP_MAX_LEN = MAX_MSG_LEN


@dataclass
class _ToolGroupState:
    """一个群聊话题的「工具组」状态 · Tool-group state for one chat+topic.

    为什么按 ``(chat_id, topic)`` 分开：群聊 lane 允许**跨话题并发**。状态如果
    仍是单例字段，两条 lane 会互相盖掉 ``_group_msg_id`` / ``_group_lines``，
    表现为 A 话题的工具行续写到 B 话题、或 A 的工具组被 B 的回复提前封组。
    """

    chat_id: str
    anchor: str
    msg_id: str = ""
    lines: list[str] = field(default_factory=list)
    flushed: int = 0
    edits: int = 0
    last_edit_ts: float = 0.0
    last_sent: float = 0.0
    timer: Any = None


#: 当前回合的 chat_id（ContextVar，随 ``_run_async`` 的上下文快照进处理线程）。
#: 单例 reporter 的 ``self.chat_id`` 只是兼容/测试用的「最后一次设置」；运行期
#: 一律读这里，否则两条群 lane 并发时后一条会把前一条的目标改掉。
_CURRENT_CHAT: contextvars.ContextVar[str] = contextvars.ContextVar(
    "feishu_status_chat_id", default=""
)


class FeishuStatusReporter(StatusReporter):
    """Feishu output — errors, completion, and optionally tool progress.

    工具进度的两种形态（按**平台能力**自动选，设计 §2.8.2 ⑤）：

    - **有编辑能力**（``edit_message`` 覆写）⇒ 一条消息、内容演进 ＋ 按中断事件分组
    - **无编辑能力** ⇒ 逐条发（形态与改动前逐字一致），沿用既有窗口节流

    Args:
        locale: Language code.
        adapter: FeishuAdapter instance for sending messages.
        chat_id: Target chat ID (can be updated per-message).
        throttle_sec: Minimum seconds between sends (default 5) —— **仅**用于
            「无编辑能力」形态（逐条发）的窗口节流；有编辑能力时不使用
            （那条路径上它会静默吞内容，见设计 §2.8.1）。
        show_tools: If True, emit tool-call progress to Feishu (default True).
        edit_interval_sec: 编辑频率节流（秒）—— 有编辑能力时生效。省略 ⇒ 取环境变量
            ``SHEPHERD_TOOL_GROUP_EDIT_INTERVAL``，再退默认值（3.0s）。
        flush_lines: 「攒够这么多行就**立刻**刷」的阈值（不等节流窗口）。省略 ⇒
            环境变量 ``SHEPHERD_TOOL_GROUP_FLUSH_LINES``，再退默认值（5 行）。
    """

    def __init__(
        self,
        locale: str = "en",
        *,
        adapter: Any = None,
        chat_id: str | None = None,
        throttle_sec: float = 5.0,
        show_tools: bool = True,
        edit_interval_sec: float | None = None,
        flush_lines: int | None = None,
    ):
        super().__init__(locale=locale)
        self.adapter = adapter
        self.chat_id = chat_id
        # 直接构造（测试 / 库内嵌）没有后续 ``set_chat_id`` ⇒ 让当前上下文从构造
        # 参数起步；生产网关随后每条消息都会再 set 一次（覆盖这里）。
        _CURRENT_CHAT.set((chat_id or "").strip())
        self.throttle_sec = throttle_sec
        self.show_tools = show_tools
        self.show_response_stats = False  # 默认关闭（飞书对话场景不适合显示字符数）
        # ── 工具组状态 · Tool-group state（按 chat+topic 隔离）──
        # ``lines`` 是**累积行全文**（不是增量）：每次编辑都写全量 ⇒ 幂等，
        # 节流窗口内只更新缓冲、**不丢内容**；``flushed`` 记住「已经写进
        # 那条消息的行数」⇒ 编辑失败降级时才知道**哪些行还没被看见**。
        self.edit_interval_sec = (
            tool_group_edit_interval() if edit_interval_sec is None else edit_interval_sec
        )
        #: 「攒够就刷」行数阈值（对齐 Hermes 的 buffer_threshold —— 有阈值才不会空等）
        self.flush_lines = tool_group_flush_lines() if flush_lines is None else flush_lines
        self._states: dict[tuple[str, str], _ToolGroupState] = {}
        self._states_lock = threading.Lock()
        #: 同一条消息必须**串行编辑**（实测并发编辑同一消息触发 500/2200 竞态）。
        #: 跨状态共用一把锁即可：编辑是短操作，隔离的是**状态**不是这个锁。
        self._edit_lock = threading.Lock()

    def _current_chat_id(self) -> str:
        """当前回合的目标会话（ContextVar 优先，兼容构造参数/测试）."""
        return _CURRENT_CHAT.get() or (self.chat_id or "")

    # ── A2A 回合闸门（issue #107）：对端是智能体 ⇒ 过程面零输出 ──────────
    def _a2a_turn(self) -> bool:
        """本回合是不是 A2A（对端是另一个智能体）· Is this an A2A turn?

        判据 = 回合归属 :func:`current_turn_origin` 的 ``peer_is_agent``（入站时由
        ``run_feishu._on_flute_message`` 用 :func:`origin_is_agent` 置位 —— 同一个轴，
        这里不另判 ``origin`` 字符串）。A2A 回合**没有人类观众**：过程面（CoT 思考卡 /
        文本工具组 / 框架事件）一条都不该投进飞书人类会话（issue #107）。
        """
        return bool(current_turn_origin().peer_is_agent)

    def _a2a_gate(self, what: str) -> bool:
        """A2A 闸门 · A2A gate —— ``True`` 表示本回合过程面零输出（留一行痕）。

        每个回合只留一行（``_a2a_noted`` 随 ``set_chat_id`` 清空）—— 「不输出」
        不等于「静默」：排查时能看出这一轮为什么没卡片。
        """
        if not self._a2a_turn():
            return False
        chat = self._current_chat_id()
        noted = getattr(self, "_a2a_noted", None)
        if noted is None:
            noted = set()
            self._a2a_noted = noted
        if chat not in noted:
            noted.add(chat)
            print(
                f"[feishu-cot] ⛔ A2A turn — no CoT/tool output to Feishu "
                f"(peer is another agent) chat={chat or '-'} what={what}",
                flush=True,
            )
        return True

    def context_compressed(self, **kwargs: Any) -> bool:
        """飞书：压缩提示走**框架事件**（post+md）· Feishu compression notice.

        （0.9.2 · #601）与 :meth:`turn_failed` 同一套闸门口径：

        - 没会话 / 没适配器 ⇒ 不发（``False``）；
        - **牧笛回合**（``platform == "flute"`` 或 ``chat_id`` 带 ``flute:``）：
          人类在牧笛那一侧，本提示在牧笛没有形态 ⇒ no-op；
        - **A2A 回合**（对端是另一个智能体，issue #107）：没有人类观众 ⇒ no-op。

        发得出去 ⇒ ``emit(level="gateway", framework_event=True)`` —— 走既有
        统一投递层（``kind=framework_event`` ⇒ post+md，不受 ``show_tools`` 与节流
        窗口影响，**不占模型 messages**）。任何情形都**不回落**成模型消息。
        """
        chat_id = self._current_chat_id()
        if not chat_id or not self.adapter:
            return False
        if current_turn_origin().platform == "flute" or chat_id.startswith("flute:"):
            return False
        if self._a2a_gate("context_compressed"):
            return False
        # 文案渲染 + ``emit(level="gateway", framework_event=True)`` 复用基类
        # （emit 走本类的重写 ⇒ 框架事件分支：封组 → 统一投递层 post+md）。
        return super().context_compressed(**kwargs)

    def turn_failed(self, error: BaseException) -> bool:
        """失败回合的系统提示 —— **飞书单一 owner**（GitHub #555）.

        与基类的差别：本层**真的往会话里发一条消息**（``form=markdown`` ⇒ 围栏
        代码块在飞书渲染成代码块），发成功 ⇒ 返回 ``True``（核心据此抑制
        ``(Agent error: …)`` 响应回落 ⇒ 一个失败回合只有这一条消息）。

        不发（返回 ``False``）的三种情形 —— 响应回落照旧，消息绝不丢：

        - 没有会话 / 没有适配器 / 发送失败（拿不到 message_id）；
        - **A2A 回合**（对端是另一个智能体）：没有人类观众（issue #107 同一闸门）；
        - **牧笛回合**：人类观众在牧笛那一侧，提示由响应回落交回原通道。

        不受节流窗口约束：失败提示**必达**（旧路径的 ``错误: …`` 曾可能被节流吞掉）。
        与其它框架通知同一台账口径（``kind=framework_event``，见 :meth:`_record_notice`）。
        """
        chat_id = self._current_chat_id()
        if not chat_id or not self.adapter:
            return False
        if current_turn_origin().platform == "flute" or chat_id.startswith("flute:"):
            return False
        if self._a2a_gate("error"):
            return False
        self.break_tool_group("level:error")
        text = format_run_error_notice(error, self.locales)
        msg_id = self._send_line(text, form=CONTENT_MARKDOWN)
        if not msg_id:
            return False
        self._record_notice(msg_id, text)
        return True

    def _record_notice(self, message_id: str, text: str) -> None:
        """失败提示登记进出站台账（GitHub #555 P3）· Tag the notice outbound.

        与其它框架通知同类（``kind=framework_event``）—— 台账（``system_message_log``）
        里「我们跟用户说了什么」不再少一半（此前只有响应回落落行；状态层那条直发
        只到适配器，不进台账）。登记是旁路：失败静默，绝不影响提示投递。
        """
        try:
            from shepherd.gateway.system_message_log import record_outbound

            # 归属 = 本体｜署名 = {本体名}·N号 —— 与投递层 `_note_system_message`
            # 同一口径（开关关 ⇒ 两列留空，回到接线前形态）。
            owner = by = ""
            try:
                from shepherd.flow import avatar_handoff as _handoff_mod
                from shepherd.gateway import outbound_identity as _oi

                if _handoff_mod.enabled(_oi.owner()):
                    owner, by = _oi.owner(), _oi.by()
            except Exception:  # noqa: BLE001 - 取不到开关按「关」登记
                owner = by = ""
            record_outbound(
                self._current_chat_id(), [message_id],
                kind=KIND_FRAMEWORK_EVENT, text=text, owner=owner, by=by,
            )
        except Exception:  # noqa: BLE001 - 登记失败绝不影响提示投递
            logger.debug(
                "FeishuStatusReporter: turn-failed notice record failed", exc_info=True
            )

    # ── 框架事件：创建 / 归档 / 恢复走**卡片**（设计 §5.3）· Story cards ──────
    # 只覆写飞书：其他平台没有「卡片」这个概念（形态由各自适配器决定），
    # 基类的文本事件路径**逐字不动**。
    #
    # 卡片的**形态**是飞书的事 ⇒ 这里只构造**意图**（``story_card`` 的 RichForm），
    # 出站交给网关注入的口（``set_story_card_sink``）。没有出口 / 发送失败 ⇒
    # 交给 ``super()`` 走**既有文本事件**（消息绝不丢）。

    def framework_tool_event(
        self, tool_name: str, args: dict | None = None, *, result: str = ""
    ) -> bool:
        """框架事件（模型主动调用的持久化工具）⇒ 卡片优先 · Card-first events.

        ``story``（创建）/ ``story_archive``（归档 / 恢复）⇒ 生命周期卡片；
        其余（``story_delete`` / ``story_flow``）与**卡片发不出去**的情形 ⇒
        基类文本事件（``super().framework_tool_event``）。
        """
        if self._a2a_gate("framework_tool_event"):
            return True
        tool_name = _canonical_event_tool(tool_name)
        if tool_name in FRAMEWORK_EVENT_TOOLS and tool_name not in FRAMEWORK_EVENT_CALLBACK_TOOLS:
            data = parse_tool_json(result)
            if is_persistent_change(tool_name, data):
                intent = self._story_card_intent(tool_name, data or {})
                if intent is not None:
                    form, event, story_id = intent
                    if self._emit_story_card(form, event=event, story_id=story_id):
                        return True
        return super().framework_tool_event(tool_name, args, result=result)

    def _story_card_intent(
        self, tool_name: str, data: dict
    ) -> tuple[RichForm, str, str] | None:
        """框架事件 ⇒ 生命周期卡片意图（不是卡片事件 ⇒ ``None``）· Card intent.

        - ``story`` ⇒ 创建卡（蓝）
        - ``story_archive`` + ``status="reopened"`` ⇒ 恢复卡（橙）；否则归档卡（绿）

        ``story_id`` 拿不到 ⇒ ``None``（无从去重，也无从回落 —— 交给文本事件）。
        """
        tool_name = _canonical_event_tool(tool_name)
        locale = self.locales.lang
        operator = self.operator_name
        if tool_name == "story":
            story_id = str(data.get("id") or "").strip()
            if not story_id:
                return None
            try:
                phases = int(data.get("phases_created") or 0)
            except (TypeError, ValueError):
                phases = 0
            first_phase = ""
            phase_list = data.get("phases") or []
            if isinstance(phase_list, list) and phase_list:
                head = phase_list[0]
                if isinstance(head, dict):
                    first_phase = str(head.get("title") or "").strip()
            return (
                story_card.created_form(
                    title=str(data.get("title") or ""),
                    story_id=story_id,
                    flow=str(data.get("flow") or ""),
                    phases=phases,
                    first_phase=first_phase,
                    operator=operator,
                    locale=locale,
                    agent=self.agent,
                ),
                story_card.EVENT_CREATED,
                story_id,
            )
        if tool_name == "story_archive":
            story_id = str(data.get("story_id") or "").strip()
            if not story_id:
                return None
            title = str(data.get("story_title") or "")
            if data.get("status") == "reopened":
                return (
                    story_card.restored_form(
                        title=title,
                        story_id=story_id,
                        new_status=str(data.get("new_status") or ""),
                        operator=operator,
                        locale=locale,
                        agent=self.agent,
                    ),
                    story_card.EVENT_RESTORED,
                    story_id,
                )
            return (
                story_card.archived_form(
                    title=title,
                    story_id=story_id,
                    status_before=str(data.get("archived_from_status") or ""),
                    operator=operator,
                    locale=locale,
                    agent=self.agent,
                ),
                story_card.EVENT_ARCHIVED,
                story_id,
            )
        return None

    def _emit_story_card(self, form: RichForm, *, event: str, story_id: str) -> bool:
        """生命周期卡片出站（投递口由网关注入）· Story-card egress.

        Returns:
            ``True`` —— 卡片已发出（或同一事件已发过 ⇒ 不重复打扰）；
            ``False`` —— 没有出口 / 发送失败 ⇒ 调用方回落**文本事件**。
        """
        sink = _story_card_sink
        chat_id = self._current_chat_id()
        if sink is None or not chat_id:
            return False
        try:
            return bool(sink(chat_id, form, event=event, story_id=story_id))
        except Exception as exc:  # noqa: BLE001 - 卡片失败不得拖垮上报（回落文本）
            print(
                f"[story-card] ⚠️ sink failed story={story_id} event={event}: {exc}",
                flush=True,
            )
            return False

    def _state_key(self) -> tuple[str, str]:
        return (self._current_chat_id(), self._topic_anchor())

    def _state(self) -> _ToolGroupState:
        """取当前 ``(chat, topic)`` 的工具组状态（懒建）· Current group state."""
        key = self._state_key()
        with self._states_lock:
            state = self._states.get(key)
            if state is None:
                state = _ToolGroupState(chat_id=key[0], anchor=key[1])
                self._states[key] = state
            return state

    # ── 兼容属性 · Compatibility accessors（测试 / 旧排障脚本直接读这些字段）──
    @property
    def _group_msg_id(self) -> str:
        return self._state().msg_id

    @_group_msg_id.setter
    def _group_msg_id(self, value: str) -> None:
        self._state().msg_id = value

    @property
    def _group_lines(self) -> list[str]:
        return self._state().lines

    @_group_lines.setter
    def _group_lines(self, value: list[str]) -> None:
        self._state().lines = value

    @property
    def _group_flushed(self) -> int:
        return self._state().flushed

    @_group_flushed.setter
    def _group_flushed(self, value: int) -> None:
        self._state().flushed = value

    @property
    def _group_edits(self) -> int:
        return self._state().edits

    @_group_edits.setter
    def _group_edits(self, value: int) -> None:
        self._state().edits = value

    @property
    def _last_edit_ts(self) -> float:
        return self._state().last_edit_ts

    @_last_edit_ts.setter
    def _last_edit_ts(self, value: float) -> None:
        self._state().last_edit_ts = value

    @property
    def _edit_timer(self) -> Any:
        return self._state().timer

    @_edit_timer.setter
    def _edit_timer(self, value: Any) -> None:
        self._state().timer = value

    @property
    def _last_sent(self) -> float:
        return self._state().last_sent

    @_last_sent.setter
    def _last_sent(self, value: float) -> None:
        self._state().last_sent = value

    def set_chat_id(self, chat_id: str) -> None:
        """Update target chat ID for the current message context.

        换会话上下文 = **新的一轮**（每条入站消息前调用一次）⇒ 先封上一轮的组：
        否则本轮的工具行会续写到**上一轮那条消息**上（跨轮污染）。

        ``chat_id`` 同时写 ContextVar：两条群 lane 并行时，后一条的
        ``set_chat_id`` 不会改掉前一条的目标（``self.chat_id`` 只留作兼容）。
        """
        self.break_tool_group("chat_context")
        _CURRENT_CHAT.set((chat_id or "").strip())
        self.chat_id = chat_id
        # 新一轮 ⇒ 上一轮「CoT 建不起来」的判定作废（新回合值得再试一次：
        # 上次可能是网络抖动）。不清的话，一次失败会让这条会话**永久**回落 txt。
        self._cot_failed().clear()
        # A2A 闸门的「本轮已留痕」同样按回合重置
        noted = getattr(self, "_a2a_noted", None)
        if noted is not None:
            noted.clear()

    # ── 工具组：一条消息、内容演进 · Tool group（设计 §2.8.2 ②③④）──────────

    def _edit_capable(self) -> bool:
        """平台适配器**是否有就地编辑能力** · Capability probe（「方法存在即启用」）.

        判据见 :func:`shepherd.gateway.adapter_base.has_edit_capability`
        （``type(adapter).edit_message is not PlatformAdapter.edit_message``）。
        探测不到 ⇒ 逐条发（保守；对比「误判为支持」会让编辑静默失败）。
        """
        return has_edit_capability(self.adapter)

    def _edit_limit(self) -> int:
        """平台**单条消息**的编辑次数上限（``0`` = 未知 ⇒ 不做上限封组）.

        平台事实由**适配器**给出（:func:`edit_limit_per_message`）—— 上层不猜数字。
        """
        return edit_limit_per_message(self.adapter)

    def _at_edit_limit(self, state: _ToolGroupState | None = None) -> bool:
        """本条组消息是否**已用满**编辑次数（未知上限 ⇒ 永远 ``False``）.

        达到后该消息**永久不可编辑**，所以判据用在「写入之前」：主动换组，
        而不是撞上永久失败再降级（设计 §2.8.2 ③④）。
        """
        state = state or self._state()
        limit = self._edit_limit()
        return bool(limit) and state.edits >= limit

    def _tool_progress_allowed(self) -> bool:
        """本轮是否允许输出工具进度 · Is tool progress allowed here?

        **群聊的唯一判据** = :mod:`chat_policy` 的 ``group.show_tool_progress``
        （可按 ``rules.<chat_id>`` 单群覆盖）。私聊保持接线前行为（允许）。

        为什么放在状态层而不是只在 ``_deliver_out``：状态层的工具行是**另一条
        出站路径**（``_send_line`` → 适配器），不经过统一投递层；只在投递层加门
        会漏掉这里（2026-11-30 群聊实测：群策略关，工具组仍落主线）。
        """
        if not self._current_chat_id() or not group_topic.is_group_chat(
            self._current_chat_id()
        ):
            return True
        return bool(
            chat_policy.for_chat("group", self._current_chat_id()).show_tool_progress
        )

    def _topic_anchor(self) -> str:
        """本轮状态行的落点话题 · Topic anchor for status lines.

        两个锚点**语义不同**，不能只读一个：

        - ``card_topic``：分身回报卡片 / 本体对卡片的回复（进程级，带 chat 校验）
        - ``group_topic``：群聊入站消息所在话题（ContextVar，随本轮上下文传播）

        优先级保持既有行为：卡片锚点优先；卡片锚点不属于当前会话（并发 lane
        串台）⇒ 丢弃；否则用群话题锚点。都没有 ⇒ 空串 ⇒ 主线（DM / 人类对话
        行为不变）。
        """
        card = card_topic.current()
        if card:
            card_chat = card_topic.chat_id()
            if not card_chat or card_chat == self._current_chat_id():
                return card
        return group_topic.current_anchor()

    def _send_line(
        self,
        text: str,
        *,
        state: _ToolGroupState | None = None,
        form: str = CONTENT_PLAIN,
    ) -> str:
        """经**通道协议**发一条新消息 ⇒ 返回 ``message_id``（``""`` = 没句柄/失败）.

        - 形态由**适配器**决定（本层只说「发一条文本」）—— 出站路径统一，编辑同理：
          编辑也走适配器，**上层不出现平台特有知识、不新增直发点**。
        - ``form`` 是**内容格式**（平台无关，``text`` / ``markdown``）—— 默认
          ``text`` 与接线前逐字一致；失败回合的系统提示要渲染围栏代码块 ⇒
          ``markdown``（GitHub #555）。
        - **话题隔离**：锚点已置位 ⇒ 工具行也投进本轮话题（与结论同处一处，
          不与人类会话混在一起）。锚点为空（DM / 无话题）⇒ 逐字走主线。
          话题回复失败 ⇒ **回落主线**（状态上报失败不得丢内容）。
        - ``state`` 显式传入时用它的 chat/anchor（尾边沿补刷定时器线程没有
          ContextVar，必须把状态带过去，不能用空上下文重算）。
        - 异常静默（状态上报失败不得拖垮网关）；拿不到句柄 ⇒ 调用方按「无句柄」
          处理（不开组 / 逐条发），**绝不假装成功**。
        """
        state = state or self._state()
        chat_id = state.chat_id
        if not self.adapter or not chat_id or not text:
            return ""
        try:
            # 默认形态与接线前**逐字一致**：不传 ``form``（调用形状不变 ⇒ 既有
            # 断言 `"form" not in kwargs` 照旧成立）；只有显式换形态（markdown）才传。
            kwargs: dict[str, str] = {} if form == CONTENT_PLAIN else {"form": form}
            result = None
            anchor = state.anchor
            if anchor and hasattr(self.adapter, "reply_text_sync"):
                result = self.adapter.reply_text_sync(
                    anchor, text, reply_in_thread=True, **kwargs
                )
                if not getattr(result, "success", False):
                    result = None  # 话题回复没成 ⇒ 回落主线（绝不丢内容）
            if result is None:
                result = self.adapter.send_text_sync(chat_id, text, **kwargs)
        except Exception:
            return ""  # Don't crash the gateway just because status reporting fails
        state.last_sent = time.time()
        return str(getattr(result, "message_id", "") or "")

    def break_tool_group(self, kind: str = "", target: str = "") -> None:
        """封组 —— **中断事件分隔工具组**（设计 §2.8.2 ③）· Close the current group.

        - 先把未刷出的行刷进组消息（编辑），**再**封组 ⇒ 内容不丢
        - 空组 ⇒ 纯 no-op（可在任何事件上无条件调用，零副作用）
        - ``target`` 非空且与当前话题的会话不同 ⇒ **不封**（别的会话的消息不打断
          当前话题的组；按 ``state.chat_id`` 判，不读全局 ``self.chat_id``）
        """
        state = self._state()
        if not state.msg_id and not state.lines:
            return
        if target and state.chat_id and target != state.chat_id:
            return
        self.flush_tool_group(state)
        print(
            f"[status] 工具组封组（原因={kind or 'unspecified'}；"
            f"组内 {len(state.lines)} 行 / 已编辑 {state.edits} 次）",
            flush=True,
        )
        self._reset_group(state)

    def flush_tool_group(self, state: _ToolGroupState | None = None) -> bool:
        """把累积行刷成一次编辑（内容 = **组内全文**）· Flush accumulated lines.

        ``state`` 由尾边沿补刷定时器显式传入（定时器线程没有当前回合的
        ContextVar，不能重新解析 ``(chat, topic)``）。
        """
        state = state or self._state()
        self._cancel_edit_timer(state)
        if not state.msg_id or state.flushed >= len(state.lines):
            return True
        if self._at_edit_limit(state):
            # 本条消息的编辑次数**已用满** ⇒ 不再去撞平台（撞了 = 永久不可编辑）：
            # 未刷出的行按新消息逐条发出 ＋ 封组 ＋ 留痕（设计 §2.8.2 ③④）
            self._degrade_tool_group("单条消息编辑次数已用完", state)
            return False
        if not self._edit_group_message(state, "\n".join(state.lines)):
            self._degrade_tool_group("", state)
            return False
        state.flushed = len(state.lines)
        state.last_edit_ts = time.time()
        return True

    def _edit_group_message(self, state: _ToolGroupState, text: str) -> bool:
        """调**适配器**编辑组消息（串行化；异常不抛）· Edit the group message."""
        adapter = self.adapter
        message_id = state.msg_id
        if adapter is None or not message_id:
            return False
        with self._edit_lock:
            try:
                edited = bool(adapter.edit_message(message_id, text, msg_type="text"))
            except Exception:
                return False
        if edited:
            # 记成功次数：平台对单条消息的编辑次数有**硬上限** ⇒ 达到前主动换组
            state.edits += 1
        return edited

    def _append_tool_line(self, line: str, *, force: bool = False) -> None:
        """工具行 ⇒ 追加进工具组（一条消息、内容演进）· Append a tool line."""
        state = self._state()
        if force:
            self.break_tool_group("force")
            self._send_line(line, state=state)
            return
        if not state.msg_id:
            self._open_tool_group(state, line)
            return
        if self._at_edit_limit(state):
            # ③ 第 7 类封组事件：**达到编辑次数上限 ⇒ 主动开新组**
            self.break_tool_group("edit_limit")
            self._open_tool_group(state, line)
            return
        if self._group_len(state) + 1 + len(line) > _TOOL_GROUP_MAX_LEN:
            self.break_tool_group("overflow")
            self._open_tool_group(state, line)
            return
        state.lines.append(line)
        self._maybe_flush_edit(state)

    def _group_len(self, state: _ToolGroupState) -> int:
        """组消息当前内容字符数（含换行 —— 与最终编辑内容逐字一致）."""
        if not state.lines:
            return 0
        return sum(len(x) for x in state.lines) + len(state.lines) - 1

    def _open_tool_group(self, state: _ToolGroupState, line: str) -> None:
        """开新组 —— 发一条新消息并记下**组消息 id**（拿不到句柄 ⇒ 不开组）."""
        message_id = self._send_line(line, state=state)
        if not message_id:
            return
        state.msg_id = message_id
        state.lines = [line]
        state.flushed = 1
        state.edits = 0  # 新消息 ⇒ 编辑次数清零
        state.last_edit_ts = time.time()

    def _maybe_flush_edit(self, state: _ToolGroupState) -> None:
        """编辑频率节流 —— 窗口内只更新缓冲，到期一并刷出（**不丢内容**）."""
        if not state.msg_id or state.flushed >= len(state.lines):
            return
        if len(state.lines) - state.flushed >= self.flush_lines:
            self.flush_tool_group(state)
            return
        waited = time.time() - state.last_edit_ts
        if waited >= self.edit_interval_sec:
            self.flush_tool_group(state)
            return
        self._schedule_edit_timer(state, self.edit_interval_sec - waited)

    def _schedule_edit_timer(self, state: _ToolGroupState, delay: float) -> None:
        """尾边沿补刷（已有待补刷的定时器 ⇒ 不重复排）."""
        if state.timer is not None:
            return
        try:
            timer = threading.Timer(max(delay, 0.0), self._on_edit_timer, args=(state,))
            timer.daemon = True
            state.timer = timer
            timer.start()
        except Exception:
            state.timer = None

    def _on_edit_timer(self, state: _ToolGroupState) -> None:
        state.timer = None
        try:
            self.flush_tool_group(state)
        except Exception:
            pass

    def _cancel_edit_timer(self, state: _ToolGroupState | None = None) -> None:
        state = state or self._state()
        timer = state.timer
        state.timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _reset_group(self, state: _ToolGroupState | None = None) -> None:
        """封组：清空组状态（下一条工具行 ⇒ 新消息、新组）."""
        state = state or self._state()
        self._cancel_edit_timer(state)
        state.msg_id = ""
        state.lines = []
        state.flushed = 0
        state.edits = 0

    def _degrade_tool_group(
        self, reason_hint: str = "", state: _ToolGroupState | None = None
    ) -> None:
        """编辑失败降级（设计 §2.8.2 ④）· Degrade to per-line sends（**不丢内容**）."""
        state = state or self._state()
        total = len(state.lines)
        pending = state.lines[state.flushed:]
        for line in pending:
            self._send_line(line, state=state)
        reason = str(getattr(self.adapter, "last_edit_error", "") or "edit failed")
        fail_reason = f"{reason_hint}（{reason}）" if reason_hint else reason
        print(
            f"[status] ⚠️ 工具组降级逐条发"
            f"（组内 {total} 行 / 未刷出 {len(pending)} 行；原因：{fail_reason}）",
            flush=True,
        )
        self._reset_group(state)

    # ── 消息分层：持久化工具 ⇒ 框架事件（不走灰字进度）· Tier routing ──

    def _display_mode(self) -> str:
        """生效的显示模式（``txt`` / ``cot``，现读不缓存）· Tool-display mode."""
        return feishu_cot.mode(self._mode_agent())

    def _mode_agent(self) -> str:
        """配置灰度用的 profile（网关构造后注入；未注入 = 实例层）."""
        return str(getattr(self, "agent", "") or "")

    def _in_group(self) -> bool:
        """本轮是不是群聊（判据在 ``group_topic`` 的登记表，不猜 chat_id 前缀）."""
        chat = self._current_chat_id()
        return bool(chat) and group_topic.is_group_chat(chat)

    def _cot_failed(self) -> set[str]:
        """本回合「CoT 用不了」的会话集合（创建失败 ⇒ 本回合不再重试）.

        按 ``chat`` 记而不是按开关记：一次失败后不断重试，只会让**每个**工具
        都等一次注定失败的 HTTP —— 首调用已经付过代价，余下的直接回落。
        """
        chats = getattr(self, "_cot_failed_chats", None)
        if chats is None:
            chats = set()
            self._cot_failed_chats = chats
        return chats

    def _cot_write_start(self, tool_name: str, args: dict | None, call_id: str) -> bool:
        """把工具开始写进思考过程（回合内第一次才建气泡）· Feed TOOL_CALL_START.

        Returns:
            ``True`` = 已写进 CoT；``False`` = 本会话的 CoT 用不了
            （创建失败 / 适配器不支持）⇒ 调用方按会话类型回落。
        """
        chat = self._current_chat_id()
        if self._a2a_gate("cot"):
            if chat:
                self._cot_failed().add(chat)
            return False
        if not chat or chat in self._cot_failed():
            return False
        # 折叠标题 = {emoji} 工具名: 参数（人读一行）：
        # emoji 由**标题**承载，卡片不再自绘图标（``icon`` 字段已停发）——
        # 移动端上绘制出来的那个图标看不见，标题里的 emoji 一定看得见。
        # 参数并入标题而不是只发 TOOL_CALL_ARGS：ARGS 的 delta 按 AG-UI 语义是
        # **参数 JSON 的流式片段**，纯文本预览在客户端解析不出结构 ⇒ 参数根本不显示，
        # 只留一个工具名。标题是客户端必然渲染的字段，放这里才可靠。
        # 群聊只留标签：群里不受 show_tool_progress 限制，参数预览默认不出群
        # （与「群聊不带结果预览」同一条隐私边界）。
        label = self._tool_word(tool_name)
        icon = self._tool_icon(tool_name, args)
        head = f"{icon} {label}" if icon else label
        preview = "" if self._in_group() else self._arg_preview(tool_name, args)
        if preview:
            # 标题不过 args_preview 那道清洗，这里补上：去 ANSI + 掩码敏感值 + 截断
            preview = feishu_cot.sanitize_preview(preview, limit=80)
        ok = feishu_cot.tool_start(
            self.adapter,
            chat,
            call_id=call_id,
            tool_name=tool_name,
            title=f"{head}: {preview}" if preview else head,
            args_preview="",
            agent=self._mode_agent(),
            anchor=self._topic_anchor(),
        )
        if not ok:
            self._cot_failed().add(chat)
        return ok

    def _cot_write_done(self, tool_name: str, result: str, call_id: str) -> None:
        """把工具结束写进思考过程（群聊不带结果预览）· Feed end events."""
        chat = self._current_chat_id()
        if not chat or chat in self._cot_failed():
            return
        feishu_cot.tool_end(
            self.adapter,
            chat,
            call_id=call_id,
            tool_name=tool_name,
            result=result,
            is_group=self._in_group(),
            agent=self._mode_agent(),
        )

    def tool_called(self, tool_name: str, args: dict | None = None, *, force: bool = False, call_id: str = "") -> None:
        """工具进度 —— **持久化工具不发灰字**（事件在完成时一次性发出）.

        例外：审批类持久化工具（``story_delete`` / ``story_archive`` ∈
        :data:`APPROVAL_TOOLS`）保留 ``⏳`` 进度行 —— 审批可见性要求
        「状态先于审批卡可见」（绕过节流窗口）。

        显示模式分流（设计 ``ack-and-status.md`` §2.13）:

        - ``txt``（默认）⇒ 下面的两条规则**逐字不动**。
        - ``cot`` ⇒ 写进原生思考过程气泡，**不出文本工具组**；审批 ``force``
          行照旧发文本；有话题锚点 ⇒ 文本组零输出（CoT 也不建）；
          CoT 创建失败 ⇒ 回落 ``txt`` 路径（私聊文本组、群聊按门禁静默）。
        """
        if self._a2a_gate("tool_called"):
            return
        if self._display_mode() == feishu_cot.MODE_COT:
            if self._topic_anchor():
                # 有话题锚点 ⇒ 文本组零输出（§2.13「有话题锚点不输出」）。
                # ⚠️ 审批 ``force`` 行是**另一条**通道（§2.13 第 5 条「照旧」），
                #    它不属于「文本工具组」，仍要发 —— 授权卡可见性不可失。
                if force:
                    super().tool_called(tool_name, args, force=True)
                return
            wrote = self._cot_write_start(tool_name, args, call_id)
            if force:
                super().tool_called(tool_name, args, force=True)
                return
            if wrote:
                return
            # 创建失败 ⇒ 落到下面 txt 路径（群聊仍受 show_tool_progress 门禁）
        canon = _canonical_event_tool(tool_name)
        if canon in FRAMEWORK_EVENT_TOOLS and canon not in approval_tools():
            return
        super().tool_called(tool_name, args, force=force)

    def tool_done(self, tool_name: str, args: dict | None = None, *, elapsed_ms: float = 0, result: str = "", force: bool = False, call_id: str = "") -> None:
        """完成行分层路由 —— **代码顺序不可换**（换了会误杀框架工具）.

        ① **框架事件优先**：``FRAMEWORK_EVENT_TOOLS`` 且本次调用造成持久变更
           ⇒ 事件已发 ⇒ 静默返回（**非 force 也要发** —— 不受方案 B 影响）。
        ② **非 ``force`` 的完成行 ⇒ 不发**（方案 B）：``tool_called`` 已经发过
           那一条 ⇒ 同一次调用**恒 1 条**。此前完成行另发一条新消息，全靠 5 秒
           节流窗口压制 ⇒ 执行 <5s 时被吞（1 条）、>5s 时两条都出（2 条）——
           同一次调用两种条数，正是本次要修的不一致。
           语义对齐 Hermes（``gateway/run.py``：``tool.completed`` 直接丢弃）。
        ③ ``force=True``（审批类 ``APPROVAL_TOOLS``）⇒ 逐字保留
           ``super().tool_done(...)`` —— 「⏳ 状态先于授权卡可见」不可失。

        ⚠️ **只做减法**：``force`` 通道与框架事件通道的可见性逐字不变；
        逐行输出型（CLI／journald）**不受本覆写影响**（它们走基类，保留完成行
        与结果预览 —— 那是调试可观测性，条数不是问题）。

        📌 适用范围：本规则是「**每条上报 = 一条消息**」形态的通用纪律，飞书是今日
        唯一实例；后续新增**无编辑能力的消息平台**必须共用同一条规则，否则
        「同一次调用两行」会在那里复现。

        设计：``docs/design/ack-and-status.md`` §2.8.2 ①「完成行不发」。

        已知代价（有意接受）：非 ``force`` 路径失去 ``_result_preview`` 结果预览
        —— Hermes 本来就没有结果预览 ⇒ 属**对齐**，非退化。

        📌 与「工具组演进」的衔接（本卡合并进来的另一半）：飞书有编辑能力时，
        ``tool_called`` 那一行进**工具组**（一条消息、内容演进）；完成行依旧不发 ——
        组内也不会多一行（验收：连续 N 次工具调用 ⇒ 1 条消息、N 行）。

        📌 ``cot`` 模式（设计 §2.13）：先写思考过程的结束事件（``TOOL_CALL_END``
        ＋私聊的 ``TOOL_CALL_RESULT``），**再**走 ①③ —— ② 那条「非 force 的
        完成行不发」只针对文本工具组（cot 下没有组，也没有那条行）。
        """
        if self._a2a_gate("tool_done"):
            return
        # 别名折算在**入口**做一次（``issue*`` ⇒ ``story*``）—— 门禁与分支一律判
        # 规范名，事件表 / 信号表因此只保留一份规范键（不抄第二套键表）。
        # 展示名另存：model 调的是 ``issue_flow``，locales 里它有**自己的文案**
        # （``tool.label_plain.issue_flow`` = 工作项流程）⇒ CoT / force 完成行
        # 仍用实际调用名，不被折算改写成 ``story_flow`` 的文案。
        called_name, tool_name = tool_name, _canonical_event_tool(tool_name)
        if self._display_mode() == feishu_cot.MODE_COT and not self._topic_anchor():
            self._cot_write_done(called_name, result, call_id)
        # ① 框架事件优先（非 force 也要发）· framework events first
        if tool_name in FRAMEWORK_EVENT_TOOLS and self.framework_tool_event(
            tool_name, args, result=result
        ):
            return
        if self._display_mode() == feishu_cot.MODE_COT:
            # cot：没有文本工具组 ⇒ 只有审批 force 的完成行照旧（§2.13 第 5 条）
            if force:
                super().tool_done(called_name, args, elapsed_ms=elapsed_ms, result=result, force=True)
            return
        # ② 非 force 的完成行不发（方案 B）· no completion line without force
        if not force:
            return
        # ③ force=True（审批类）⇒ 逐字保留 · approval path unchanged
        super().tool_done(called_name, args, elapsed_ms=elapsed_ms, result=result, force=force)

    def _emit_framework_event(self, message: str) -> None:
        """框架事件出站 —— **统一投递层**（``kind=framework_event`` ⇒ post+md）.

        投递点由网关注入（``set_framework_event_sink``，网关侧 =
        ``_deliver_out(..., kind=KIND_FRAMEWORK_EVENT)``）⇒ 与 Agent 回复同一路径。
        未注入时回落**通道协议**的文本形态（``send_text_sync(form=markdown)`` ⇒
        平台自己渲染富文本，飞书 = ``post`` + ``md``，**形态不降级**，绝不因接线
        缺失把事件降成灰字或丢弃）；框架事件**不受节流**（不能被 ``throttle_sec``
        窗口吞掉），也**不受 ``show_tools`` 影响** —— ``/tools off`` 关的是「工具
        调用进度」，不是「系统事件」（事件是状态变更的必达通知）。

        ⚠️ 事件**不刷新**窗口时间戳：以前顺手 ``self._last_sent = now`` 会把紧随其
        后的工具行压进窗口里**静默吞掉**（设计 §2.8.1 次生缺陷②「心跳占用窗口」
        的同一类错误）—— 事件与工具行是两件事，谁的可见性都不该被对方吃掉。
        """
        if not self._current_chat_id():
            return
        if _framework_event_sink is not None:
            try:
                _framework_event_sink(self._current_chat_id(), message)
                return
            except Exception:
                pass  # 投递点异常 → 回落直发（事件比路径洁癖重要）
        if not self.adapter:
            return
        try:
            self.adapter.send_text_sync(
                self._current_chat_id(), message, form=CONTENT_MARKDOWN
            )
        except Exception:
            pass  # Don't crash the gateway just because status reporting fails

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        if self._a2a_gate(level or "emit"):
            return
        # 框架事件（模型主动调用的持久化工具）⇒ 投递层 + 不受节流（先于 allowed 判定）
        # 框架事件同时是**封组事件**（设计 §2.8.2 ③）：先把工具组刷完再发事件，
        # 时间线才不交错（组内演进、组间分隔）。
        if kwargs.get("framework_event"):
            self.break_tool_group("framework_event")
            self._emit_framework_event(message)
            return
        # 群聊工具进度门禁：状态层是**独立出站路径**，不能只靠投递层的
        # `KIND_TOOL_PROGRESS` 分支（2026-11-30 群聊实测漏点）。
        if level == "tool" and not self._tool_progress_allowed():
            return
        allowed = {"error", "gateway"}
        if self.show_tools:
            allowed.add("tool")
        if self.show_response_stats:
            allowed.add("response")
        if level not in allowed:
            return
        if not self.adapter or not self._current_chat_id():
            return

        force = bool(kwargs.get("force", False))
        group_mode = self._edit_capable()
        if level == "tool" and group_mode:
            # ── 形态①：**一条消息、内容演进**（适配器有编辑能力）──
            # 无窗口节流 ⇒ 设计 §2.8.1 的三个次生缺陷（吞别的工具的状态 /
            # 心跳占用窗口 / 吞错误）**一并消失**：节流改成「编辑频率」，
            # 窗口内的写入只更新缓冲，**不丢内容**。
            self._append_tool_line(message, force=force)
            return

        # ── 形态②：**逐条发**（设计 §2.8.2 ⑤）──
        # 窗口节流**只**服务于「无编辑能力」的平台（§三 用户裁定：不改动）。
        # 有编辑能力时走到这里的只剩 error / gateway —— 它们是**封组事件**，
        # 而且**必须必达**（§2.8.1 次生缺陷③：错误曾被窗口静默吞掉）。
        if (
            not force
            and not group_mode
            and time.time() - self._last_sent < self.throttle_sec
        ):
            return
        if group_mode:
            self.break_tool_group(f"level:{level}")
        # 工具进度 ⇒ **通道协议**的文本形态（平台决定渲染；不再直调
        # ``send_message_sync`` 原语 —— 用户原则 2026-09-25：出站途径必须统一）
        self._send_line(message)


# ═══════════════════════════════════════════════════════
# FluteStatusReporter
# ═══════════════════════════════════════════════════════

#: 一条工具进度行的上报超时（秒）。牧笛服务端在本机（POST localhost）⇒ 正常在
#: 几毫秒内返回；取 2s 是「正常延迟的几十倍」，同时把「服务端挂了」的代价钉死在
#: 每行 2s（进度是旁路：一行写不进去，丢掉比拖慢回合划算）。适配器自己的 HTTP
#: 超时是 5s —— 这里是**外层上限**，不是替它重设。
_FLUTE_PROGRESS_TIMEOUT = 2.0


def _run_awaitable_sync(factory: Callable[[], Any], *, timeout: float) -> Any:
    """同步上下文跑一个协程（独立线程 ＋ 自建事件循环）· Run a coroutine synchronously.

    与 ``PlatformAdapter.send_text_sync`` 同一实现策略（进程内已有先例）：状态上报
    发生在**同步上下文**（工具执行线程），而适配器的过程通道是 ``async``。
    传的是**构造函数**而不是协程对象 —— 线程没起来 / 提前放弃时不会留下「从未
    await 的协程」（那会在 GC 时抛 RuntimeWarning，把一条旁路的失败变成别人的噪音）。

    🔴 ``shutdown(wait=False)`` 是**这条超时能成立的前提**：用 ``with`` 退出会走
    ``shutdown(wait=True)`` ⇒ 超时抛出后仍在原地等那个线程跑完（适配器自己的
    HTTP 超时也是 5s，两段还会叠加）—— 那就不是「超时」而是「等两遍」。
    放弃之后线程自行收尾（内部仍有 5s 上限），调用方立刻返回。
    """
    import asyncio
    import concurrent.futures

    def _run() -> Any:
        return asyncio.run(factory())

    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="flute-progress"
    )
    try:
        return pool.submit(_run).result(timeout=timeout)
    finally:
        # 不等待：超时后调用方（工具执行线程 / 回合）必须立刻拿到控制权
        pool.shutdown(wait=False)


class FluteStatusReporter(StatusReporter):
    """牧笛过程面 —— 工具行上报到**事件账本**，一条事件一行，不占消息面。

    与飞书的分工由**平台能力**决定，不是偏好差异：

    - 牧笛**没有可编辑消息** ⇒ 不做工具组（``break_tool_group`` 保持基类 no-op）：
      一条事件一行；「同一次调用恒一行」由下面的 ``tool_done`` 承担。
    - 牧笛会话**每回合不同** ⇒ 目标**不写死在实例上**（飞书硬绑 ``chat_id``），
      而是读回合上下文 :func:`current_turn_origin`（入站时置位，随
      ``copy_context()`` 跨线程交接）。
    - 取不到回合归属 ⇒ **no-op**（宁可少一行，也不猜会话 —— 与 Hermes 侧同一口径）。
    - 对端是**智能体**（A2A）⇒ **no-op**（服务端 204 已兜底，这里再做一层是防
      「将来换服务端实现」；A2A 没有人类观众，过程面不该往对端灌）。
    - 上报失败**静默** —— 过程面是旁路，绝不拖累回合。

    Args:
        locale: Language code.
        adapter: 牧笛适配器（须声明 ``report_tool_progress``；没声明 ⇒ 全程静默）。
    """

    def __init__(self, locale: str = "en", *, adapter: Any = None):
        super().__init__(locale=locale)
        self.adapter = adapter

    # ── 选路 · Turn selection ─────────────────────

    def owns_turn(self) -> bool:
        """本回合的过程面**归牧笛**吗 · Does this turn's process lane belong to Flute?

        判据全在回合上下文里（实例上不存可变状态 ⇒ 并发两条通道互不串号）。
        供分流层（:func:`route_tool_lines_to`）在**调用之前**先问一句：否则飞书
        报告器的 ``tool_called`` 会先把这条行处理掉（它有自己的框架事件规则）。
        """
        return current_turn_origin().has_audience()

    # ── 过程面出口 · Process-lane egress ──────────

    def context_compressed(self, **kwargs: Any) -> bool:
        """牧笛通道**没有**压缩提示的形态 ⇒ no-op（0.9.2 · #601）.

        牧笛的过程面只有「工具进度事件」一条：硬塞会把一条状态提示伪装成工具行；
        更不得回落成模型消息。返回 ``False``（本通道没发）。
        """
        return False

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        """只认 ``tool`` 这一层 · Only the tool lane exists on Flute.

        其它层（``error`` / ``gateway`` / ``memory`` …）在牧笛通道**没有对应形态**：
        牧笛的过程面只有「工具进度事件」一条，硬塞会把状态行伪装成工具行。
        """
        if level != "tool":
            return
        self._report(
            str(message or ""),
            tool=str(kwargs.get("tool") or ""),
            state=str(kwargs.get("state") or "running"),
        )

    def tool_called(self, tool_name: str, args: dict | None = None, *, force: bool = False, call_id: str = "") -> None:
        """工具开始 —— 行**复用基类构造**（同一对渲染函数 ＋ 同一套文案）.

        与基类唯一的差别：把**工具真名**一并交给上报 —— 适配器的过程通道本来就
        优先用结构化工具名（「网关知道真名，别拿正则猜」），标签是中文、
        ledger 里的 ``tool`` 该是英文真名。

        ``call_id`` 只做参数兼容（原生 CoT 是飞书侧能力；牧笛过程面一行一事件，
        不需要把同一次调用的三件事配起来）。
        """
        if force:
            line = self.locales.t(
                "tool.called_approval",
                label=self._tool_label(tool_name, args, plain=True),
                arg=self._arg_preview(tool_name, args),
            )
        else:
            line = self.locales.t(
                "tool.called",
                label=self._tool_label(tool_name, args),
                arg=self._arg_preview(tool_name, args),
            )
        self._report(line, tool=tool_name)

    def tool_done(
        self,
        tool_name: str,
        args: dict | None = None,
        *,
        elapsed_ms: float = 0,
        result: str = "",
        force: bool = False,
        call_id: str = "",
    ) -> None:
        """完成行分层 —— **非 ``force`` 不发**（与飞书方案 B 同一条纪律）.

        ``tool_called`` 已经报过那一条 ⇒ 同一次调用**恒 1 行**（否则「一行变两行」）。
        ``force=True``（审批类工具）照发：**状态先于授权卡可见**不可失。
        """
        if not force:
            return
        line = self.locales.t(
            "tool.done",
            label=self._tool_label(tool_name, args, plain=True),
            arg=self._arg_preview(tool_name, args),
            result=self._result_preview(tool_name, result),
        )
        self._report(line, tool=tool_name, state="ok")

    # ── 上报 · Report ────────────────────────────

    def _report(self, line: str, *, tool: str = "", state: str = "running") -> None:
        """一条过程行 ⇒ ``adapter.report_tool_progress``（失败静默）.

        会话解析**归适配器**（``thread_id`` 优先：统一会话号 ``cv_…``；否则它按
        ``chat_id`` 查自己的表）—— 本层只递**它知道的事实**，不发明会话。
        """
        text = str(line or "").strip()
        if not text:
            return
        turn = current_turn_origin()
        if not turn.has_audience():
            return
        report = getattr(self.adapter, "report_tool_progress", None)
        if not callable(report):
            # 适配器没声明这个过程通道（旧部署 / 别的平台）⇒ 静默：
            # 过程面**没有回落面**，回落成消息就等于把过程漏进对话。
            return
        try:
            _run_awaitable_sync(
                lambda: report(
                    text,
                    chat_id=turn.chat_id,
                    thread_id=turn.conversation_id,
                    tool=tool,
                    state=state,
                ),
                timeout=_FLUTE_PROGRESS_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 - 旁路：丢一行进度无所谓，绝不拖累回合
            logger.debug(
                "[flute] 工具进度上报失败（已静默）line=%r", text[:80], exc_info=True
            )


def route_tool_lines_to(reporter: StatusReporter, side: Optional[StatusReporter]) -> None:
    """把报告器的**工具行**按回合分流到牧笛（其余逐字走原报告器）· Route tool lines.

    形态与 ``run_feishu._tracked_emit`` 同一处置（**换的是实例上的 ``emit``**）：

    - 不新增投递点：工具行仍然只从报告器出口出去，只是**出口前先问一句归谁**；
    - **不改** ``FeishuStatusReporter`` —— 飞书回合调到的还是原来那个 emit
      （含 ``_tracked_emit`` 的活动时间戳刷新，行为逐字不变）；
    - 牧笛回合 ⇒ 交给 ``side``（它自己再判一次归属，取不到会话就 no-op）。

    摘除 = 再调一次并传 ``None``（见下），或把原来的 emit 换回去 —— 摘掉只是
    「牧笛看不到过程行」，飞书与回合本身不受影响。

    Args:
        reporter: 进程级报告器（**原地换 emit ＋ tool_called ＋ tool_done**）。
        side: 牧笛报告器（须有 ``owns_turn()`` —— 即 :class:`FluteStatusReporter`）；
            ``None`` ⇒ 恢复接线前的实现（摘除用）。
    """
    base_emit = getattr(reporter, "_pre_flute_emit", None) or reporter.emit
    base_called = getattr(reporter, "_pre_flute_tool_called", None) or reporter.tool_called
    base_done = getattr(reporter, "_pre_flute_tool_done", None) or reporter.tool_done
    if side is None:
        reporter.emit = base_emit  # type: ignore[method-assign]
        reporter.tool_called = base_called  # type: ignore[method-assign]
        reporter.tool_done = base_done  # type: ignore[method-assign]
        return

    # 「这一路归牧笛吗」的判据在牧笛报告器上（它读回合上下文）；取不到就当没有
    owns_turn = getattr(side, "owns_turn", None)

    def _owns() -> bool:
        return bool(callable(owns_turn) and owns_turn())

    def _tools_visible() -> bool:
        # `/tools off` 只置**报告器实例**上的 ``show_tools``（run_feishu 的命令分支）
        # ⇒ 分流必须吃同一个开关：否则牧笛回合会绕过全局「工具进度关闭」
        # （§2.8.2 ⑥「工具进度开关关闭 ⇒ 工具行零输出」是一条全局边界）。
        return bool(getattr(reporter, "show_tools", True))

    def _emit(level: str, message: str, **kwargs: Any) -> Any:
        if level == "tool" and _owns() and _tools_visible():
            side.emit(level, message, **kwargs)
            return None
        return base_emit(level, message, **kwargs)

    def _tool_called(
        tool_name: str, args: dict | None = None, *, force: bool = False, call_id: str = ""
    ) -> Any:
        # 🔴 在 **tool_called 这一层**截，而不是等 emit：只有这里拿得到**工具真名**。
        #    适配器的过程通道优先用结构化工具名（别让它从中文标签里正则猜）。
        if _owns() and _tools_visible():
            side.tool_called(tool_name, args, force=force, call_id=call_id)
            return None
        return base_called(tool_name, args, force=force, call_id=call_id)

    def _tool_done(
        tool_name: str,
        args: dict | None = None,
        *,
        elapsed_ms: float = 0,
        result: str = "",
        force: bool = False,
        call_id: str = "",
    ) -> Any:
        # 完成行同理**整条**交给 ``side``：非 ``force`` 静默（方案 B，同一次调用恒
        # 一行）；``force``（审批类）出 ✅ 行 —— 交给 ``side.tool_done`` 才拿得到
        # ``state="ok"`` 与**工具真名**（基类只有 ``emit`` 一个出口，两者都会丢：
        # ✅ 行会被标成 running，`tool` 只能从中文标签里猜）。
        # 框架事件工具的完成事件（飞书侧 ``framework_tool_event``）本来就是**飞书
        # 会话**的通道；牧笛回合的报告器 chat 是牧笛对端，那条路径打不到任何人 ⇒
        # 不截它只是在替一个必然失败的发送做组装。
        if _owns() and _tools_visible():
            side.tool_done(
                tool_name, args, elapsed_ms=elapsed_ms, result=result, force=force,
                call_id=call_id,
            )
            return None
        return base_done(
            tool_name, args, elapsed_ms=elapsed_ms, result=result, force=force,
            call_id=call_id,
        )

    # 记住接线前的实现 ⇒ 重复接线 / 摘除都不会把包装层叠起来
    reporter._pre_flute_emit = base_emit  # type: ignore[attr-defined]
    reporter._pre_flute_tool_called = base_called  # type: ignore[attr-defined]
    reporter._pre_flute_tool_done = base_done  # type: ignore[attr-defined]
    reporter.emit = _emit  # type: ignore[method-assign]
    reporter.tool_called = _tool_called  # type: ignore[method-assign]
    reporter.tool_done = _tool_done  # type: ignore[method-assign]


# ═══════════════════════════════════════════════════════
# JournaldStatusReporter
# ═══════════════════════════════════════════════════════

class JournaldStatusReporter(StatusReporter):
    """systemd Journal output — structured JSON one-liner per event.

    Each line is a JSON object with ``PRIORITY``, ``MESSAGE``, and
    ``SHEPHERD_MODULE`` fields that journald can index.

    Args:
        locale: Language code.
        enabled: If False, reporter is a no-op.
        stream: Output stream (default stderr).
    """

    _PRIORITY: dict[str, int] = {
        "info": 6, "gateway": 6, "memory": 6,
        "tool": 6, "response": 6, "gate": 6,
        "warn": 4, "error": 3,
    }

    def __init__(self, locale: str = "en", *, enabled: bool = True, stream=sys.stderr):
        super().__init__(locale=locale)
        self.enabled = enabled
        self._stream = stream

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        if not self.enabled:
            return
        entry = {
            "PRIORITY": str(self._PRIORITY.get(level, 6)),
            "MESSAGE": message,
            "SHEPHERD_MODULE": kwargs.get("module", ""),
            "LEVEL": level,
        }
        print(json.dumps(entry, ensure_ascii=False), file=self._stream, flush=True)


# ═══════════════════════════════════════════════════════
# NullStatusReporter
# ═══════════════════════════════════════════════════════

class NullStatusReporter(StatusReporter):
    """Silent reporter — all emits are no-ops.

    Useful for production when no status output is desired.
    """

    def __init__(self, locale: str = "en"):
        super().__init__(locale=locale)

    def context_compressed(self, **kwargs: Any) -> bool:
        """静默报告器 ⇒ 一律 no-op（0.9.2 · #601）."""
        return False

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        pass


# ═══════════════════════════════════════════════════════
# Legacy compatibility — keep old StatusReporter accessible
# ═══════════════════════════════════════════════════════

# ── Module-level instance for convenience ─────

_reporter: CLIStatusReporter | None = None


def get_reporter(*, enabled: bool = True) -> CLIStatusReporter:
    """Get or create the module-level CLI reporter (legacy).

    Args:
        enabled: If False, reporter is a no-op. Default True.
    """
    global _reporter
    if _reporter is None:
        _reporter = CLIStatusReporter(enabled=enabled)
    return _reporter
