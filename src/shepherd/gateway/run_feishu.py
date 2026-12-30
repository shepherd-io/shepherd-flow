#!/usr/bin/env python3
"""Shepherd Gateway — Feishu WebSocket

Design: docs/design/message-reliability.md
Design: docs/design/ack-and-status.md
"""
import concurrent.futures
import contextvars
import re
import json, os, sys, asyncio, threading, time, signal, yaml, random, queue
import platform
from pathlib import Path

# 框架 src 目录: SHEPHERD_FLOW_HOME 优先，否则按代码位置推导（开源适配，无硬编码路径）
# 本文件位于 <root>/src/shepherd/gateway/run_feishu.py → 上溯 4 层即仓库根（paths.py 为 3 层，本文件深一层）
_framework_root = Path(__file__).resolve().parent.parent.parent.parent
_src_dir = os.path.join(
    os.environ.get("SHEPHERD_FLOW_HOME", str(_framework_root)),
    "src",
)
sys.path.append(_src_dir)

from shepherd.feishu import resolve_feishu_base  # noqa: E402
from shepherd.paths import (  # noqa: E402
    get_builtin_skills_dir,
    get_flow_db_path,
    get_memory_db_path,
    get_profile_dir,
    get_runtime_db_path,
    get_shepherd_home,
    get_skills_dir,
    get_user_skills_dir,
    get_workspace_path,
    resolve_skill_dirs,
)
from shepherd.security.roles import (  # noqa: E402
    current_profile_id,
    env_profile_id,
    profile_id_is_explicit,
)

# ── 身份两轨 · Two identity tracks（Flute-10 · F5 归因失真）───────────────
#   ``PROFILE``            运行身份（**结构性**：路径 / 凭据 / 配置 / 权限 / 出站路由）
#                          —— 未显式声明 ``SHEPHERD_PROFILE`` ⇒ 回落框架默认；
#   ``ATTRIBUTION_PROFILE`` 归因身份（留痕 / 审批 ``requester``）= **显式声明**
#                          —— 未声明 ⇒ 空串 ⇒ 消费端如实记「未知」。
# ⚠️ 别把两者混用：拿运行身份的默认回落值去做归因，等于把「没人声明过」写成
#    「就是那只羊干的」——多实例共用同一进程环境时审计追溯会失真。
#    读取与默认值策略单点收敛在 ``shepherd.security.roles``（见其文档）。
PROFILE = current_profile_id()
ATTRIBUTION_PROFILE = env_profile_id()
if not profile_id_is_explicit():
    print(
        "[identity] ⚠️ SHEPHERD_PROFILE not declared — runtime identity falls back to the "
        f"framework default '{PROFILE}'; attribution (audit operator / approval requester / "
        "card trace agent=) is recorded as unknown. Set SHEPHERD_PROFILE for this instance.",
        flush=True,
    )
SHEPHERD_HOME = get_shepherd_home()

# ── 飞书凭据：**单一真源**（env → per-profile JSON → 全局 JSON）─────────────
# 解析顺序与 doctor / 启动播报 / 审计脚本**共用** ``shepherd.feishu_credentials``
# —— 此前本文件只认 JSON，而安装器只写 env 键名骨架 ⇒「环境里有凭据、网关仍崩在
# FileNotFoundError」。解析失败属**配置类错误**：打印可直接照做的人话后以 2 退出
# （unit 侧 ``RestartPreventExitStatus=2`` ⇒ 确定性错误不再进重启风暴），
# 且**绝不**抛 traceback（那不是给人看的东西）。
from shepherd.feishu_credentials import (  # noqa: E402
    CredentialError,
    resolve_feishu_credentials,
)

try:
    APP_ID, APP_SECRET = resolve_feishu_credentials(PROFILE, home=SHEPHERD_HOME)
except CredentialError as exc:
    print(f"[{PROFILE}] ⛔ {exc}", file=sys.stderr, flush=True)
    sys.exit(2)

from lark_oapi.core.const import FEISHU_DOMAIN
from lark_oapi.core.json import JSON as LarkJSON
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
    CallBackAction,
    CallBackCard,
)

# ── SDK 兼容层 · SDK compat layer ──────────────────────────────────
# 飞书「旧版交互卡片」按钮 value 以 JSON 字符串发送，回调时原样回传字符串；
# 但 lark_oapi 的 CallBackAction 模型把 value 声明为 Dict[str, Any]，
# 导致 SDK 反序列化阶段直接抛 UnmarshalException，on_card_action 永远不会被调用
# （客户端表现为「目标回调服务器超时」+ 200671）。
# 这里把 value 类型放宽为 Any，交由 _handle_card_action 兼容 dict/str 两种形态。
from typing import Any

CallBackAction._types["value"] = Any
from lark_oapi.ws import Client

from shepherd.gateway.adapter_base import (
    PROCESSING_FAILURE,
    InboundMessage,
    run_adapter_in_thread,
)
from shepherd.gateway.feishu_adapter import (
    FeishuAdapter,
    _build_mentions_map as _feishu_build_mentions_map,
    _extract_text_from_content as _feishu_extract_text,
)
from shepherd.gateway.core import (
    create_gateway,
    END_REASON_STORY_SWITCH,
)
from shepherd.gateway.status import StatusReporter
from shepherd.gateway.status import origin_is_agent
from shepherd.gateway.status import clear_turn_origin, note_turn_origin, route_tool_lines_to
from shepherd.gateway.people_lookup import (
    decided_by_display,
    display_name as resolve_display_name,
)
from shepherd.gateway.commands import render_help as _render_help
from shepherd.gateway.status import set_framework_event_sink
from shepherd.gateway.status import set_story_card_sink
from shepherd.gateway.status import notify_tool_group_break, set_tool_group_break_sink
from shepherd.gateway import feishu_cot
from shepherd.memory_backend import ImprintBackend
from shepherd.context.builder import ContextBuilder
from shepherd.context.injection_config import resolve_injection_limits
from shepherd.context.window import (
    compression_policy,
    declared_config_paths,
    resolve_context_window,
)
from shepherd.gateway.tool_use_enforcer import ToolUseEnforcer

from shepherd.memory.gate import MemoryGate
from shepherd.memory.capacity import CapacityManager
from shepherd.memory.knock import render_knock_message as _render_knock_message
from shepherd.gateway.knock_poller import run_knock_poller as _run_knock_poller
from shepherd.gateway.wake_subscription_poller import (
    default_wake_db_path as _default_wake_db_path,
    render_wake_message as _render_wake_message,
    resolve_host_uid as _resolve_wake_host_uid,
    run_wake_subscription_poller as _run_wake_subscription_poller,
)
from shepherd.gateway.review_agent import create_review_agent
from shepherd.gateway.imprint_async import (
    ImprintDispatcher,
    drain_imprint_jobs,
    imprint_config,
)
from shepherd.learning.skill_candidates import SkillCandidateQueue
from shepherd.core.llm import LLM
from shepherd.config_loader import load_profile_config, load_profile_config_with_origin

# ── Create LLM callable for MemoryGate ─────────
# 带 origin 载入：压缩策略要判「enabled:false 与调参键并存」这种**意图冲突**，
# 而「哪些键是人写过的」只在来源链里（合并后的值分不出 L0 默认与 L3 声明）。
_profile_config, _profile_origins = load_profile_config_with_origin(PROFILE)
_llm = LLM.from_merged_config(_profile_config, PROFILE)

# 刻印 / 复盘抽取可指向**更便宜的小模型**：抽取是结构化任务
# （``predicate | object | category | confidence``），不需要强模型。
# 缺省（空串）= 不指定 ⇒ 与主模型同源（**默认行为保持现状**，不强制切换）。
#   部署配置：``memory.imprint.model: "<model-name>"``
_imprint_settings = imprint_config(_profile_config)
_gate_model = _imprint_settings["model"]

async def _gate_llm(messages, system=None, tools=None):
    """Thin async wrapper around LLM.chat for MemoryGate + ReviewAgent."""
    if _gate_model:
        return await _llm.chat(messages, system=system, tools=tools, model=_gate_model)
    return await _llm.chat(messages, system=system, tools=tools)

# ── Activity tracker: prevents heartbeat when tools are actively running ──
_last_activity = time.time()

# ── Session-Story binding ──
# 绑定关系双写：内存 map = 热路径焦点缓存；runtime.db story_session_bindings =
# 持久化（docs/design/session-and-memory.md）——gateway 重启后 _restore_story_bindings()
# 从 DB 恢复焦点，story 多对话可查证。
# Bindings are written twice: the in-memory map is the hot focus cache, and the
# runtime.db story_session_bindings table is the durable copy (survives restart).
_session_story_map: dict[str, str] = {}  # {"chat_id:user_id": story_id}
_current_bind_context: dict[str, str] = {"chat_id": "", "user_id": ""}

# 双读期：uid → 渠道旧键（飞书 open_id）。历史焦点按 open_id 存在上面的 map 里，
# 新消息用 uid 查 ⇒ 命中不到时按旧键再查一次（读旧、写新，设计 §八）。
_identity_open_ids: dict[str, str] = {}


def _session_manager():
    """Return the active SessionManager (global gateway set at import time).

    ``None`` when not yet created — callers then keep map-only semantics
    (used by AST-extracted tests and pre-gateway code paths).
    """
    gw = globals().get("gateway")
    if gw is not None and getattr(gw, "session_manager", None) is not None:
        return gw.session_manager
    return None


def _bind_session_story(chat_id: str, user_id: str, story_id: str) -> None:
    """Bind session to Story (hot map + persistent row).

    Story switch A→B (a *different* story is already bound) seals the current
    session with ``story_switch`` first — the next created session opens a new
    root lineage (). Mentioning another story does NOT trigger this;
    only an actual bind action does.
    """
    key = f"{chat_id}:{user_id}"
    existing = _session_story_map.get(key)
    # 双读期：焦点可能还挂在旧键（open_id）下 —— 一并算作「本会话已有焦点」，
    # 否则 story 切换的封存语义（A→B）会漏掉。
    legacy_key = ""
    alias = _identity_open_ids.get(user_id)
    if existing is None and alias and alias != user_id:
        legacy_key = f"{chat_id}:{alias}"
        existing = _session_story_map.get(legacy_key)
    sm = _session_manager()
    # Capture the live session id *before* any switch seal (sealing pops the
    # cache, so the binding would otherwise lose its session reference).
    # 先取当前会话 ID 再封存——封存会清缓存，晚取就拿不到会话了。
    bind_session_id = sm.current_session_id(user_id, chat_id) if sm is not None else ""
    if existing and existing != story_id:
        # 焦点切换 A→B：封存旧会话（story_switch → 下次开新 root）+ 解绑旧绑定
        # Focus switch A→B: seal the old session (new root next time) + unbind A.
        if sm is not None:
            try:
                sm.end_session(user_id, chat_id, end_reason=END_REASON_STORY_SWITCH)
                sm.unbind_story(chat_id, user_id, story_id=existing)
            except Exception as e:
                print(f"[story-bind] switch A→B seal failed: {e}", flush=True)
    _session_story_map[key] = story_id
    if legacy_key:
        # 旧键上的焦点已由本次绑定取代 ⇒ 摘掉，避免双读命中旧 Story
        _session_story_map.pop(legacy_key, None)
    if sm is not None:
        try:
            sm.bind_story(
                story_id=story_id,
                session_id=bind_session_id,
                profile_id=globals().get("PROFILE", ""),
                user_id=user_id,
                chat_id=chat_id,
                scope="internal",
            )
        except Exception as e:
            print(f"[story-bind] persist failed: {e}", flush=True)


def _get_session_story(chat_id: str, user_id: str) -> str | None:
    """Get bound Story ID for session.

    双读期：``user_id`` 是 uid 时，历史焦点可能还挂在旧键（open_id）下 ——
    命中不到就按旧键再查一次（**读旧、写新**）。
    """
    key = f"{chat_id}:{user_id}"
    found = _session_story_map.get(key)
    if found is not None:
        return found
    alias = _identity_open_ids.get(user_id)
    if alias and alias != user_id:
        return _session_story_map.get(f"{chat_id}:{alias}")
    return None


def _unbind_session_story(chat_id: str, user_id: str) -> str | None:
    """Unbind session from Story. Returns old story_id.

    Active persistent rows are marked unbound (history preserved via
    unbound_at) so the binding remains queryable.
    """
    key = f"{chat_id}:{user_id}"
    old = _session_story_map.pop(key, None)
    alias = _identity_open_ids.get(user_id)
    if old is None and alias and alias != user_id:
        old = _session_story_map.pop(f"{chat_id}:{alias}", None)
    sm = _session_manager()
    if sm is not None:
        try:
            sm.unbind_story(chat_id, user_id, story_id=old)
        except Exception as e:
            print(f"[story-bind] unbind persist failed: {e}", flush=True)
    return old


def _restore_story_bindings() -> None:
    """Rebuild the hot focus map from persistent active bindings (startup).

    Called once after ``create_gateway()`` so a gateway restart does not lose
    which Story each conversation is focused on.
    """
    sm = _session_manager()
    if sm is None:
        return
    try:
        rows = sm.restore_active_bindings(scope="internal")
    except Exception as e:
        print(f"[story-bind] restore failed: {e}", flush=True)
        return
    restored = 0
    for row in rows:
        chat_id = row.get("chat_id") or ""
        user_id = row.get("user_id") or ""
        story_id = row.get("story_id") or ""
        if chat_id and user_id and story_id:
            _session_story_map[f"{chat_id}:{user_id}"] = story_id
            restored += 1
    if restored:
        print(f"[story-bind] restored {restored} active binding(s)", flush=True)


def _bind_fn_wrapper(story_id: str) -> None:
    """Closure for bind_story callback — reads _current_bind_context."""
    c = _current_bind_context
    _bind_session_story(c["chat_id"], c["user_id"], story_id)


def _unbind_fn_wrapper() -> str | None:
    """Closure for bind_story callback — reads _current_bind_context."""
    c = _current_bind_context
    return _unbind_session_story(c["chat_id"], c["user_id"])


def _build_story_context(story_id: str) -> str | None:
    """Build context injection text for a bound Story.

    docs/design/flow-engine.md：done ≠ archived —— done 焦点保持（可补充/复盘），
    archived 才真正终结话题。done 焦点注入标注而非返回 None（不再自动解绑）。

    🔎 来源与新鲜度标注（裁定：模型必须能区分「本会话新建的占位容器」与「历史在做的
    需求」）—— 否则它会把刚建出来的 Story 当旧需求随手归档（事故：建后 4 秒被归档）。
    Origin & freshness annotation: tells the model whether this Story is brand new in
    this session or an ongoing requirement carried over from before.
    """
    from shepherd.flow.db import get_issue, get_story_phases, ensure_schema, recent_progress_logs
    from shepherd.flow.project_context import resolve_context
    from shepherd.tools.issue_archive import FRESHNESS_MINUTES, story_age_minutes
    ensure_schema()
    try:
        story = get_issue(story_id)
    except Exception:
        return None
    if story is None:
        return None

    # ── 来源与新鲜度（来源 = 创建归属；新鲜度 = 创建时间窗口）──
    _creator = (getattr(story, "created_by_incarnation", "") or "").strip()
    if _creator == "human":
        _origin = "人类创建"
    elif _creator == "timer":
        _origin = "定时创建"
    elif _creator:
        _origin = f"具现创建（{_creator}）"
    else:
        _origin = "创建者未登记"
    _age_min = story_age_minutes(getattr(story, "created_at", "") or "")
    if _age_min is None:
        _freshness = "创建时间未知"
    elif _age_min < FRESHNESS_MINUTES:
        _freshness = f"本会话新建（创建于 {int(_age_min)} 分钟前）"
    else:
        _freshness = f"历史 Story（创建于 {int(_age_min)} 分钟前）"
    try:
        _zero_progress = not recent_progress_logs(story_id, limit=1)
    except Exception:
        _zero_progress = False
    _origin_line = (
        f"· 来源与新鲜度：{_origin} ／ {_freshness}"
        f" ／ {'尚无任何进展记录' if _zero_progress else '已有进展记录'}\n"
    )

    # ── 项目身份（#318）：「我在哪个项目」—— 每回合一次性注入，不新增工具调用 ──
    # 数据来源 = 既有项目上下文解析（与故事单工具同一个入口）；解析失败 ⇒ 如实说
    # 未绑定，不阻断注入（降级口径与 project_context 一致）。
    _project_line = "· 项目：无绑定项目（未绑定 Project）\n"
    try:
        _proj_ctx = resolve_context(story_id)
    except Exception:
        _proj_ctx = None
    if _proj_ctx is not None:
        _proj = _proj_ctx.project
        _proj_key = (getattr(_proj, "project_key", "") or "").strip()
        _proj_name = (getattr(_proj, "name", "") or "").strip()
        _proj_label = " · ".join(x for x in (_proj_key, _proj_name) if x) or "未命名项目"
        _proj_details = []
        if getattr(_proj, "id", ""):
            _proj_details.append(f"project_id={_proj.id}")
        _proj_primary = _proj_ctx.primary
        if _proj_primary:
            _proj_details.append(f"主路径: {_proj_primary}")
        _project_line = f"· 项目：{_proj_label}"
        if _proj_details:
            _project_line += f"（{' ／ '.join(_proj_details)}）"
        _project_line += "\n"

    # ── resolved 焦点：执行完成、等待验收（036 上线前补口）──
    # 「执行完成」不等于「done」：resolved 是 Flow 的收口，done 要等人类验收。
    if story.status == "resolved":
        return (
            f"【📋 当前需求单 — 执行完成 (resolved) · 等待验收】\n"
            f"story_id: {story_id}\n"
            f"状态: {story.status}\n"
            f"{_project_line}"
            f"{_origin_line}\n"
            f"## 可执行操作\n"
            f"- 补充/复盘/微调：直接对话即可（焦点保持，上下文完整）\n"
            f"- 开始新任务：先 story_archive(story_id='{story_id}') 归档当前 Story"
            f"（解绑焦点），再 story(action='create') 创建新 Story 并 story(action='bind')\n"
            f"- 回顾详情: story(action='view', story_id='{story_id}') 或 /continue {story_id}\n"
        )

    # ── done 焦点（历史值）：状态标注 + 引导（焦点保持，可复盘/补充或归档开新）──
    if story.status == "done":
        return (
            f"【📋 当前需求单 — 已完成 (done · 历史值)】\n"
            f"story_id: {story_id}\n"
            f"状态: {story.status}\n"
            f"{_project_line}"
            f"{_origin_line}\n"
            f"## 可执行操作\n"
            f"- 继续补充/复盘/微调：直接对话即可（焦点保持，上下文完整）\n"
            f"- 开始新任务：先 story_archive(story_id='{story_id}') 归档当前 Story"
            f"（解绑焦点），再 story(action='create') 创建新 Story 并 story(action='bind')\n"
            f"- 回顾详情: story(action='view', story_id='{story_id}') 或 /continue {story_id}\n"
        )

    # ── archived 焦点（防御：归档时应已解绑，此处兜底标注）──
    if story.status == "archived":
        return (
            f"【📋 当前需求单 — 已归档 (archived)】\n"
            f"story_id: {story_id}\n"
            f"状态: {story.status}\n"
            f"{_project_line}"
            f"{_origin_line}\n"
            f"## 可执行操作\n"
            f"- 继续此话题：/continue {story_id} 重新打开（有主 Flow ⇒ 进行中；无主 Flow ⇒ 待办，先绑主 Flow）\n"
            f"- 开始新任务：story(action='create') 创建新 Story 并 story(action='bind')\n"
        )

    try:
        phases = get_story_phases(story_id)
    except Exception:
        phases = []
    phase_lines = "\n".join(
        f"  {p.sequence}. [{p.status}] {p.title}" for p in phases
    )
    return (
        f"【📋 当前需求单 — 继续执行】\n"
        f"story_id: {story_id}\n"
        f"状态: {story.status}\n"
        f"{_project_line}"
        f"{_origin_line}\n"
        f"## 阶段进度\n{phase_lines}\n\n"
        f"## 操作\n"
        f"- 当前 Phase: 找到第一个 status != 'done' 的阶段继续执行\n"
        f"- 完成任务 → story_flow(action='progress', story_id='{story_id}', ...)\n"
        f"- 阶段完成 → story_flow(action='advance', story_id='{story_id}')\n"
        f"- 全部完成 → story_flow(action='complete', story_id='{story_id}')\n"
        f"- 解绑需求单: /new\n"
    )


def _unfinished_archive_note(story_id: str, story, t) -> str:
    """人类 ``/archive`` 的「未完成」提示 · Unfinished note for human-driven archives.

    人类显式命令**天然显式** ⇒ 放行（不拦、不要求授权）；但归档一条**未完成**的
    Story 时要把事实说清楚：归档已执行 + 怎么撤销。零进展（无进度日志）单独标出。
    """
    from shepherd.flow.db import recent_progress_logs
    try:
        status = (getattr(story, "status", "") or "").strip()
        if status not in ("open", "assigned", "in_progress", "reopen"):
            return ""
        zero_progress = not recent_progress_logs(story_id, limit=1)
    except Exception:
        return ""
    note = "\n" + t("commands.archive_unfinished_note_unfinished",
                    status=status, id=story_id)
    if zero_progress:
        note += "\n" + t("commands.archive_unfinished_note_zero_progress")
    return note


def _archive_blocked_note(result, t) -> str:
    """门禁拦下的人类可读正文（含「怎么显式覆盖」）· Gate-blocked reply text.

    只说三件事：拦下了、哪些项没过、人类怎么显式覆盖 —— 不劝、不解释策略。
    """
    title = getattr(result, "story_title", "") or ""
    story_id = getattr(result, "story_id", "") or ""
    lines = [t("commands.archive_gate_blocked", title=title, id=story_id)]
    codes = ", ".join(getattr(result, "blocker_codes", ()) or ())
    if codes:
        lines.append(t("commands.archive_gate_blockers", codes=codes))
    for blocker in list(getattr(result, "blockers", ()) or ())[:5]:
        for item in list(getattr(blocker, "items", ()) or ())[:3]:
            lines.append(f"· {item}")
    lines.append(t("commands.archive_gate_override_hint", id=story_id))
    return "\n".join(lines)


def _archive_override_note(result, t) -> str:
    """人类覆盖归档的附注（原因永久留痕）· Override note (reason is permanent)."""
    reason = getattr(result, "override_reason", "") or ""
    if not reason:
        return ""
    return "\n" + t("commands.archive_override_note", reason=reason)

# ── 消息视觉分层：kind ⇒ 形态（设计 design-message-visual-tiers-v1.0）──
from shepherd.gateway.delivery import (  # noqa: E402
    DeliveryEngine,
    KIND_FRAMEWORK_EVENT,
    KIND_TOOL_PROGRESS,
    KIND_RESPONSE,
)
# ── 非本体消息卡片化（设计 §L2.9）· Non-self message cards ──
# 来源判定（谁发的）与开关读取在这里用；卡片**形态**仍由投递层决定。
from shepherd.gateway import non_self_card  # noqa: E402
# ── 卡片发送留痕 · Card-send trace ──
# 「但凡卡片发送也留痕」：本文件的卡片出站点只声明**类型事实**（汇报卡片），
# 留痕由投递层 / 通道层统一打（一行一张，见 card_trace）。
from shepherd.gateway import card_trace  # noqa: E402
# ── 群聊止血：准入判据 + 群聊登记 / 话题锚点（设计见两模块 docstring）──
from shepherd.gateway import card_topic  # noqa: E402
from shepherd.gateway import chat_policy  # noqa: E402
from shepherd.gateway import group_admission  # noqa: E402
from shepherd.gateway import group_topic  # noqa: E402
from shepherd.gateway import story_card  # noqa: E402
from shepherd.gateway import topic_lanes  # noqa: E402
# ── 排队可见性：排队中挂 OneSecond（2.5s 防闪烁），开跑前摘掉 ──
from shepherd.gateway import queue_ack  # noqa: E402
# ── 群话题上下文：入 lane 前回填话题历史 + 缺口标注（docs/design/topic-sync.md）──
# 名字在 `_run_group_item` 里经 globals().get(...) 取（未接线的命名空间要能跳过），
# 静态看是「导入未用」⇒ F401 显式豁免。
from shepherd.gateway import group_context  # noqa: E402,F401

# ── 行为开关（群聊 / 私聊）：启动解析一次，运行期只读 ──────────────────
# 单一解析器 = `chat_policy`：本文件与各模块都不散读 YAML / env（两个真相 = 改了不生效）。
chat_policy.configure_from_profile(_profile_config)
# ── 未实现的平台事件静默（F7 · 设计附录 §三）· Silent platform events ──
# 只对**配置清单里显式声明**的事件类型生效；清单外的照旧 ERROR（不掩盖真问题）。
from shepherd.gateway import silent_events  # noqa: E402

# ── Wire components ────────────────────────────
adapter = FeishuAdapter(app_id=APP_ID, app_secret=APP_SECRET)

# ── 出站投递统一入口 · Single outbound delivery entry ──────────────────────
# 设计：design-message-visual-tiers-v1.0 §四 —— **所有出站消息经由投递层**，
# 形态由 ``kind`` 决定（框架事件 post+md ／ 工具进度 text ／ 回复按内容自动），
# **调用方不自己选 msg_type**。
# 🔴 本文件里**不得**再出现 ``*.send_message(...)`` 直调（源码级 AST 断言见
# tests/test_message_visual_tiers.py）；唯一出站路径就是下面两个函数：
#   ``_deliver_out``       同步调用方（内部 _run_async，不阻塞调用线程）
#   ``_deliver_out_async`` 已在事件循环里的调用方（Flute 回包等）
# 收口的意义：渲染选择 / 降级 / 审计 / Outbound Guard **不再被绕过**。
# 唯一已知例外：``_send_home_channel_text``（关停通知，进程退出期的裸 HTTP，
# 不走适配器 —— 见该函数注释）。
_DELIVERY_AUDIT: Any = None


def _delivery_audit(kind: str, target: str, text: str) -> None:
    """出站 ``kind`` 落 audit（懒建审计器，失败静默）· Audit sink for outbound tiers.

    只有**框架事件**（系统决策）进审计 —— 工具进度/回复是过程噪音，不进。
    对齐 ``_interrupt_audit`` 的懒建模式：正常路径零 DB 开销。
    """
    if kind != KIND_FRAMEWORK_EVENT:
        return
    global _DELIVERY_AUDIT
    if _DELIVERY_AUDIT is None:
        try:
            from shepherd.security.audit import create_audit_logger

            _DELIVERY_AUDIT = create_audit_logger()
        except Exception as exc:
            print(f"[delivery] ⚠️ audit init failed: {exc}", flush=True)
            return
    try:
        _DELIVERY_AUDIT.log_decision(
            session_id=target or "gateway:delivery",
            decision_type="delivery_kind",
            summary=f"kind={kind} · target={target} · chars={len(text or '')}",
            context_snapshot=(text or "")[:500],
        )
    except Exception as exc:
        print(f"[delivery] ⚠️ audit log failed: {exc}", flush=True)


#: 投递引擎（同一入口：形态判定 + 分段 + 重试）· Shared DeliveryEngine.
_DELIVERY_ENGINE = DeliveryEngine(audit_fn=_delivery_audit)

#: 「未传适配器」哨兵（区分「没传」与「显式传 None」）
_ADAPTER_UNSET = object()


def _deliver_out(
    chat_id: str,
    text: str,
    *,
    kind: str = KIND_RESPONSE,
    adapter: Any = _ADAPTER_UNSET,
    sender: Any = None,
    source: Any = None,
    title: str = "",
    card_kind: str = "",
) -> None:
    """**所有出站消息的唯一入口**（与 Agent 回复同一投递层）· Sole outbound path.

    - ``kind``：``framework_event`` / ``tool_progress`` / ``response``
      —— **形态由投递层决定**，调用方不自己选 ``msg_type``。
    - ``adapter`` 省略 ⇒ 走模块级 ``adapter``（飞书）；Flute 等平台显式传入。
    - ``sender``：**出站身份**（``{本体名}·{N}号``）—— 省略（``None``）⇒ 由投递层
      取「当前身份」（唤醒段内的出站消息）；唤醒段**之后**才投的那条要显式传入。
      调用方**只传事实，不加前缀**（前缀只在投递层加一次）。
    - ``source``：**谁发的**（``self`` / ``avatar`` / ``system`` / ``other_agent``）
      —— 省略 ⇒ 由投递层按署名推断（有号 = 分身；无号 = 本体）⇒ **本体消息不变**。
      非本体 + 开关开 ⇒ 投递层把它升为**卡片**（设计 §L2.9 ①）。
    - ``title``：卡片标题（「邮件投递」要**有标题**；非卡片形态不使用）。
    - ``card_kind``：卡片**类型事实**（``report`` …；**只进留痕**，不改形态）。
    - 异步派发（不阻塞调用线程），失败只打印不抛出：与历史
      ``_run_async(adapter.send_message(...))`` 直调语义逐字一致。
    """
    if not chat_id or not text:
        return
    # ── 群聊不输出工具信息（群聊止血）─────────────────────────────────
    # 群里只留「结论」：工具进度 / 心跳 / 排队回执这类过程信息一律静默
    # （不发消息、不记台账）。判据在 group_topic 的**群聊登记表**里
    # （`on_msg` 入队前登记），不从 chat_id 前缀猜。
    # 私聊 / 未登记会话 ⇒ 逐字保持接线前行为。
    if kind == KIND_TOOL_PROGRESS:
        from shepherd.gateway import chat_policy as _chat_policy
        from shepherd.gateway import group_topic as _group_topic

        _ctype = "group" if _group_topic.is_group_chat(chat_id) else "dm"
        if not _chat_policy.for_chat(_ctype, chat_id).show_tool_progress:
            print(
                f"[delivery] 🔇 本对话不输出工具信息（kind={kind} chat={chat_id}）",
                flush=True,
            )
            return
    via = globals()["adapter"] if adapter is _ADAPTER_UNSET else adapter
    try:
        _run_async(_DELIVERY_ENGINE.deliver(
            via, chat_id, text, kind=kind, sender=sender, source=source, title=title,
            card_kind=card_kind,
        ))
    except Exception as exc:
        print(f"[delivery] ⚠️ outbound failed (kind={kind}, chat={chat_id}): {exc}", flush=True)


async def _deliver_out_async(
    chat_id: str,
    text: str,
    *,
    kind: str = KIND_RESPONSE,
    adapter: Any = _ADAPTER_UNSET,
    sender: Any = None,
    source: Any = None,
    title: str = "",
    card_kind: str = "",
    platform_payload: Any = None,
) -> list:
    """异步版投递入口（调用方已在事件循环里，如 Flute SSE 回包）· Async variant.

    ``sender`` 语义同 :func:`_deliver_out`（牧笛回包就是「唤醒段之后才投的那条」，
    身份由调用方从成果里带过来 —— 见 ``core._run_processing_pipeline``）。
    ``source`` / ``title`` / ``card_kind`` 亦同（非本体消息卡片化 · 设计 §L2.9）。
    ``platform_payload`` = **平台协议事实**（牧笛**收尾声明**路径：类型 / 幂等键 /
    会话）—— 只透传给接受它的适配器。
    """
    if not chat_id or not text:
        return []
    # 群聊不输出工具信息（与同步版同一判据；见 ``_deliver_out`` 注释）
    if kind == KIND_TOOL_PROGRESS:
        from shepherd.gateway import chat_policy as _chat_policy
        from shepherd.gateway import group_topic as _group_topic

        _ctype = "group" if _group_topic.is_group_chat(chat_id) else "dm"
        if not _chat_policy.for_chat(_ctype, chat_id).show_tool_progress:
            print(
                f"[delivery] 🔇 本对话不输出工具信息（kind={kind} chat={chat_id}）",
                flush=True,
            )
            return []
    via = globals()["adapter"] if adapter is _ADAPTER_UNSET else adapter
    return await _DELIVERY_ENGINE.deliver(
        via, chat_id, text, kind=kind, sender=sender, source=source, title=title,
        card_kind=card_kind, platform_payload=platform_payload,
    )


# ── 非本体消息卡片化 · 呈现层的两个出口（设计 §L2.9）──────────────────────
# 出口**注入**给 ``report_card``（与 ``set_framework_event_sink`` / ``set_send_
# message_delivery_sink`` 同一形态）：呈现层不直连 adapter，也不自己选形态 ——
# 它只回答「什么时候发、发哪一条、锚点绑给谁」。摘除 = 注入 ``None``。

def _deliver_report_card(
    text: str,
    *,
    chat_id: str,
    source: Any,
    sender: str = "",
    title: str = "",
) -> str:
    """分身回报卡片出站（**同一**投递层：形态仍由它决定）· Report-card egress.

    - ``source`` 是**事实**（``avatar`` / ``system`` / ``other_agent``）⇒
      投递层据此升级形态为卡片；本体（``self``）**不进这张门**。
    - ``sender`` = 署名（``本体名·N号``）⇒ 卡片「来源」一行与身份前缀同源。
    - 卡片**类型事实** = ``report``（本函数就是汇报卡片的出站门）⇒ **只进留痕**
      （``[card] report …`` 一行里与「一般非本体消息卡片」可分辨），不改形态、
      不改 ``_DELIVER`` 注入契约（呈现层照旧只传四个事实）。

    Returns:
        卡片的 ``message_id``（``""`` = 没拿到 ⇒ 调用方**不**置话题锚点，
        本体的回复照旧落主线 —— 接线前形态，绝不悬空）。
    """
    results = _run_async(_deliver_out_async(
        chat_id, text, kind=KIND_FRAMEWORK_EVENT,
        source=source, sender=sender, title=title,
        card_kind=card_trace.KIND_REPORT,
    ))
    for result in results or []:
        if getattr(result, "success", False) and getattr(result, "message_id", ""):
            return str(result.message_id)
    return ""


# ── 需求生命周期卡片（创建 / 归档 / 恢复）· Story lifecycle cards ────────────
# 依据：生命周期通知改卡片（内部已归档）：文本框架事件 ⇒ **卡片 1.0**，并落回
# **同一话题**。卡片 JSON / 富形态名由飞书适配器决定（上层只给 RichForm 意图）；
# 本函数只管三件事：**落点**（话题锚点）、**出口**（适配器的富形态入口）、
# **失败留痕**（返回 False ⇒ 调用方回落既有文本，消息绝不丢）。

def _story_card_anchor(chat_id: str) -> str:
    """生命周期卡片该落在哪个话题 · Topic anchor for a story card.

    与状态层 ``FeishuStatusReporter._topic_anchor`` 同一判据（两个锚点语义不同）:

    - ``card_topic``：本轮挂在某张卡片的话题下（进程级，带 chat 校验）
    - ``group_topic``：群聊入站消息所在话题（ContextVar，随本轮上下文传播）

    都没有 ⇒ 空串 ⇒ 普通发送（私聊 / 群大厅主线，与改造前文本通知一致）。
    """
    card = card_topic.current()
    if card:
        card_chat = card_topic.chat_id()
        if not card_chat or card_chat == chat_id:
            return card
    # 批量通知（如阶段推进）可能发往多个会话：只有**当前回合**的会话才拿得到
    # ContextVar 里的群话题锚点；别的会话不能借用（会把卡片挂进错误话题）。
    try:
        if chat_id != reporter._current_chat_id():
            return ""
    except Exception:
        pass
    return group_topic.current_anchor()


def _deliver_story_card(
    chat_id: str,
    form: Any,
    *,
    event: str = "",
    story_id: str = "",
    anchor: str = "",
) -> bool:
    """需求生命周期卡片出站 · Story lifecycle card egress.

    Args:
        chat_id: 目标会话。
        form: **意图**（``gateway.story_card`` 产出的 ``RichForm``）。
        event: 事件名（``created`` / ``archived`` / ``restored`` / ``done`` 等，只进日志与去重）。
        story_id: 需求编号（去重键的一部分）。
        anchor: 话题锚点；空 ⇒ 按 :func:`_story_card_anchor` 现取。

    Returns:
        ``True`` —— 卡片已发出（或同一事件在去重窗口内**已发过** ⇒ 不重复打扰）；
        ``False`` —— 没发出去（没有富形态入口 / 发送失败）⇒ **调用方必须**回落
        既有文本事件（``_deliver_out(..., kind=KIND_FRAMEWORK_EVENT)``）。

    去重：``story_card.claim``（进程内 LRU，键 ``chat + story + event``，5 分钟）。
    自动创建与工具创建可能同时触发 —— 没有这道闸就会双发（设计 §5.5）。
    """
    if not chat_id or form is None:
        return False
    if not story_card.claim(chat_id, story_id, event):
        print(
            f"[story-card] dup skipped story={story_id} event={event}",
            flush=True,
        )
        return True
    # 富形态入口**按名字取**：本文件的 AST 守卫要求 ``send_rich`` 的**属性引用**
    # 只出现在审批适配器接线上（「上层只持有意图」），这里只按名字取一次入口。
    def _release_failed_claim() -> None:
        """卡片没发出去 ⇒ 释放占位，允许同一事件重试（否则 5 分钟静默丢失）。"""
        try:
            story_card.release(chat_id, story_id, event)
        except Exception:  # noqa: BLE001 - 释放失败不应该反过来拖垮投递
            pass

    send_rich = getattr(adapter, "send_rich", None)
    if send_rich is None:
        print(
            f"[story-card] fallback reason=no rich entry story={story_id} event={event}",
            flush=True,
        )
        _release_failed_claim()
        return False
    reply_to = anchor or _story_card_anchor(chat_id)
    try:
        result = _run_async(
            send_rich(chat_id, form, reply_to=reply_to, reply_in_thread=True)
        )
    except Exception as exc:  # noqa: BLE001 - 卡片失败不得拖垮网关（回落文本）
        print(
            f"[story-card] fallback reason={type(exc).__name__}: {exc} "
            f"story={story_id} event={event}",
            flush=True,
        )
        _release_failed_claim()
        return False
    if not getattr(result, "success", False):
        print(
            f"[story-card] fallback reason=send failed story={story_id} event={event}",
            flush=True,
        )
        _release_failed_claim()
        return False
    print(
        f"[story-card] ok story={story_id} event={event} "
        f"topic={'yes' if reply_to else 'no'}",
        flush=True,
    )
    # 卡片是**独立消息** ⇒ 封一次工具组，后续工具行才不会粘在旧组上（设计 §5.3）
    try:
        reporter.break_tool_group(kind="story_card", target=chat_id)
    except Exception:  # noqa: BLE001 - 分组是体验增强，绝不拖垮投递
        pass
    return True


def _human_turn_pending() -> bool:
    """「人类与本体的一轮对话**还没跑完**」· Is a human turn still in flight?

    判据（③ 汇报排队的依据）:

      - **忙**：串行 worker 正在处理一条人类消息（``_begin_task_state`` 置位）
      - **队列非空**：还有人类消息在等 —— 也要算：一条刚到的消息还没开工时
        worker 是空闲的，但那**仍然**是「一轮对话在进行中」，
        报表不该插到它前面（「不得插队打断人类那一轮」）。

    判不出来 ⇒ ``False``（不等；按到达处理 —— 宁可早一点，也不卡住不出现）。
    """
    try:
        if _MSG_QUEUE.qsize() > 0:
            return True
    except Exception:  # noqa: BLE001 - 队列探测失败 ⇒ 只看忙碌标记
        pass
    return _is_busy()



# ── 框架事件投递点注入 · Inject the framework-event sink ──────────────────
# 模型主动调用的**持久化工具**（story / story_flow / story_archive / story_delete
# 的持久变更动作 —— 判据是**结果字段**，见 status._PERSISTENT_CHANGE_SIGNALS）
# 由状态层（shepherd.gateway.status）判定为框架
# 事件后，**经本投递层出站**（kind=framework_event ⇒ post+md）——不直调 adapter，
# 与 `_notify_*` 系列同一条路径（设计 design-message-visual-tiers-v1.0 §四）。
# ⚠️ 事故：`🗂️ 需求: 归档 story-b483744f` 曾以工具进度灰字呈现（来源②漏网）。
set_framework_event_sink(
    lambda chat_id, text: _deliver_out(chat_id, text, kind=KIND_FRAMEWORK_EVENT)
)

# ── 需求生命周期卡片出口 · Story-card sink ────────────────────────────────
# 「创建 / 归档 / 恢复」三条通知升级为**卡片 1.0**（设计 design-需求生命周期
# 通知改卡片-v0.2）。状态层只构造**意图**（RichForm），出站与落点在这里决定；
# 卡片发不出去 ⇒ ``_deliver_story_card`` 返回 False ⇒ 状态层回落**既有文本事件**
# （同一条 ``framework_event`` 通路）—— 消息绝不丢。
set_story_card_sink(
    lambda chat_id, form, *, event="", story_id="": _deliver_story_card(
        chat_id, form, event=event, story_id=story_id
    )
)

# ── 工具飞书出站 ⇒ 同一条投递层出口 · Route the tool's Feishu egress here ──
# docs/design/gateway.md §8.1 ①：``tools/send_message.py`` 对 ``feishu:`` 目标曾**裸调**
# ``shepherd.feishu.send_message`` ⇒ **绕过**投递层 ⇒ 同一次来回收到的两条
# 消息形态不一（工具直发那条**无署名** ＋ **不进 ``system_message_log``**，
# 连带破坏「人类引用系统消息 ⇒ 打标」的一致性）。
# 接线：工具的飞书出站 = ``_deliver_out_async``（**同一** ``DeliveryEngine``、
# 同一形态判定、同一身份前缀、同一登记表、同一回落）—— 对外语义**不变**
# （还是发到同一目标），只是补上署名与登记。
# 🔴 唯一出站路径纪律（本文件 AST 断言见 tests/test_message_visual_tiers.py）
#    同样适用于这里：本文件**不**直调 ``adapter.send_message``。
# 摘除 = 调用 ``set_send_message_delivery_sink(None)``（工具自动回到直发路径）。
from shepherd.tools.send_message import (
    set_delivery_sink as set_send_message_delivery_sink,
)

# ── 牧笛投递归属 · 收尾声明制（设计 docs/design/flute-adapter.md）───────────
# 网关是**回合边界**的持有者 ⇒ 收尾的**唯一写者**落在这里：模型经 declare_closure
# 声明，本文件在 `process()` 返回后把声明**投一次**（走同一投递层）。
from shepherd import flute_closure


async def _tool_feishu_delivery(chat_id: str, text: str):
    """工具出站（feishu 目标）· Tool egress — **同一条**投递层路径.

    与网关出口的区别只有一处：**调用方是工具**（模型主动发），因此形态按
    ``response`` 判（回复类，内容自动）—— 与网关把 Agent 回复交给投递层时
    用的是同一个 kind。``sender`` 不传 ⇒ 投递层取当前出站身份寄存器
    （唤醒段内的出站消息：**分身有号、本体无号**）。
    """
    return await _deliver_out_async(chat_id, text, kind=KIND_RESPONSE)


set_send_message_delivery_sink(_tool_feishu_delivery)

# Wire up story bind callbacks + locale (merged into the `story` tool)
from shepherd.tools.issue import (
    set_bind_callbacks,
    set_bind_context as story_set_bind_context,
    set_locale as story_set_locale,
)
from shepherd.tools.issue_delete import set_approval_deps, set_delete_context, set_locale
from shepherd.tools.issue_flow import (
    set_advance_callbacks as story_flow_set_advance_callbacks,
    set_resolve_callbacks as story_flow_set_resolve_callbacks,
    set_approval_context as story_flow_set_approval_context,
    set_approval_deps as story_flow_set_approval_deps,
    apply_acceptance_decision as story_flow_apply_acceptance_decision,
    request_acceptance_card as story_flow_request_acceptance_card,
)
# ➕ 会话风暴熔断告警出口（P0 · 设计 §L2.5 兜底）—— 熔断是**持久事实**（已落库），
#    告警是**推送动作**；出口不接 ⇒ 人类收不到（只记日志 = 可发现的缺失）。
from shepherd.gateway.storm_fuse import set_alert_sink as storm_fuse_set_alert_sink
from shepherd.tools.issue_archive import (
    set_archive_callbacks,
    set_approval_deps as story_archive_set_approval_deps,
    set_approval_context as story_archive_set_approval_context,
    set_bind_context as story_archive_set_bind_context,
    set_locale as story_archive_set_locale,
)
from shepherd.tools.todo_tool import set_locale as todo_set_locale
from shepherd.tools.cron_tool import (
    set_approval_deps as cron_set_approval_deps,
    set_cron_remove_context,
    set_locale as cron_set_locale,
)
from shepherd.tools.project_tool import (
    set_approval_deps as project_set_approval_deps,
    set_project_context,
)
# 群 → 项目绑定（bind_project）：chat_id / 发言人在每条消息前注入；白名单与
# 审批卡操作白名单同源（deployment.feishu.allowed_users），不另造开关。
from shepherd.gateway.tools.project_admin import (
    set_project_admin_allowlist,
    set_project_admin_context,
)
from shepherd.core.loop import set_locale as loop_set_locale
from shepherd.core.loop import STEER_MAX_CHARS as _STEER_MAX_CHARS
from shepherd.core.loop import set_progress_hook as _set_progress_hook
from shepherd.core.loop import INTERRUPT_FRESHNESS_SECONDS as _INTERRUPT_FRESHNESS_SECONDS
from shepherd.gateway.flow_enforcer import (
    FlowEnforcer,
    Action,
    build_flow_instruction,
    build_checklist_instruction,
)
from shepherd.skills.usage_tracker import UsageTracker
from shepherd.flow import db as flow_db
from shepherd.flow.business_line import (
    BusinessLineError,
    build_hit as build_business_line_hit,
    definition_digest as business_line_digest,
    load_all as load_business_lines,
    load_definition as load_business_line,
)
from shepherd.flow.business_line_events import record_hit as record_business_line_event
from shepherd.gateway.business_line_injector import (
    plan_injection as plan_business_line_injection,
)
set_bind_callbacks(_bind_fn_wrapper, _unbind_fn_wrapper)

# Wire up story_archive callbacks（复用同一会话绑定表 + 增加 getter）
def _get_story_wrapper() -> str | None:
    """Closure for story_archive getter — reads _current_bind_context."""
    c = _current_bind_context
    return _get_session_story(c["chat_id"], c["user_id"])

set_archive_callbacks(_bind_fn_wrapper, _unbind_fn_wrapper, _get_story_wrapper)

# resolve 成功 ⇒ 自动释放当前会话焦点（#305 根因修复）。
# 已交付（resolved）不再走 story_archive 释放焦点 —— 这一步必须由 resolve 自己完成，
# 且只解绑「当前会话焦点 == 该 Story」的那条绑定（不碰别人的焦点）。
story_flow_set_resolve_callbacks(_unbind_fn_wrapper, _get_story_wrapper)

# ── P-Tools · 项目上下文：「当前 Story」注入 ──
# 路径类工具（read_file / write_file / patch / search_files / terminal）要回答
# 「本次任务该在哪」，唯一入口是 shepherd.flow.project_context。Gateway 在这里把
# 「本会话焦点 Story」的取用方式注入进去（与 story / story_archive 同模式）——
# 工具层因此不必知道 chat_id/user_id 的映射，也不必自己拼 SQL。
from shepherd.flow.project_context import set_story_id_provider  # noqa: E402

set_story_id_provider(_get_story_wrapper)

# ── story_flow 推进状态通知 · advance/complete status notifications ──
# story_flow 的 advance 成功/拒绝 + complete 成功后框架层异步发飞书告知用户
# （不依赖 agent 自觉，参考 _notify_story_auto_created 模式）。
def _chat_ids_for_story(story_id: str) -> list[str]:
    """反向查找绑定了该 Story 的会话 chat_id（_session_story_map: chat_id:user_id → story_id）。

    未找到时回退当前消息上下文 _current_bind_context（防漏发）。
    """
    chat_ids: list[str] = []
    for key, sid in _session_story_map.items():
        if sid == story_id:
            chat_id = key.split(":", 1)[0]
            if chat_id and chat_id not in chat_ids:
                chat_ids.append(chat_id)
    if not chat_ids:
        c = _current_bind_context.get("chat_id", "")
        if c:
            chat_ids.append(c)
    return chat_ids


def _deliver_story_terminal(
    story_id: str,
    *,
    final_status: str,
    summary: str,
    detail: str = "",
    extra_targets: list[str] | None = None,
    form: Any = None,
    reply_to: str = "",
    reply_chat: str = "",
) -> bool:
    """Story 终态 → 统一交付入口 ``deliver()``（多目标：来源方 + 归属 + 绑定会话）。

    历史做法是在这里自己发消息；统一抽象后「任何终态都走 deliver」——
    只有一条路，才不会漏（见交付遗漏/行为漂移的六种混乱形态）。

    ``form``（可选）是生命周期卡片意图；传了就用它，不再用交付层的通用
    「终态交付 · Delivery」模板。``reply_to`` / ``reply_chat`` 让卡片落进话题。
    """
    try:
        from shepherd.flow import db as flow_db
        from shepherd.flow import delivery as hub

        story = flow_db.get_issue_opt(story_id)
        if story is None:
            return False
        d = hub.story_delivery(
            story,
            final_status=final_status,
            summary=summary,
            detail=detail,
            extra_targets=extra_targets or [],
            form=form,
            reply_to=reply_to,
            reply_chat=reply_chat,
        )
        _run_async(hub.deliver(d))
        return True
    except Exception as exc:
        print(f"[story-deliver] failed (story={story_id}): {exc}", flush=True)
        return False


def _next_phase_title(story_id: str, phase_num: int | str) -> str:
    """当前阶段之后的下一个阶段标题（没有 ⇒ 空串）· Next phase title."""
    try:
        from shepherd.flow import db as flow_db

        phases = flow_db.get_story_phases(story_id)
        current = int(phase_num or 0)
        for phase in phases:
            if int(getattr(phase, "sequence", 0) or 0) > current:
                return str(getattr(phase, "title", "") or "").strip()
    except Exception:
        pass
    return ""


def _send_story_advance_notify(story_id: str, kind: str, data: dict) -> None:
    """Story 推进状态变更通知 · Notify user on story phase/completion changes.

    - advanced          → 卡片「🚦 阶段已推进 / ✅ 阶段全部完成」
    - advance_rejected  → 卡片「⚠️ 阶段推进被拒」
    - completed         → **不发卡**（验收授权卡是唯一入口；无通道时由工具 hint 兜底）
    卡片是关键事件载体（用户裁定 2026-12-02）；发不出去 ⇒ 回落原文本框架事件。
    """
    try:
        story = flow_db.get_issue_opt(story_id)
        title = (story.title if story is not None else "") or story_id
        flow = (story.flow if story is not None else "") or ""
        operator = reporter.operator_name
        agent = getattr(reporter, "agent", "") or ""

        if kind == "completed":
            # 交付侧不再发「执行完成 / 等待验收」生命周期卡：
            # 验收授权卡是唯一弹卡入口（用户裁定 2026-12-02）。
            # 验收通道不可用时由工具结果里的 hint 让智能体用 `/验收` 兜底。
            return

        if kind == "advanced":
            all_done = bool(data.get("all_done"))
            phase_num = data.get("phase_num", "")
            phase_title = str(data.get("phase_title", "") or "")
            form = story_card.phase_advanced_form(
                title=title,
                story_id=story_id,
                flow=flow,
                phase_num=phase_num,
                phase_title=phase_title,
                next_phase="" if all_done else _next_phase_title(story_id, phase_num),
                all_done=all_done,
                operator=operator,
                locale=reporter.locales.lang,
                agent=agent,
            )
            event = "advanced:all_done" if all_done else f"advanced:{phase_num}"
            if all_done:
                msg = reporter.locales.t("story.advance_all_done", story_id=story_id)
            else:
                msg = reporter.locales.t(
                    "story.advanced",
                    story_id=story_id,
                    phase_num=phase_num,
                    phase_title=phase_title,
                )
        elif kind == "advance_rejected":
            reason = str(data.get("reason", "") or "")
            form = story_card.phase_rejected_form(
                title=title,
                story_id=story_id,
                flow=flow,
                reason=reason,
                operator=operator,
                locale=reporter.locales.lang,
                agent=agent,
            )
            event = "advance_rejected"
            msg = reporter.locales.t(
                "story.advance_rejected", story_id=story_id, reason=reason or "unknown"
            )
        else:
            print(f"[story-notify] unknown kind: {kind}", flush=True)
            return

        for chat_id in _chat_ids_for_story(story_id):
            if _deliver_story_card(chat_id, form, event=event, story_id=story_id):
                continue
            # 卡片没发出去 ⇒ 回落既有文本框架事件（post + md）
            _deliver_out(chat_id, msg, kind=KIND_FRAMEWORK_EVENT)
    except Exception as exc:
        print(f"[story-notify] failed (kind={kind}, story={story_id}): {exc}", flush=True)


story_flow_set_advance_callbacks(_send_story_advance_notify)


# ── 验收通过（done）后的完成提示 · Completion notice after acceptance ─────
# 与上面的推进通知**独立**：验收授权卡决策通过 ⇒ Issue 真的进入 ``done`` 时，
# 在人类会话里补一条**非审批**的完成提示（completed_form：验收通过 + 下一步
# 归档）。不打开新的 approval、不弹第二张验收授权卡、不自动归档；每个 Issue
# 只发一次（触发条件 = 这次确认真的改了状态）。
# 投递时机：**不在卡片回调线程里发** —— ``apply_acceptance_decision`` 只回传
# ``notify_done`` 信号，由后台执行路径 ``_resolve_approval_and_notify`` 在
# approval resolve 成功之后调用本函数（顺序 resolve → notice）。
def _completed_notify_chat_id(story_id: str, data: dict | None = None) -> str:
    """完成提示发往哪个会话 · Target chat for the completion notice.

    优先用验收卡所在会话（人类刚在那里点了「确认验收」）；拿不到时回退到
    绑定了该 Story 的会话（:func:`_chat_ids_for_story`）。都没有 ⇒ 空串（不发）。
    """
    chat_id = str((data or {}).get("chat_id") or "").strip()
    if chat_id:
        return chat_id
    chat_ids = _chat_ids_for_story(story_id)
    return chat_ids[0] if chat_ids else ""


def _send_story_completed_notify(story_id: str, data: dict | None = None) -> None:
    """验收通过（``done``）后的完成提示 · Completion notice after acceptance.

    **验收结果通知**（非审批）：用 :func:`story_card.completed_form`（验收通过 /
    下一步：归档以结束话题）。每 Issue 只发一次（只在 ``confirm_done`` 真的把
    Issue 推进到 ``done`` 时触发，另有 ``story_card`` 去重闸兜底）。
    卡片发不出去 ⇒ 回落框架事件文本（消息绝不丢），不发任何审批卡。
    """
    try:
        story = flow_db.get_issue_opt(story_id)
        if story is None:
            return
        title = (story.title or "") or story_id
        flow = (story.flow or "") or ""
        form = story_card.completed_form(
            title=title,
            story_id=story_id,
            flow=flow,
            operator=reporter.operator_name,
            locale=reporter.locales.lang,
            agent=getattr(reporter, "agent", "") or "",
        )
        chat_id = _completed_notify_chat_id(story_id, data)
        if not chat_id:
            print(
                f"[story-notify] completed notice skipped (no chat) story={story_id}",
                flush=True,
            )
            return
        if _deliver_story_card(
            chat_id, form, event=story_card.EVENT_DONE, story_id=story_id
        ):
            return
        _deliver_out(
            chat_id,
            reporter.locales.t("story.completed_notice", story_id=story_id),
            kind=KIND_FRAMEWORK_EVENT,
        )
    except Exception as exc:
        print(
            f"[story-notify] completed notice failed (story={story_id}): {exc}",
            flush=True,
        )


# ── 会话风暴熔断 · 告警出口（P0 · 设计 §L2.5 兜底）──────────────────────
# 「熔断」与「告警」是两件事：熔断是**持久事实**（storm_fuse 已落库），
# 告警是**推送动作** —— 出口接在这里，人类才真的收到一条消息
# （未接线时 storm_fuse 只记日志：**可发现的缺失**，不静默造假成功）。
# 落点复用接续汇报同一条链（allowed_users → home_channel 回落）：
#   熔断是**给人类看**的事，落点必须与「本体对人说话」的那个会话一致。
def _send_storm_alert(payload: dict) -> None:
    """把一次熔断告警投给人类 · Deliver one storm-fuse alert to the human."""
    try:
        text = str(payload.get("text") or "")
        if not text:
            # 出口拿到一条**没有正文**的告警 = 上层的形状漂了 ⇒ 说出来，别静默丢
            print(
                f"[storm] ⚠️ 告警载荷缺 text 字段 pair={payload.get('pair_key', '-')}",
                flush=True,
            )
            return
        chat_id, _session_user = _handoff_landing(
            _handoff_home_channel(), _handoff_human_user(), {"target": ""},
        )
        if not chat_id:
            # ⚠️ 无处可投 ⇒ **必须告警**（绝不静默）—— 与接续那条同一纪律
            print(
                f"[storm] ⚠️ 熔断告警无处可投 pair={payload.get('pair_key', '-')}"
                f"（未配 allowed_users / home_channel）",
                flush=True,
            )
            return
        # 框架事件：熔断 + 告警（系统决策，不是某条需求的回复）
        _deliver_out(chat_id, text, kind=KIND_FRAMEWORK_EVENT)
    except Exception as exc:  # noqa: BLE001 - 告警失败不改变熔断（熔断已落库）
        print(f"[storm] ⚠️ 告警投递失败（熔断仍然成立）: {exc}", flush=True)


storm_fuse_set_alert_sink(_send_storm_alert)

# ── 通用审批引擎 + 飞书适配器· Generic approval engine + Feishu adapter ──
# 引擎管状态机/持久化/等待；适配器管卡片渲染 + 回调翻译。
# 卡片事件分发：value 含 shepherd_action → 走引擎；否则走旧 Story 删除逻辑（旧卡兼容）。
from shepherd.approval.engine import ApprovalEngine, migrate_story_approvals
from shepherd.approval.adapters import FeishuApprovalAdapter

approval_engine = ApprovalEngine()
# locale 与 reporter 对齐（当前硬编码 zh）· aligned with reporter locale
# 🔴 审批卡走**通道协议**的富形态入口（``adapter.send_rich``）—— 审批层只表达
# **意图**（标题 / 正文 / 语义状态 / 按钮），**卡片由飞书适配器这边处理**
# （渲染 = ``gateway/feishu_card.py``，发送 = 飞书 API 的富形态）。
# 用户原则 2026-09-25：「我们所有的往飞书发的途径，必须是统一的……卡片形式也是
# 飞书适配器这边处理的，所以卡片本身应该由飞书适配器这边来处理。」
# ⇒ 不再有「审批适配器自建卡片 JSON + msg_type='interactive'」这条旁路
#   （原「已知例外」）；其他平台由各自的适配器决定形态（**不一定是卡片**）。
feishu_approval_adapter = FeishuApprovalAdapter(adapter.send_rich, locale="zh",
                                               reply_to_fn=lambda: group_topic.current_anchor())
# 幂等迁移：issue_approvals → approval_requests（action='story.delete'）
try:
    _migrated = migrate_story_approvals()
    if _migrated:
        print(f"[approval] migrated {_migrated} issue_approvals → approval_requests", flush=True)
except Exception as _mig_err:
    print(f"[approval] migration skipped: {_mig_err}", flush=True)

# Wire up story_delete 审批依赖（引擎 + 适配器）· Inject approval engine + adapter
set_approval_deps(approval_engine, feishu_approval_adapter)
# Wire up cron_tool 移除审批依赖（同一条链路）· Inject approval deps for cron remove
cron_set_approval_deps(approval_engine, feishu_approval_adapter)
# Wire up story_archive 归档闸门审批依赖（未完成 / 本会话新建的 Story 归档需授权）·
# Inject approval deps for the archive gate（同一条链路：无通道 ⇒ 工具内即时拒绝）
story_archive_set_approval_deps(approval_engine, feishu_approval_adapter)
# Wire up story_flow 完成验收授权（resolved → 人类确认 → done）
story_flow_set_approval_deps(approval_engine, feishu_approval_adapter)
# Wire up project_create 审批依赖（§13 裁定 2：智能体建项目需人类授权）·
# Inject approval deps for project creation（同一条链路：无通道 ⇒ 工具内即时拒绝）
project_set_approval_deps(approval_engine, feishu_approval_adapter)
# Wire up SelfGuard 审批依赖 · Inject SelfGuard approval deps (docs/security/self-guard.md)
from shepherd.security.self_guard import set_approval_deps as self_guard_set_approval_deps
self_guard_set_approval_deps(approval_engine, feishu_approval_adapter)

# ⚠️ 自我防护模式不再在这里注入 · Guard mode is NOT wired here anymore（v2.5）
# 「是否开发者」由 profile.yaml 顶层 developer_mode 显式开关决定（roles 层现读现取），
# 与流程命中、环境变量、运行时上下文一律无关 —— docs/security/developer-mode.md §2.2
# 旧的 SHEPHERD_FLOW_MODE 全局默认与逐消息 coding-flow 推断已废弃移除。

enforcer = FlowEnforcer()
_workspace_path = get_workspace_path(PROFILE)

RUNTIME_DB_PATH = get_runtime_db_path()

backend = ImprintBackend(db_path=get_memory_db_path())

# ── 共享记忆写入层接线 · Wire write_signal to the real backend (#15 item 1) ──
# 🔴 这里**必须**绑定：``tools/write_signal.py`` 的 backend 是模块级注入槽，
#    在本次修复之前 ``src/`` 内**零调用** ⇒ 生产路径永远返回
#    「Error: write_signal backend not initialized」，共享记忆层从未通电。
#    ``require_bound()`` 紧跟在绑定之后：将来谁删了上面这行，进程会在**启动时**
#    就炸（fail fast），而不是等模型第一次调用工具才暴露。
#    进程模型前提（为什么模块级全局够用）：飞书是每 profile 一进程；
#    网页是单 profile 一进程但进程内并发跑轮次，两轮读到的是同一个后端。
from shepherd.tools.write_signal import (  # noqa: E402 - 与上方装配段同层
    require_bound as _write_signal_require_bound,
    set_backend as _write_signal_set_backend,
)

_write_signal_set_backend(backend, PROFILE)
_write_signal_require_bound("gateway/run_feishu")

# ── Tool-Use Enforcement ──
_tool_use_enforcer = ToolUseEnforcer.from_profile_config(_profile_config)

# Read context config from profile —— 窗口是**模型属性**：显式声明 → 名单 → 族表 →
# 兜底 + 一次性告警（唯一算子在 context/window.py，设计 §2.3）。
_window = resolve_context_window(_profile_config)
_compression = compression_policy(
    _profile_config,
    window=_window,
    declared_paths=declared_config_paths(_profile_origins),
)

context_builder = ContextBuilder(
    backend=backend,
    db_path=get_memory_db_path(),
    skills_dir=get_skills_dir(),
    # L3 profile 专属 → L2 共享 → L1 builtin（L3 在前先扫优先 · L3 first）
    builtin_dirs=[
        os.path.join(get_profile_dir(PROFILE), "skills"),  # L3 profile 专属
        get_user_skills_dir(),                             # L2 共享
        get_builtin_skills_dir(),                          # L1 builtin
    ],
    compression=_compression,
    tool_use_enforcer=_tool_use_enforcer,
    injection_limits=resolve_injection_limits(_profile_config),
)
memory_gate = MemoryGate.from_profile_config(_gate_llm, backend, _profile_config)
capacity_manager = CapacityManager(backend)

# ── 刻印：异步派发器 ＋ 出口 B（技能候选队列）──────────────────────────
# 🔴 只做加法：两者缺省都开，也都能**单独关掉**（约束「可开关 · 可摘除」）——
#      memory:
#        imprint:
#          enabled: false            # 关掉异步化 ⇒ 回到同步等待的旧路径
#          skill_candidates: false   # 关掉出口 B；出口 A（事实记忆）逐字不变
#          model: "<cheap-model>"    # 抽取指向更便宜的小模型（缺省 = 主模型）
#    默认值单一真源 = config_loader.DEFAULT_CONFIG['memory']['imprint']。
# 出口 B **只产候选**：写候选队列，不建技能（生成仍走既有 SkillCreator ＋ 审批）。
imprint_dispatcher = ImprintDispatcher.from_profile_config(_profile_config)
skill_candidates = (
    SkillCandidateQueue(
        get_memory_db_path(),
        llm_callable=_gate_llm,
        min_sessions=_imprint_settings["min_sessions"],
        min_confidence=_imprint_settings["min_confidence"],
        max_candidates=_imprint_settings["max_candidates"],
    )
    if _imprint_settings["skill_candidates"]
    else None
)
print(
    f"[imprint] async={'on' if imprint_dispatcher.enabled else 'off'} "
    f"(grace={imprint_dispatcher.grace_seconds}s, "
    f"timeout={imprint_dispatcher.timeout_seconds:.0f}s) · "
    f"exit-B={'on' if skill_candidates else 'off'} · "
    f"extract-model={_gate_model or '(main)'} profile={PROFILE}",
    flush=True,
)
reporter = StatusReporter.create(platform="feishu", locale="zh", adapter=adapter)
# 显示模式的灰度口径 = **本 profile**（``gateway.feishu.tool_display.mode`` 支持
# 按本体覆盖）⇒ 把本体名交给报告器，由它去读开关（现读不缓存，改配置不用重启）。
reporter.agent = PROFILE
# story_delete 返回消息语言与 reporter 对齐 · align story_delete locale with reporter
set_locale(reporter.locales.lang)
# story_archive 返回消息语言与 reporter 对齐 · align story_archive locale with reporter
story_archive_set_locale(reporter.locales.lang)
# todo 工具输出语言与 reporter 对齐 · align todo tool locale with reporter
todo_set_locale(reporter.locales.lang)
# 末段提醒文案语言与 reporter 对齐 · align end-of-budget reminders with reporter
loop_set_locale(reporter.locales.lang)
# cron 工具返回消息语言与 reporter 对齐 · align cron tool locale with reporter
cron_set_locale(reporter.locales.lang)
# story 工具返回消息语言与 reporter 对齐 · align story tool locale with reporter
story_set_locale(reporter.locales.lang)

# ── Review Agent: fork review every N turns ──
# skill_manage 默认写入 L3（profile 专属技能目录），不污染 L1 开源仓库树。
# Skill creation targets L3 (profile-specific) by default — keeps repo tree clean.
_SKILLS_DIR = os.path.join(get_profile_dir(PROFILE), "skills")

def _backend_getter():
    """Return the current MemoryBackend (factory for Review Agent tools)."""
    return backend

def _skills_dir_getter():
    """Return the L3 profile-specific skills directory (default skill_manage target)."""
    return _SKILLS_DIR


def _review_hook_runner(profile_id: str, session_id: str):
    """ReviewAgent 也走内核 Hook：按它实际运行的 Profile 构造 runner。

    ReviewAgent 的 memory / skill_manage 调用同样是模型工具调用，不能绕过
    ``pre_tool_call`` / ``post_tool_call``。配置错误由 ``HookRunner`` 抛出，
    上层会跳过本轮审查（不静默绕过已声明的 Hook）。
    """
    from shepherd.core.hooks import HookRunner
    from shepherd.security.audit import create_audit_logger

    target = profile_id or PROFILE
    return HookRunner.from_profile_config(
        profile=target,
        config=load_profile_config(target),
        session_id=session_id,
        audit_logger=create_audit_logger(),
    )


review_agent = create_review_agent(
    llm_callable=_gate_llm,
    backend_getter=_backend_getter,
    skills_dir_getter=_skills_dir_getter,
    db_path=RUNTIME_DB_PATH,
    fallback_llm=_gate_llm,  # Fall back to current Agent's LLM
    hook_runner_factory=_review_hook_runner,
)

# Wrap reporter to track activity for heartbeat suppression
_orig_emit = reporter.emit
def _tracked_emit(level, message, **kwargs):
    global _last_activity
    _last_activity = time.time()
    return _orig_emit(level, message, **kwargs)
reporter.emit = _tracked_emit

# 工具活动时间戳 · Tool-activity stamp（心跳抑制用的另一半）
# ``cot`` 模式下工具行**不再走 emit**（写进原生思考过程气泡）⇒ 只靠 emit 刷新会
# 把「正在跑长工具」误判成「没活动」，3 分钟后补发一条心跳（过程噪音）。
_orig_tool_called = reporter.tool_called
def _tracked_tool_called(tool_name, args=None, *, force=False, call_id=""):
    global _last_activity
    _last_activity = time.time()
    return _orig_tool_called(tool_name, args, force=force, call_id=call_id)
reporter.tool_called = _tracked_tool_called

gateway = create_gateway(
    adapter=adapter,
    mode="standalone",
    bound_profile=PROFILE,
    db_path=get_memory_db_path(),
    runtime_db_path=RUNTIME_DB_PATH,
    context_builder=context_builder,
    config_loader=load_profile_config,
    memory_gate=memory_gate,
    capacity_manager=capacity_manager,
    review_agent=review_agent,
    imprint_dispatcher=imprint_dispatcher,
    skill_candidates=skill_candidates,
    status_reporter=reporter,
)

# 启动时从 runtime.db 恢复活跃 story 绑定（重启不丢会话焦点）
# Restore active story bindings after gateway creation (focus survives restart).
_restore_story_bindings()


# ═══════════════════════════════════════════════════════════════
# 群聊止血 · Group chat: bot 自身身份 / 话题 lane
# ═══════════════════════════════════════════════════════════════

def _bot_identity():
    """本 bot 自身身份（判「这条群消息有没有 @ 我」）· Cached bot identity.

    来源：``GET /open-apis/bot/v3/info``（权威，进程内缓存）→
    ``FEISHU_BOT_OPEN_ID`` 等环境变量 → profile 配置（``deployment.feishu_bot_*``）。
    都拿不到 ⇒ ``known == False`` ⇒ 群聊 fail-closed（一次性 warning，见
    :mod:`shepherd.gateway.group_admission`）。
    """
    _fallback = group_admission.bot_identity_from_env()
    if not _fallback.known:
        _fallback = group_admission.bot_identity_from_config(
            (_profile_config or {}).get("deployment") or {}
        )
    return group_admission.resolve_bot_identity(
        APP_ID,
        APP_SECRET,
        base_url=getattr(adapter, "base_url", "") or "",
        fallback=_fallback,
    )


def _warm_bot_identity() -> None:
    """启动即解析一次 bot 身份（后台线程；群消息到达时通常是缓存命中）。

    失败**不影响启动**：群聊按 fail-closed 丢弃并在 60s 后自动重试（缓存 TTL），
    网络恢复即自愈。
    """
    try:
        _identity = _bot_identity()
        print(
            f"[group] bot identity: known={_identity.known} source={_identity.source or '-'} "
            f"open_id={_identity.open_id or '-'}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001 - 预热失败绝不影响启动
        print(f"[group] ⚠️ bot identity warm-up failed: {exc}", flush=True)


threading.Thread(target=_warm_bot_identity, daemon=True, name="bot-identity").start()


#: 群聊 lane 调度器（懒建；只服务**群聊**消息）
_GROUP_LANES = None
_GROUP_LANES_LOCK = threading.Lock()


def _group_lane_limit() -> int:
    """群聊并发上限 · Max concurrent topic lanes for group chats.

    来自 ``gateway.chat.group.max_concurrency``（:mod:`chat_policy` 单一解析器，
    已夹到 1..4，默认 **2**）。为什么有上限：8 个网关同时放开并发会打爆内存
    （本机 2.6G 共享 cgroup 的教训），所以这是硬约束。

    **共享模式**（一个网关服务多个 profile）恒为 1：出站身份寄存器是进程级单例，
    并行两条 lane 会让 A 的署名 / 归属染到 B 的出站消息上 ——
    宁可慢，不许串。
    """
    limit = chat_policy.for_chat("group").max_concurrency
    try:
        mode = getattr(getattr(gateway, "router", None), "mode", "standalone")
    except Exception:  # noqa: BLE001
        mode = "standalone"
    if mode != "standalone":
        return 1
    return limit


def _run_group_item(item) -> None:
    """一条群聊 lane 条目：置话题锚点 → 走**同一**处理管线 · One group item.

    ``item = (raw, message_id, chat_id, sender)`` —— 与 ``_MSG_QUEUE`` 的条目同形。

    锚点在这里置位（而不是只靠 core）：**这条 lane 的所有出站**（结论、超时告知、
    空回复提示…）都要落回同一话题 —— 只把 core 内部那一段圈进话题，旁路出站就会
    漏回主线（群里刷屏）。话题用**同一个**判据函数从载荷算（不另行传参：两处各算
    一遍迟早漂移）。
    """
    _raw, _mid, _chat, _sender = item
    _msg = (_raw.get("event", {}) or {}).get("message", {}) or {}
    _policy = chat_policy.for_chat("group", _chat)
    if _policy.reply_in_thread:
        _topic = group_topic.topic_id_from_message(_msg, "group") or _mid
    else:
        _topic = ""
    # 排队可见性：这条曾在 lane 里等候 ⇒ 先摘掉「排队中」表情，再走原管线
    # （随后的「处理中」Typing 由管线里既有的 `_ack_processing` 加 —— 两段
    # 职责不重叠：这里只管排队表情，不碰 Typing / CrossMark）。
    try:
        queue_ack.note_started(_mid)
    except Exception:  # noqa: BLE001 - 回执失败绝不挡住消息处理
        pass
    # 话题历史回填（docs/design/topic-sync.md §六）：进管线之前把话题里**非 @** 的
    # 消息补进本话题会话，上下文组装才看得全。同步绝不堵路：开关关 / 没有共享会话 /
    # 超过 2 秒 / 接口失败 ⇒ 一律降级为「用库内已有历史继续」，异常不出这一层。
    # 本轮的 @ 消息排除在落库之外（管线随后自己写），但游标照常越过它。
    try:
        _gc = globals().get("group_context")
        if _gc is not None and _topic:
            # 会话键用 ``_topic``（根消息 id），接口必须用载荷里的原生 ``omt_…``：
            # 根消息的 ``root_id`` 为空时 ``_topic`` 是 ``om_…``，不能拿去调
            # thread 容器。凭据直接取网关已加载的 APP_ID/APP_SECRET，避免
            # ``FeishuThreadClient()`` 去读一套不存在的 FEISHU_APP_ID 环境变量。
            _gc.sync_for_lane(
                _topic,
                chat_id=_chat,
                thread_id=str(_msg.get("thread_id") or "").strip(),
                profile_id=globals().get("PROFILE", ""),
                session_manager=_session_manager(),
                exclude_message_ids=(_mid,),
                app_id=globals().get("APP_ID", ""),
                app_secret=globals().get("APP_SECRET", ""),
            )
    except Exception:  # noqa: BLE001 - 回填失败绝不挡住消息
        pass
    try:
        with group_topic.anchor(_topic):
            _process_message(_raw, _mid, _chat, _sender)
    finally:
        # 兜底清理：开跑时移除失败 / 已加但没来得及摘 ⇒ 收尾再试一次
        try:
            queue_ack.note_finished(_mid)
        except Exception:  # noqa: BLE001
            pass


def _group_lanes():
    """取群聊 lane 调度器（幂等）· Get (and lazily build) the group lane scheduler."""
    global _GROUP_LANES
    with _GROUP_LANES_LOCK:
        if _GROUP_LANES is None:
            _GROUP_LANES = topic_lanes.TopicLanes(
                _run_group_item,
                max_concurrency=_group_lane_limit(),
                name="group-topic",
            )
            print(
                f"[group] topic lanes ready — max_concurrency={_GROUP_LANES.max_concurrency}",
                flush=True,
            )
        return _GROUP_LANES

# ── 非本体消息卡片化 · 接线（设计 §L2.9）· Wire the non-self card layer ────
# 三件事**各自独立可关**（默认值只写在 config_loader.DEFAULT_CONFIG）:
#   ① ``enabled``      非本体消息 ⇒ 卡片（关 ⇒ 回落 post+md / text，接线前形态）
#   ② ``topic_reply``  本体对该卡片的回复 ⇒ 挂该卡片话题（关 ⇒ 回复走主线）
#   ③ ``queue_reports`` 分身回报 ⇒ 排队等人类那一轮跑完（关 ⇒ 到达即处理）
# 摘除 = 再调一次 ``set_sinks()``（不传出口）⇒ 呈现层一条也不多发，接续照旧。
from shepherd.gateway.report_card import set_sinks as _report_card_set_sinks

_report_card_set_sinks(
    deliver=_deliver_report_card,
    wait_pending=_human_turn_pending,
    translator=reporter.locales.t,
    agent=PROFILE,
)
# 投递层需要两件**只有这里知道**的事实：按哪个 profile 读开关、文案怎么渲染
# （卡片文案走 locales ⇒ 语言与出站一致；不硬编码在代码里）。
# ➕ 第三件：**出站事实回传** —— 每投出一条消息就通知状态层封组（工具组按「中断
#    事件」分隔：回复正文 / 框架事件 / 独立进度提示都会断开当前工具组）。复用
#    ``set_framework_event_sink`` 的轻量回调模式；摘除 = 传 ``None``（分组消失，
#    消息照发 —— 体验增强，不是通路前提）。
set_tool_group_break_sink(reporter.break_tool_group)

# ── 后台任务通知 ⇒ 同一条投递层 · Route background-task notifications here ──
# 设计 §5.2 纪律 2「完成 / 失败必须可见」的**投递点**：进程结束时主动推一条
# （成功 / 失败 + 退出码 + 尾部）。**不另立通道** —— 就是状态层/reporter 这一条，
# 只是按「是否必须看见」分两档：
#   · 成功 / 关键字命中 ⇒ ``emit("tool", …)`` ⇒ **工具消息组**（灰字进度形态，轻量）
#   · 失败 / 失联（rc≠0 / lost）/ 降级通告 ⇒ ``framework_event=True`` ⇒ **必达通道**
#     （post+md；不受 ``throttle_sec`` 节流、也不受 ``/tools off`` 影响 ——
#      「失败不许静默」不能被一个显示开关吃掉，那正是最坏的一类静默）
# 摘除 = ``set_sink(None)`` ⇒ 回落 stderr 留痕（仍不静默，只是不进聊天）。
# 见 docs/design/tool-system.md §5.2 纪律 2。
from shepherd.tools.proc_notify import set_sink as _set_proc_notify_sink


def _deliver_proc_notification(kind: str, text: str, critical: bool) -> None:
    """后台任务通知出站（**同一条**投递层·不另立通道）· Proc-notification egress."""
    reporter.emit("tool", text, framework_event=bool(critical))


_set_proc_notify_sink(_deliver_proc_notification)


def _on_delivered(kind: str, target: str) -> None:
    """出站事实回传：封组 ＋ 最终回复 ⇒ 收尾思考过程 · Delivery observer.

    两个接收者，顺序不可换：

    1. **工具组封组**（既有）—— 聊天里出现一条独立消息 = 那个工具组该分段了；
    2. **思考过程收尾**（``cot`` 模式）—— 最终回复已投出 ⇒ ``RUN_FINISHED``
       ＋ ``complete``（客户端据此停止「Working」）。``txt`` 模式下没有会话
       ⇒ 纯 no-op（``finish_turn`` 查不到就返回）。

    为什么是**投递事实**而不是「循环结束」：语义是「用户已经看得见答复」，
    与封组同一口径（``delivery._notify_delivered`` 只在**投递完成后**回调）。
    """
    notify_tool_group_break(kind, target)
    if kind == KIND_RESPONSE:
        feishu_cot.finish_turn(target, reason="done")


_DELIVERY_ENGINE.configure(
    agent=PROFILE,
    translator=reporter.locales.t,
    on_delivered=_on_delivered,
)
try:
    gateway.delivery.configure(
        agent=PROFILE,
        translator=reporter.locales.t,
        on_delivered=_on_delivered,
    )
except Exception as exc:  # noqa: BLE001 - 接线失败 ⇒ 卡片层回落（接续不受影响）
    print(f"[delivery] ⚠️ 投递层卡片接线失败（回落接线前形态）: {exc}", flush=True)

# ── 思考过程：孤儿补收尾 · Orphaned CoT recovery ────────────────────────────
# 上次进程死在回合中间 ⇒ 气泡会永远停在「Working」。启动时把运行时文件里记着的
# cot_id 逐个补 ``RUN_ERROR`` ＋ ``complete``（best effort，失败只留日志）。
# 🔴 绝不让它挡启动：``recover_orphans`` 自己吞掉所有异常，这里再兜一层。
try:
    _cot_recovered = feishu_cot.recover_orphans(adapter)
    print(
        f"[feishu-cot] 显示模式={feishu_cot.mode(PROFILE)}"
        f"（{feishu_cot.CONFIG_PATH}）· 孤儿补收尾={_cot_recovered}",
        flush=True,
    )
except Exception as exc:  # noqa: BLE001 - 补收尾是保险，失败不影响启动
    print(f"[feishu-cot] ⚠️ 孤儿补收尾异常（已忽略）: {exc}", flush=True)

# ── 工具调用摘要 · 渲染器接线（P2.7 · 设计 §八 补正）────────────────────────
# 「一行怎么措辞」的真源在报告器（``tool.label.*`` / 参数预览 / 图标全在那边）
# ⇒ 摘要借它来渲染，两边**逐字相同**（摘要是把运行期那几行收束起来，不是另写一套）。
# 摘除 = ``set_renderer(None)`` ⇒ 摘要只给工具名（可发现的降级，不静默）。
# 🔴 接线本身也**绝不让网关起不来**：任何一步炸了都只降级 + 如实打印。
_tool_digest_flag = "?"
try:
    from shepherd.gateway import tool_digest as _tool_digest

    _tool_digest_flag = "on" if _tool_digest.enabled(PROFILE) else "off"
    _tool_digest.set_renderer(reporter)
except Exception as exc:  # noqa: BLE001 - 接线失败 ⇒ 摘要降级（投递照旧）
    _tool_digest_flag = "?"
    print(f"[tool-digest] ⚠️ 摘要接线失败（摘要只给工具名 / 开关未知）: {exc}", flush=True)
print(
    f"[delivery] 非本体消息卡片层已接线 — 卡片化="
    f"{'on' if non_self_card.enabled(PROFILE) else 'off'} "
    f"话题回复={'on' if non_self_card.topic_reply_enabled(PROFILE) else 'off'} "
    f"汇报排队={'on' if non_self_card.queue_reports_enabled(PROFILE) else 'off'} "
    f"工具摘要={_tool_digest_flag}",
    flush=True,
)

# ── 归属绑定（docs/design/story-authority.md §八 ① · 对外发起者永远是本体）────────────────
# 本进程 = 一个本体（A1 公理）：进程一起来，**归属**就已确定，且**永不带号**。
# ⇒ 出站登记（system_message_log）记的 owner 从第一条消息起就是它；
#   署名（``本体名·N号``）由唤醒段临时置位 —— 两者分开，路由永不落空。
from shepherd.gateway import outbound_identity as _outbound_identity  # noqa: E402

_outbound_identity.bind_host(PROFILE)

# ── 首次启动注册（身份单一出口 · docs/design/account-identity.md §七）────────────
# 触发条件（三条全中）：无 agent.json、牧笛端点已配、存在注册口令
# ``$SHEPHERD_HOME/agent-invite``（0600）。成功 ⇒ 原子写 profile 的 agent.json（0600）。
# 🔴 **失败绝不阻塞网关启动**：identity.ensure_registered 自身永不抛错（只 WARN 一次
#    并说清缺什么）；这里再兜一层，防的是 import / 配置读取这类意外。
from shepherd import identity as _identity  # noqa: E402

try:
    _identity.ensure_registered(PROFILE)
except Exception as exc:  # noqa: BLE001 - 注册是增强，不是启动前提
    print(
        f"[identity] ⚠️ 首次启动注册异常（已忽略，网关照常启动）: "
        f"{type(exc).__name__}: {exc}",
        flush=True,
    )


def _ensure_story(title_hint, user_id, chat_id, flow_name=""):
    """Create a Story and (optionally) phases from a Flow template, return story_id.

    Title/Content 分离：title = 一句话摘要（≤50 字，超长截断），
    完整原文进 content（分开落库）。自动创建的 Story 同样遵守约束。

    flow_name 非空（自动创建命中流程型 Flow，如 test-flow/ops-flow/coding-flow）
    → 按对应 Flow 模板生成 Phase（Story 创建即有阶段，
    story_flow(action='advance') 可直接推进，不再依赖 agent 自觉调 story(action='create', flow=...) 建 Phase）。
    未知 Flow / 无模板 → 仍为裸 Story（不报错，由调用方兜底）。

    **统一触发源**：本函数改走 ``trigger_issue``（唯一入口）—— 来源类型 / 来源标识 /
    回程通道随 Story 一起落库，结果才能回到提出方；flow 绑定交给统一的
    两阶段绑定逻辑（唯一命中机械绑定，多命中进入「等待 flow 选择」显式状态）。

    **来源口径（R4/B3）**：``flow_name`` 是**关键词扫描器**的结论（不是人类显式指定）
    ⇒ 声明 ``flow_source=BIND_SOURCE_SCANNER``，别让审计读到 ``explicit``。

    **闸门权威（R5/事故）**：``flow_name`` 为空 = 调用方（网关确认闸门）已判定
    「本轮不绑定流程」⇒ 必须把该判定**传给绑定层**：``flow_matcher`` 置为空候选 +
    ``create_phases=False``。否则 ``trigger_issue`` 会用自己的扫描器**二次决策**并
    机械绑定 flow（2026-09-19 事故：网关照低置信只建裸容器，绑定层却照样把 Story
    绑到 ops-flow 并建了全套 Phase —— 闸门被绕过）。
    """
    from shepherd.flow import trigger as story_trigger

    flow = (flow_name or "").strip()
    result = story_trigger.trigger_issue(
        story_trigger.IssueTrigger(
            source_type=story_trigger.SOURCE_HUMAN,
            title=(title_hint or "").strip(),
            content=title_hint or "",
            assignee=PROFILE,
            user_id=user_id,
            source_ref=f"{chat_id}|{user_id}",
            reply_channel="feishu",
            flow=flow,
            flow_source=story_trigger.BIND_SOURCE_SCANNER if flow else "",
            # 闸门权威：未确认流程时，绑定层不得自行扫描出流程（空候选 = 显式「不绑」）
            flow_matcher=(None if flow else (lambda _text: [])),
            create_phases=bool(flow),
        )
    )
    return result.story_id


# ── Flow 命中统计 sidecar · Flow usage tracking ──
# .usage.json 记录 scan 命中 / 采纳 / 落选 / 漏命中 / 隐式加载（字段语义见
# skills/usage_tracker.py）；写失败/锁超时静默跳过，绝不阻塞主流程。
_usage_tracker = UsageTracker()


def _record_skill_load(skill_name: str, *, kind: str = "flow") -> None:
    """隐式加载埋点 · Implicit-load sink —— 供 ``build_*_instruction`` 回调。

    只有**框架真的把 SKILL.md 正文读进上下文**才会被调用（流程步骤注入 /
    领域清单注入）。「被触发词扫到」「被列进选择清单」都不经过这里 —— 用户的
    口径裁决：列清单 ≠ 加载。写失败静默跳过（``UsageTracker`` 自带降级）。
    """
    try:
        _usage_tracker.record_implicit_load([skill_name], kind=kind)
    except Exception:
        pass


# 多命中反问 → 用户澄清后选定：缓存候选集合，下一次唯一命中采纳时
# 记为「被选 flow 击败的落选者」（rejected_count / adopted_over 纠偏数据）。
# TTL 10 分钟，防止跨会话串扰。
_pending_flow_selection: dict[tuple[str, str], tuple[frozenset[str], float]] = {}
_PENDING_FLOW_TTL = 600.0


def _consume_pending_losers(chat_id: str, user_id: str, chosen: str) -> list[str] | None:
    """若上一轮多命中反问过且本轮唯一命中 *chosen*，返回落选候选列表并清除。"""
    key = (chat_id, user_id)
    item = _pending_flow_selection.pop(key, None)
    if not item:
        return None
    candidates, at = item
    if time.time() - at > _PENDING_FLOW_TTL:
        return None
    losers = sorted(c for c in candidates if c != chosen)
    return losers or None


# ── 业务线命中路径 · Business-line hit path（设计 §4.2 注入 / §5.2 消歧 / §5.6 反问 / §6.2 采集）──
# 接线点 = 本文件（设计 §八）。一条消息的产物：
#
#   单命中 ⇒ 四段式装配块进 Zone 2（与流程注入同通道；一条消息**至多一块**）
#   多命中 ⇒ 候选反问（**不出装配单**）—— 反问走 user 前缀强注入（与 flow 多命中同策）
#   漏命中 +**弱信号** ⇒ 裸容器 + 反问（与 flow 低置信同策）
#   任何一次判定 ⇒ **落一条事件**（append-only JSONL，字段与回执同源，见 business_line_events）
#
# 🔴 「不要把 ``candidates=[]`` 一律当漏命中」——未命中本身极常见（闲聊 / 提问），
#    一律反问即噪音 ⇒ 反问必须过**弱信号判据**（下），判据复用本文件既有语义正则，
#    不另起一套（与流程侧同一坐标）。

# 业务线反问 → 下一轮答复消费（**与 flow 侧 _pending_flow_selection 同策**）：
# 只有「本轮命中的正是上轮反问的那一条」才算反问被确认 ⇒ 落纠偏数据：
#   · 起因 multi：多命中选定 ⇒ 采纳 + 落选（adopted_over / rejected_count）
#   · 起因 miss ：漏命中被反问补上 ⇒ 漏命中（missed_count）
_pending_business_line: dict[tuple[str, str], tuple[frozenset, list[dict], str, float]] = {}
_PENDING_BUSINESS_LINE_TTL = 600.0
_BL_ASK_MULTI = "multi"
_BL_ASK_MISS = "miss"

# 定义集进程内缓存（定义是仓库内可审阅的资产 ⇒ 每消息零 IO）
_business_line_definitions: dict | None = None


def _bl_now() -> str:
    """事件时间戳（与 ``BusinessLineHit.ts`` 同格式 ⇒ 验证期可直接按窗口比对）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _environment_host() -> str:
    """环境画像 · Environment profile —— OS 级字符串（设计 §十：当前为 OS 级）。

    ``platform.system()`` 归一为小写（linux / windows / darwin）；判不出来 ⇒ 空串
    （空 = 未判定 ⇒ 装配走 ``default_host``，见 ``flow.business_line.resolve``）。
    """
    try:
        return (platform.system() or "").strip().lower()
    except Exception:  # noqa: BLE001 - 判不出来 ⇒ 未判定（不猜）
        return ""


def _register_business_lines_on_load() -> None:
    """装载时**幂等登记** + 一行诊断 —— 「表与仓库真相同刻度」（设计 §三.2）。

    为什么挂在这里：``_business_lines()`` 是生产**唯一的装载边界**（进程内缓存一次），
    于是登记每个进程只跑一遍 —— **不给消息热路径加写库**；登记本身也是幂等的
    （登记内容未变 ⇒ 不写库、不刷版本 ⇒ 多数进程启动只读一次表）。

    🔴 失败**不影响命中路径**：定义文件是权威、登记表是旁证 —— 表写不进去也必须照常
    命中（响亮打印一行，不静默）。
    """
    try:
        # 绝对导入：本入口以**脚本**方式启动（``__package__`` 为空，见服务单元
        # ``ExecStart=... run_feishu.py``），相对导入会在运行期抛 ImportError。
        from shepherd.flow import business_line_store

        business_line_store.register_all(created_by=business_line_store.CREATED_BY_LOAD)
        business_line_store.report()  # 一行诊断：现在生效的是哪层 / 哪版 / 什么指纹
    except Exception as exc:  # noqa: BLE001 - 旁证写不进去 ⇒ 不改命中行为（可见，不静默）
        print(
            f"[business-line] ⚠️ 登记/诊断失败（命中路径照常 · registry sync failed）: {exc}",
            flush=True,
        )


def _business_lines() -> dict:
    """业务线定义集（进程内加载一次）· Business-line definitions (cached once).

    加载失败（坏 YAML / 坏字段）⇒ **响亮打印**并停用业务线命中路径：不静默退化
    （静默退化会带着错的清单执行），也不让一条坏定义把整个网关带不下来。

    加载成功 ⇒ 顺手**幂等登记**进 ``flow.db`` 的 ``business_lines`` 表并打一行诊断
    （:func:`_register_business_lines_on_load`）。
    """
    global _business_line_definitions
    if _business_line_definitions is None:
        try:
            _business_line_definitions = load_business_lines()
        except Exception as exc:  # noqa: BLE001 - 定义坏了 ⇒ 停用路径（可见，不静默）
            print(f"[business-line] ⚠️ 定义加载失败 ⇒ 业务线命中路径停用: {exc}", flush=True)
            _business_line_definitions = {}
            return _business_line_definitions
        _register_business_lines_on_load()
    return _business_line_definitions


def _bl_lines_on_host(host: str, definitions: dict) -> list[tuple[str, str, str]]:
    """该环境上**可反问**的业务线 ``[(key, name, tracking)]``（装配解析的对象集）。"""
    h = (host or "").strip().lower()
    out: list[tuple[str, str, str]] = []
    for key in sorted(definitions):
        line = definitions[key]
        if h and h in line.host_profiles:
            out.append((key, line.name, line.tracking))
    return out


# 回顾 / 状态 / 解释 / 续接 —— 这些消息**不是**新工作流请求（issue #136）。
# 动机：漏命中反问曾经对「动作动词开头」一律放行，且反问块要求模型「本轮只做澄清」，
# 结果把「为什么停了 / 刚才结果如何 / 继续之前那个」这类回看消息也拦下反问。
# 命中这里 ⇒ 直接判非弱信号（即使字面碰巧带创建词，如「为什么需要重新设计」）。
_BL_RETROSPECTIVE_RE = re.compile(
    r"为什么|为啥|怎么(?:回事|停了|没有|还没|样了)|什么情况|"
    r"刚才|刚刚|之前|前面|上一个|上次|那个|"
    r"结果如何|结果怎么样|结果怎样|什么结果|怎么样了|"
    r"进度|到哪(?:里|儿|了)?|哪里(?:失败|报错|出错)|哪儿(?:失败|报错)|"
    r"失败|报错|错误|问题在哪|"
    r"还在跑|还在吗|完成了?吗|好了吗|结束了吗|成功了吗|"
    r"继续|接着|然后呢|"
    r"解释|说明|回顾|总结|状态",
    re.IGNORECASE,
)


def _bl_miss_is_weak(text: str) -> bool:
    """漏命中是否**值得反问**（弱信号判据 · 设计 §5.6 / issue #136）。

    「未命中」绝大多数本来就不该命中 ⇒ 不能把 ``candidates == []`` 一律当漏命中。
    判据与流程侧**同一套**（复用本文件既有语义正则，不另起一套）：

    - **只是**显式的新工作流请求才算弱信号 —— 提需求 / 创建语义
      （``_CREATE_SEMANTIC_RE``）或显式点名流程（``_EXPLICIT_FLOW_REQUEST_RE``）；
    - 单独的「动作动词前缀」（检查一下 / 看看 / 清理 …）**不再**构成弱信号：
      动作指令是执行动作，不是要开新流程；
    - 回顾 / 状态 / 解释 / 续接类消息（为什么停了、刚才结果如何、继续之前那个、
      进度、哪里失败）一律 False —— 它们在追问既有工作，不该被打断反问。
    """
    body = text or ""
    if not body.strip():
        return False
    if _BL_RETROSPECTIVE_RE.search(body):
        return False
    return bool(
        _CREATE_SEMANTIC_RE.search(body)
        or _EXPLICIT_FLOW_REQUEST_RE.search(body)
    )


def _build_business_line_miss_prompt(
    host: str, options: list[tuple[str, str, str]], story_id: str
) -> str:
    """漏命中反问块（user 前缀强注入）· Miss-ask prompt（§5.6 裸容器 + 询问）。"""
    names = "、".join(f"{key}（{name}）" for key, name, _ in options)
    lines = [
        "【🧭 业务线漏命中 — 请先向用户确认】",
        f"本条消息**没有命中**任何业务线（host={host}；该环境上可用：{names}）。",
        "系统既**没有猜**、也**没有静默丢弃** —— 这是「弱信号」：消息看着是要做一件事，"
        "但触发词与别名都没覆盖到。",
    ]
    if story_id:
        lines.append(f"✅ 已有 Story 容器（story_id: {story_id}）。")
    else:
        lines.append("系统**没有创建**任何需求；用户确认要开工后再调用 story(action='create')。")
    lines += [
        "",
        "本轮只做澄清，不要开始执行任何流程步骤：",
        "1. 一句话向用户核对：「你要做的是「<上列某条业务线的显示名>」吗？」—— 不要自己发挥；",
        "2. 用户确认 → 再创建/绑定需求，并按该业务线所属骨架流程执行；",
        "3. 用户否认 → 按用户真实意图处理；不要为了这次反问补建需求。",
    ]
    return "\n".join(lines)


def _consume_pending_business_line(
    chat_id: str, user_id: str, chosen: str
) -> tuple[str, list[str], list[dict]]:
    """上一轮业务线反问的答复消费（口径同 :func:`_consume_pending_losers`）。

    Returns:
        ``(起因, 落选候选, 上轮候选集)``；没反问过 / 已过期 / 本轮没落回其中一条 ⇒ 空。
    """
    item = _pending_business_line.pop((chat_id, user_id), None)
    if not item:
        return "", [], []
    candidates, cand_dicts, cause, at = item
    if time.time() - at > _PENDING_BUSINESS_LINE_TTL or chosen not in candidates:
        return "", [], []
    return cause, sorted(c for c in candidates if c != chosen), list(cand_dicts)


def _bind_issue_business_line(story_id: str, line_key: str) -> bool:
    """消息命中业务线 ⇒ 把分类写到**已绑定**的 Issue（0.4.0 · 卡 8 / #267）。

    只做三件事：算这一刻的定义摘要快照 → ``flow_db.set_issue_business_line`` → 返回
    是否真的改了。**未绑定（无 story_id）/ 没命中（空 key）⇒ 不写**；失败绝不影响消息
    主流程（分类是附加数据，响亮一行即可）。

    🔴 单值覆盖：同一 Issue 再命中别的线 ⇒ 改写成新线（最新分类）；摘要跟着重算 ——
    定义事后怎么改都不追溯（只有「绑定时刻」算一次）。
    """
    sid = (story_id or "").strip()
    key = (line_key or "").strip()
    if not sid or not key:
        return False
    try:
        try:
            digest = business_line_digest(load_business_line(key))
        except Exception:  # noqa: BLE001 - 摘要算不出不影响写分类本身
            digest = ""
        return bool(flow_db.set_issue_business_line(sid, key, digest))
    except Exception as exc:  # noqa: BLE001 - 附加数据，绝不阻塞主流程
        print(f"[business-line] ⚠️ 写 Issue 分类失败（不影响本轮）: {exc}", flush=True)
        return False


def _business_line_path(
    text: str,
    *,
    chat_id: str,
    user_id: str,
    raw: dict,
    story_id: str,
    flow_asking: bool,
) -> tuple[str, str]:
    """业务线命中路径（采集 + 注入 + 反问）· Business-line hit path.

    Returns:
        ``(zone2_part, ask_part)`` —— 装配块走 Zone 2（与流程注入同通道）；反问块走
        user 前缀强注入。两者可同时为空。

    与流程侧**同一策略**（不另起一套）：来源闸（非人类新需求 ⇒ 不跑、不采集）→
    命中（装配 / 候选反问 / 弱信号反问）→ 反问答复消费（纠偏 + 漏命中埋点）→
    落一条事件。本函数**只决策与拼文本**，副作用仅限：事件日志落盘、埋点、裸容器。
    """
    if _inbound_skips_flow_matching(raw):
        return "", ""          # 来源闸：协议回话 / 分身唤醒 / 对端消息 ⇒ 不跑业务线
    if not (text or "").strip():
        return "", ""
    definitions = _business_lines()
    if not definitions:
        return "", ""
    host = _environment_host()

    # ── 装配（命中与装配同源 = 同一份定义集；装配失败**不静默退化**）──
    try:
        plan = plan_business_line_injection(
            text, host, definitions=definitions, profile=PROFILE, chat_id=chat_id, ts=_bl_now()
        )
    except BusinessLineError as exc:
        # 显式失败可见 + 本轮不注入（不退化到别的清单）；事件照记（采集不丢）
        print(f"[business-line] ⚠️ 装配失败（本轮不注入）: {exc}", flush=True)
        try:
            record_business_line_event(
                build_business_line_hit(
                    text, host, definitions=definitions,
                    profile=PROFILE, chat_id=chat_id, ts=_bl_now(),
                )
            )
        except Exception:  # noqa: BLE001 - 采集是附加数据，绝不阻塞主流程
            pass
        return "", ""

    hit = plan.hit
    ask_part = ""

    # ── 反问答复消费（上一轮反问 → 本轮答复落回其中一条）⇒ 纠偏 / 漏命中埋点 ──
    if hit.chosen:
        cause, losers, prev_cands = _consume_pending_business_line(chat_id, user_id, hit.chosen)
        if cause:
            hit.decision = "selected"
            hit.candidates = prev_cands or hit.candidates
            hit.rejected = losers if cause == _BL_ASK_MULTI else []
            try:
                if cause == _BL_ASK_MULTI:
                    _usage_tracker.record_adoption(
                        hit.chosen, rejected=losers, kind="business-line"
                    )
                else:
                    _usage_tracker.record_missed([hit.chosen], kind="business-line")
            except Exception:  # noqa: BLE001 - 埋点是附加数据，绝不阻塞主流程
                pass

    # ── 反问：多命中 / 漏命中弱信号（与 flow 的反问互斥 ⇒ 同一轮不出两条反问）──
    if hit.decision == "asked":
        # 多命中：不出装配单，列候选反问（§5.2 出错代价高，宁可让用户点一下）
        _pending_business_line[(chat_id, user_id)] = (
            frozenset(c.get("line", "") for c in hit.candidates),
            list(hit.candidates),
            _BL_ASK_MULTI,
            time.time(),
        )
        ask_part = "" if flow_asking else plan.text
    elif hit.decision == "none":
        # 漏命中路由（issue #136）：**只有**「显式新工作流请求 ∧ 候选不唯一 ∧ 无既有
        # 容器 ∧ flow 没在反问」才反问。其余情况照常处理并在事件里记下 reason，
        # 绝不因一个动作动词 / 唯一候选 / 已有 story 打断用户。
        options = _bl_lines_on_host(host, definitions)
        if flow_asking:
            hit.reason = "flow_asking"
        elif story_id:
            hit.reason = "existing_story"
        elif len(options) < 2:
            hit.reason = "single_option"
        elif not _bl_miss_is_weak(text):
            hit.reason = "not_weak_retrospective"
        else:
            # 真·模糊的新请求（≥2 个候选）⇒ 反问（§5.6）。**不自动建裸容器**：
            # 与 flow 侧一致，关键词只是线索，建单由模型确认后执行。
            prompt = _build_business_line_miss_prompt(host, options, story_id or "")
            if prompt:
                hit.decision = "asked"
                hit.reason = "weak_signal"
                ask_part = prompt
                # 只有真的发出了反问才写 pending（下一条无关消息不会被误消费）。
                _pending_business_line[(chat_id, user_id)] = (
                    frozenset(key for key, _, _ in options),
                    [],
                    _BL_ASK_MISS,
                    time.time(),
                )

    # ── 采集：任何一次判定都落一条事件（append-only；失败静默，绝不阻塞主流程）──
    try:
        record_business_line_event(hit)
    except Exception:  # noqa: BLE001
        pass

    # ── 0.4.0 · 卡 8 / #267：命中 ⇒ 把分类写进已绑定的 Issue（未绑定则不写）──
    if hit.chosen and story_id and hit.decision in ("auto", "selected"):
        _bind_issue_business_line(story_id, hit.chosen)

    zone2_part = plan.text if (hit.decision in ("auto", "selected") and plan.text) else ""
    return zone2_part, ask_part


# ── 流程型 Flow 集合 · Story-flow candidate set ──────────────────────
# 派生自 FlowEnforcer 规则集（RUN_FLOW 且 auto_story=True）——不再手写平行集合。
# 用途：hook 模式判断哪些命中属于「流程型」候选（可提醒模型是否建 Story）；
# 工具型 RUN_FLOW（auto_story=False，如 shared-memory-* / memory-confirm-flow /
# create-feishu-doc-flow / code-review-flow / architecture-review-flow）是一次性动作，
# 不涉及 Story 跟踪，不产生建单 hook。
AUTO_STORY_FLOWS = frozenset(enforcer.auto_story_flows)

# Flow Selector 可选 Flow 文本（从 frontmatter 扫描规则 description 实时生成）
FLOW_SELECTOR_OPTIONS = enforcer.build_flow_selector_options()

# usage 记录初始化：网关启动时为全部 AUTO_STORY flow 补默认条目（零命中可见，
# 供未来治理/热度排序；不覆盖已有计数，写失败静默）
_usage_tracker.ensure_entries(sorted(AUTO_STORY_FLOWS), kind="flow")

# Skill Graph 轻量索引落盘：frontmatter keywords/description + INJECT_SKILL 规则
# + preload_skills 人工配置 → .skill-index.json（与 usage 共用扫描器；启动写一次，失败静默）
from shepherd.skills.skill_index import write_skill_index as _write_skill_index

_write_skill_index()


# ── R2/R3 · 确认闸门（高置信判定）· Confirmation gate ──────────────────
# 设计依据：缺陷报告「流程误命中」§3-R2/R3「唯一命中比多命中更激进」。
# 默认（低置信）：模式匹配命中 ⇒ 只建**裸 Story**（容器）＋ 反问，**不建 Phase**。
# 全套 Phase 自动建 ⇒ 仅限高置信：无专名遮蔽 ∧ 明确动词＋明确名词宾语 ∧ 唯一命中。
# 效率补偿：用户显式说「创建 X 流程」⇒ 允许直通全套（保住「命中即开工」的初衷）。

# 目标名词之后若紧接这些词 ⇒ 目标名词只是**定语零件**，不是请求的宾语：
# 「新建一个智能体**框架**的项目」/「创建 agent **列表**」都不是「造智能体」。
_OBJECT_CONTINUATION_WORDS = (
    "的", "框架", "项目", "系统", "平台", "体系", "模块", "组件", "能力", "功能",
    "团队", "方案", "计划", "文档", "报告", "列表", "清单", "工具", "相关", "方面",
    "架构", "生态", "协议", "规范", "标准", "介绍", "说明",
    "framework", "project", "system", "platform", "list", "doc", "docs", "spec",
)
_OBJECT_TAIL_WINDOW = 16          # 只看命中点之后这么多个字符（覆盖上述词长 + 余量）

# 明确动词：pattern 保证命中以创建动词开头；此处防御性复核（防未来加宽 pattern）。
_CREATE_VERB_PREFIX_RE = re.compile(r"^\s*(?:创建|新建|需要|create|new)", re.IGNORECASE)

# 效率补偿：用户**显式**说「创建/按/走 … 流程」⇒ 直通全套（不要求满足②的其他条件）
_EXPLICIT_FLOW_REQUEST_RE = re.compile(r"(?:按|走|用|创建|新建|开|跑|执行)[^\n。！？]{0,24}?流程")


# ── 动作指令闸门 · Action-instruction gate（R5）────────────────────────
# 事故复盘（2026-09-19 07:48）：用户说「归档这个 story fallback 的那个需求看下，
# 我记得已经改了，看下 flow 是不是不对」——句中的「归档」只是**动作词**，句子的真实
# 意图是「看一下」；但弱 pattern `归档` 命中 ⇒ 机制层替用户建了**新需求 Story**
# （还把它机械绑到 ops-flow）。根因：**「归档」是动作，不是新需求**。
#
# 判据（与确认闸门同一坐标，只对**弱信号**生效 —— 强 pattern 自带对象搭配
# （「删除废弃」「清理.*遗留」），本身已是明确请求，不拦，避免误伤运维场景）：
#     消息**以动作动词开头** ∧ 全句**不含创建语义** ⇒ 动作指令 ⇒ 不建 Story。
#     句中出现创建语义（「…然后重建一个需求」）⇒ 让位给原有确认闸门逻辑。
# 命中被剔除 ⇒ 既不建 Story、也不注入流程指令；INJECT_SKILL（如 shepherd-story）
# 不受影响 —— 用户仍会拿到 Story 工具指引（事故里模型正是靠它正确调 story_archive）。
_ACTION_VERB_PREFIX_RE = re.compile(
    r"^\s*(?:归档|删除|清理|停止|停|别|先|看下|看看|看|检查|查看|查|排查|备份|恢复|重启|"
    r"更新|改一下|改下|修复|回滚|核对|确认|继续|刷新|同步|"
    r"archive|delete|remove|clean|check|look|stop|resume|rollback|refresh)",
    re.IGNORECASE,
)

# 创建语义：出现即认为用户在**提需求**（动作指令闸门让位，回到原有确认闸门逻辑）
_CREATE_SEMANTIC_RE = re.compile(
    r"创建|新建|新增|需要|做个|做一个|做一版|搭个|建个|加个|实现|开发|写个|写一|"
    r"支持|引入|设计|规划|"
    r"create|build|implement|design|develop|add",
    re.IGNORECASE,
)


def _is_action_instruction(fm, text: str) -> bool:
    """这次命中是不是「动作指令」（执行动作 / 查看），而不是「新需求」？

    只对**弱信号**（``FlowMatch.low_confidence``，来自 frontmatter ``weak_patterns``）
    生效：强 pattern 自带对象搭配，命中即明确请求，不参与本闸门。

    Args:
        fm: FlowMatch（读 matched_text / low_confidence）。
        text: 本轮用户原文（看**整句**前缀 + 是否含创建语义）。

    Returns:
        True ⇒ 动作指令：调用方必须把该命中从 RUN_FLOW 候选中剔除
        （不建 Story、不注入流程指令）。
    """
    if not getattr(fm, "low_confidence", False):
        return False
    if _EXPLICIT_FLOW_REQUEST_RE.search(text or ""):
        # 用户显式点名「按 X 流程走」⇒ 是开工请求（效率补偿），不按动作指令剔除
        return False
    if not _ACTION_VERB_PREFIX_RE.match(text or ""):
        return False
    return not _CREATE_SEMANTIC_RE.search(text or "")


def _drop_action_instruction_matches(run_flow_matches, text: str):
    """动作指令闸门 —— 从 RUN_FLOW 候选中剔除「把动作当成新需求」的命中。

    返回**新列表**（不改入参）；零命中时原样返回空列表（调用方走既有零命中分支）。
    """
    return [fm for fm in (run_flow_matches or []) if not _is_action_instruction(fm, text)]


# ── 两把闸门（P0.5）· Source gate + binding gate ──────────────────────────
# 事故形态（实测）：Story 已 ``flow_status=bound``（``coding-flow``），运行时**仍被
# 逐轮反问**「⚠️ 检测到多个可能的 Flow — 请先澄清用户意图」。
#
# 根因：Flow 匹配只看**本条消息正文**（``enforcer.scan_with_manifest(text)``），
# 既不看「这条消息从哪来」，也不看「它所属 Story 早已绑了哪条 Flow」——
# 而派单 / 回报 / 澄清 / 回执这类回话正文**天然富含触发词**（测试 / 验证 / 评审 /
# 实现 / 修复…）⇒ 每轮多命中 ⇒ 每轮反问；正文里只要**引用 flow 名**（哪怕在说
# 「我选 coding-flow、排除 ops-flow」）也必然多命中 ⇒ 引用 flow 名本身触发反问。
#
# 两道判据都放在 ``multi_hit`` 判定**之前**，各自独立、各有开关语义：
#   ① 来源闸：入站**可确证**不是人类的新需求（协议回话 / 分身唤醒 / 对端消息）
#      ⇒ 不跑 Flow 匹配、不反问。Flow 决策属 **Story 所有者**，不属于
#      「谁发了这条消息」。判据复用共享的入站性质分类
#      （``flow.summary_mode.inbound_kind``：人类 ＞ 催/唤醒 ＞ 对端 ＞ 其它）。
#   ② 绑定闸：本条消息**所属 Story 已 bound** ⇒ 沿用绑定、不反问；只有
#      「另起新任务」才需重选 Flow（那走 /new 或归档 —— 焦点解绑后本闸自然放行）。


def _inbound_skips_flow_matching(raw: dict) -> bool:
    """来源闸 · 本条入站是否**可确证**「不是人类的新需求」⇒ 跳过 Flow 匹配。

    只有**能确证**为「协议回话 / 分身唤醒 / 对端消息」时才返回 ``True``：
    判据**复用**共享分类（``flow.summary_mode.inbound_kind``，优先级
    「人类 ＞ 催/唤醒 ＞ 对端 ＞ 其它」），取其中的 ``wake`` / ``peer`` ——
    不另造一套判定。理由（见上方两把闸门说明）：Flow 决策属 **Story 所有者**，
    不属于「谁发了这条消息」。

    ``human`` / ``other``（载荷认不出来）/ 判据层抛异常 ⇒ 一律 ``False``
    = **照旧跑 Flow 匹配**（回到接线前行为）：绝不因为「载荷长得不眼熟」就
    吞掉一条可能的人类需求 —— 漏判（真需求被静默丢掉）的代价高于误反问。
    """
    try:
        from shepherd.flow import summary_mode as _summary

        return _summary.inbound_kind(raw) in (_summary.KIND_WAKE, _summary.KIND_PEER)
    except Exception:  # noqa: BLE001 - 判据层故障 ⇒ 放行（不吞真需求）
        return False


def _bound_story_flow(story_id: str) -> str:
    """绑定闸 · 本条消息所属 Story 已绑定的 Flow（未绑定 / 查不到 ⇒ 空串）。

    口径（``flow.db`` 只读快照，与 :func:`shepherd.gateway.core._lookup_story_flow`
    同一处读法；读库失败 / 查不到**静默回落为空串** —— 注入层不得阻断消息处理，
    按「没有绑定」处理：不报错、也不反问）：

      - ``flow_status == 'bound'`` 且 ``flow`` 非空 ⇒ 返回 flow 名（例如 ``coding-flow``）
      - 其余（``''`` / ``unbound`` / flow 为空 / Story 不存在）⇒ ``""``
    """
    if not story_id:
        return ""
    try:
        from shepherd.flow import db as _flow_db

        story = _flow_db.get_issue_opt(story_id)
    except Exception:  # noqa: BLE001 - 读库失败 ⇒ 按「没有绑定」处理
        return ""
    if story is None:
        return ""
    flow = str(getattr(story, "flow", "") or "").strip()
    status = str(getattr(story, "flow_status", "") or "").strip()
    return flow if (flow and status == "bound") else ""


def _flow_gate_plan(run_flow_matches, flow_manifests, raw: dict, story_id: str):
    """两把闸门的**唯一入口**（P0.5）· Sole entry of the two gates.

    入参 = 扫描后（已过动作指令闸门）的 RUN_FLOW 候选 + manifests + 本条入站 raw
    + 「本条消息所属 Story」（会话焦点 Story，无则空串）。

    返回 ``(候选, manifests, suppress_ask)``：

      ① **来源闸**：入站可确证不是人类的新需求（协议回话 / 分身唤醒 / 对端消息）
         ⇒ 候选清空 + manifests 清空（**不跑 Flow 匹配**）；``suppress_ask=True``。
      ② **绑定闸**：所属 Story 已 ``flow_status=bound`` ⇒ **沿用绑定、不反问**
         （候选保留：唯一命中仍照旧注入那条流程指令，只是不重选）；
         ``suppress_ask=True``。
      其余（人类新需求 + 未绑定）⇒ 候选/manifests 原样返回，``suppress_ask=False``
      ⇒ 「多命中请澄清」行为**逐字不变**。

    可测性：本函数只做决策、无副作用；``_process_message`` 是它的唯一调用点，
    调用点在 ``_resolve_auto_story`` 与 ``multi_hit`` **之前**（源码级断言：
    tests/test_flow_bound_story_no_reask.py）。
    """
    if _inbound_skips_flow_matching(raw):
        return [], [], True
    return list(run_flow_matches or []), flow_manifests, bool(_bound_story_flow(story_id))


def _is_high_confidence_auto_match(fm, text: str) -> bool:
    """模式命中是否**高置信**（可直通全套 Phase）—— R2/R3 确认闸门的唯一判据。

    高置信三条同时成立：
      ① **无专名遮蔽**：本条消息没有团队专名被遮蔽（命中结论未受专名影响）；
      ② **明确动词 ＋ 明确名词宾语**：命中的目标名词就是请求的宾语
         （后面不再接「…框架 / …项目 / 的 …」这类定语续接）；
      ③ **唯一命中**：由调用方保证（本函数只看单条命中）。
    效率补偿：用户显式说「创建 X 流程」⇒ 直通（仍要求 ①）。
    R5：**弱信号**（``FlowMatch.low_confidence``）永不直通 —— 「提到了」≠「要求开工」。

    Args:
        fm: FlowMatch（用 matched_text / span / proper_noun_masked / low_confidence）。
        text: 本轮用户原文。

    Returns:
        可直通全套 Phase ⇒ True；应降级为「裸容器 + 反问」⇒ False。
    """
    if getattr(fm, "proper_noun_masked", False):
        return False                      # ① 专名遮蔽参与本次判定 → 不自动开全套
    if _EXPLICIT_FLOW_REQUEST_RE.search(text or ""):
        return True                       # 效率补偿：用户显式要求按流程开工
    if getattr(fm, "low_confidence", False):
        return False                      # ⓪ 弱 pattern 命中（语境无关的孤立词）→ 不直通
    span = getattr(fm, "matched_text", "") or ""
    if not span:
        return False
    start, end = getattr(fm, "span", (0, 0))
    if not end:
        return False                      # 无 span（人工构造的匹配）→ 无法判定，保守降级
    if not _CREATE_VERB_PREFIX_RE.match(span):
        return False                      # ②-a 明确动词
    tail = (text or "")[end:end + _OBJECT_TAIL_WINDOW]
    return not any(tail.startswith(w) for w in _OBJECT_CONTINUATION_WORDS)   # ②-b 明确宾语


def _resolve_auto_story(run_flow_matches, text, user_id, chat_id) -> tuple[str, bool, bool]:
    """流程命中 → **只复用已有焦点，不再自动创建需求**（hook 模式）。

    设计依据（用户裁定 2026-12-02）：关键词命中只代表「可能相关」，语义识别
    不足以在无人判断时直接建单。命中后由调用方注入 ``_build_story_hook_prompt``，
    把候选流程和「不要直接创建」的明确提醒交给大模型；由模型结合上下文决定
    「这是动作指令 / 闲聊 / 真需求」，只有真需求才调 ``story(action='create')``。

    返回 ``(issue_id, confirm, is_new)``：

      - 会话已有未完成 Story → 复用 ``(existing, False, False)``；
      - 会话焦点是 ``resolved/done`` → ``("", True, False)``：调用方反问
        「归档开新 / 继续讨论」，不自动建；
      - 焦点已归档 / 悬空 / 无焦点 → ``("", False, False)``：调用方注入 hook 提醒；
      - ``is_new`` 恒为 ``False``（本函数不再创建任何 Story）。
    """
    if not run_flow_matches:
        return "", False, False
    # 流程型候选：RUN_FLOW 且 auto_story=True（AUTO_STORY_FLOWS 派生集合）
    auto_candidates = [
        fm for fm in run_flow_matches
        if fm.rule.action == Action.RUN_FLOW and fm.rule.target in AUTO_STORY_FLOWS
    ]
    if not auto_candidates:
        # 唯一/多命中但无流程型（工具型 RUN_FLOW / INJECT_SKILL）→ 不涉及 Story
        return "", False, False
    if len(auto_candidates) != 1:
        # 多个流程型候选：不能替用户选第一个去「确认开新」；交回 hook / 多命中选择。
        return "", False, False

    existing = _get_session_story(chat_id, user_id)
    if not existing:
        return "", False, False

    story = flow_db.get_issue_opt(existing)
    if story is None:
        # 绑定悬空（Story 被删）→ 解绑，交回 hook（不自动补建）
        _unbind_session_story(chat_id, user_id)
        return "", False, False
    if story.status == "archived":
        # 焦点已归档（防御路径）→ 解绑，交回 hook（不自动补建）
        _unbind_session_story(chat_id, user_id)
        return "", False, False
    if story.status in ("resolved", "done"):
        # 完成态焦点不可覆盖：只反问「归档开新 / 继续讨论」，不自动建
        return "", True, False
    return existing, False, False



def _ensure_and_bind(text: str, user_id: str, chat_id: str, flow_name: str = "") -> str:
    """创建 Story（flow_name 非空时按 Flow 模板建 Phase）并绑定会话焦点。

    传完整文本：_ensure_story 内部 title 截断摘要 + content 存原文；
    flow_name 透传给 _ensure_story（自动创建即按模板建 Phase）。
    """
    story_id = _ensure_story(text, user_id, chat_id, flow_name=flow_name)
    if story_id:
        _bind_session_story(chat_id, user_id, story_id)
    return story_id


def _notify_story_auto_created(chat_id: str, story_id: str) -> None:
    """自动新建 Story 后框架层第一时间发消息告知用户 · Notify user on auto-created story.

    **卡片优先**（依据：生命周期通知改卡片）：蓝色「需求已创建」卡，
    字段只有「流程 / 下一步」，底部 note 记「操作人：自动创建 · 操作时间」。
    卡片发不出去（适配器没有富形态入口 / 发送失败 / 去重窗口内已发过……前两者）
    ⇒ **回落**既有文本框架事件（``kind=framework_event`` ⇒ post+md），消息绝不丢。

    文案按规范 §三 补齐**四要素**（文本回落仍要能独立读懂）：① 发生了什么
    ② 关键事实（名称 / 流程 / 阶段数）③ ⚠️ 影响（已接管本会话焦点）④ 你可以。

    不依赖 agent 自觉；异步发送不阻塞主流程。
    仅自动新建触发；复用 existing / confirm 场景由调用方控制不调用本函数。
    """
    title = "未命名需求"
    flow_line = ""
    flow_name = ""
    phase_count = 0
    first_phase = ""
    try:
        story = flow_db.get_issue(story_id)
        if story is not None and story.title:
            title = story.title
        # 关键事实：执行流程名 + 阶段数；未指定 Flow ⇒ 卡片显示「自定义」
        flow_name = (story.flow if story is not None else "") or ""
        if not flow_name:
            flow_line = reporter.locales.t("story.auto_created_no_flow")
        else:
            try:
                phases = flow_db.get_story_phases(story_id)
                phase_count = len(phases)
                first_phase = (
                    str(getattr(phases[0], "title", "") or "").strip() if phases else ""
                )
            except Exception:
                phase_count = 0
            flow_line = reporter.locales.t(
                "story.auto_created_flow", flow=flow_name, phases=phase_count
            )
    except Exception:
        pass
    form = story_card.created_form(
        title=title,
        story_id=story_id,
        flow=flow_name,
        phases=phase_count,
        first_phase=first_phase,
        operator=story_card.OPERATOR_AUTO,
        locale=reporter.locales.lang,
        agent=getattr(reporter, "agent", "") or "",
    )
    if _deliver_story_card(
        chat_id, form, event=story_card.EVENT_CREATED, story_id=story_id
    ):
        return
    # 卡片没发出去 ⇒ 回落文本框架事件（同一投递层，形态 post+md）
    msg = reporter.locales.t(
        "story.auto_created",
        title=title,
        story_id=story_id,
        flow_line=flow_line,
    )
    _deliver_out(chat_id, msg, kind=KIND_FRAMEWORK_EVENT)


def _build_story_confirm_prompt(current_story_id: str, new_flow: str) -> str:
    """构建 done 焦点 + 新 Flow 唯一命中时的确认提示 · Build confirm prompt.

    Agent 必须反问用户，不自动建/复用 Story（docs/design/flow-engine.md）。
    """
    try:
        story = flow_db.get_issue_opt(current_story_id)
        story_label = f"{story.title} ({current_story_id})" if story else current_story_id
    except Exception:
        story_label = current_story_id
    return (
        "【⚠️ 当前 Story 已完成 — 请先确认用户意图】\n"
        f"当前焦点 Story `{story_label}` 已处于「已完成」状态"
        "（resolved = 执行完成、等待验收；done = 历史完成），新消息唯一命中了新 Flow。\n"
        "你不能直接创建新 Story，也不能复用已完成的故事。\n"
        "请向用户反问：\n"
        "「当前 Story 已完成。你是要：\n"
        "  ① 归档当前 Story 并开新任务？\n"
        "  ② 继续讨论当前 Story（复盘/补充）？」\n"
        "若用户选 ①：先调 story_archive(story_id='<当前story_id>') 归档并解绑焦点，"
        "再 story(action='create', entity='story', title='<新任务一句话摘要>', flow='<new_flow>') 创建新 Story，"
        "然后 story(action='bind', story_id='<新story_id>') 绑定会话，最后按流程执行。\n"
        f"若用户选 ②：保持当前 Story 焦点，继续讨论/复盘/补充，不创建新 Story。\n"
        f"（本次命中的新 Flow：{new_flow}）"
    )


def _build_low_confidence_confirm_prompt(run_flow_matches, story_id: str) -> str:
    """低置信命中 → 反问确认提示 · Low-confidence confirmation prompt (R2/R3)。

    与 ``_build_story_confirm_prompt``（done 焦点）区分：这里 Story 容器**已经建好**，
    要问的是「要不要按命中的 Flow 开工」—— 因为模式匹配只是**猜测**（低置信命中）。
    裸容器 + 反问 = 误判成本从「建错一整套阶段 + 焦点错位」降到「一条待确认消息」。
    """
    flow = run_flow_matches[0].rule.target if run_flow_matches else ""
    desc = ""
    hit = ""
    if run_flow_matches:
        raw_desc = run_flow_matches[0].rule.description or ""
        desc = raw_desc.split("—")[0].strip() if "—" in raw_desc else raw_desc
        hit = getattr(run_flow_matches[0], "matched_text", "") or ""
    lines = [
        "【⚠️ 关键词命中但置信不足 — 请先向用户确认】",
        f"本条消息只是**模式匹配**命中了 `{flow}`（{desc}）的触发词，"
        "系统**没有**直接开工（未建阶段、未绑定流程）。",
    ]
    if hit:
        lines.append(
            f"命中片段：「{hit}」—— 若它只是专名/定语的一部分（如「…智能体框架的项目」），"
            "请按用户真实意图处理，不要当成「造智能体」。"
        )
    lines += [
        f"✅ Story 容器已自动建好（story_id: {story_id}，裸容器，尚未绑定 Flow）。",
        "",
        "本轮只做澄清，不要开始执行任何流程步骤：",
        f"1. 用一句话向用户说明「命中了 {flow}，但不确定是不是你要的」，并反问是否按 `{flow}` 开工；",
        f"2. 用户确认 → story(action='create', entity=\"story\", title=\"<任务一句话摘要>\", flow=\"{flow}\") "
        "创建带模板 Story，再 story(action='bind', story_id='<新 story_id>') 切换焦点，然后按该流程执行；",
        "3. 用户否认/改口 → 按用户真实意图处理；这个裸容器用不上就 story_archive 归档（避免焦点错位）。",
        "不要擅自开始任何流程，等用户明确答复。",
    ]
    return "\n".join(lines)


def _flow_summary_for_hook(rule) -> str:
    """把 Flow 技能 description 收敛成一段可读摘要（供 hook 提示）。

    ``FlowRule.description`` 的来源是 SKILL.md frontmatter 的 ``description``，
    它就是该流程的**人类可读摘要**（如「5 阶段编程管线…」）。这里只做空白归一
    与长度保护，不另造第二份摘要：摘要失真会让模型绑错流程。
    """
    desc = " ".join((getattr(rule, "description", "") or "").split())
    if not desc:
        return "（该流程未提供摘要）"
    if len(desc) > 500:
        desc = desc[:500].rstrip() + "…"
    return desc


def _build_story_hook_prompt(run_flow_matches) -> str:
    """关键词命中 → **提醒模型判断**，不创建需求 · Story-creation hook prompt.

    关键词扫描只提供「可能相关」的线索，不足以替用户建单。这里把命中候选和
    判断边界原样交给大模型：动作指令 / 闲聊 / 已有任务 → 不建；只有明确的
    「新建/开工」需求才创建。这样误命中最多多一段提醒，不会多出一个 Story。

    **明确匹配**（唯一候选且不是弱信号）时，把该 Flow 的摘要一并交给模型参考；
    创建时用一次 ``issue(create, flow=...)`` 同时建需求单与该 Flow 的阶段，
    不先建裸需求再绑流程。多候选 / 弱信号 / 意图不明时，先让模型与人类核对
    要绑哪个 Flow，确认后再创建。
    """
    total = len(run_flow_matches or [])
    unique_clear = bool(total == 1 and not getattr(run_flow_matches[0], "low_confidence", False))

    lines = [
        "【🔔 Flow Hook — 关键词命中，系统未创建需求】",
        "本条消息命中以下流程触发词，但这**只是候选线索，不是开工指令**：",
        "",
    ]
    for i, fm in enumerate(run_flow_matches, 1):
        summary = _flow_summary_for_hook(fm.rule)
        hit = getattr(fm, "matched_text", "") or ""
        suffix = f"（命中片段：「{hit}」）" if hit else ""
        lines.append(f"{i}. `{fm.rule.target}`{suffix}")
        lines.append(f"   流程摘要：{summary}")

    if unique_clear:
        target = run_flow_matches[0].rule.target
        lines += [
            "",
            f"✅ **明确匹配：`{target}`**（唯一候选，且不是弱信号）。",
            "若用户这句话确实是要新建/开工，按下面的一次创建规则执行；"
            "摘要只用于判断绑定哪个流程，不代表本轮已经开工。",
        ]
    else:
        lines += [
            "",
            "⚠️ **候选不唯一或信号偏弱，不能视为明确匹配。**",
            "先不要创建任何需求；请把上面的候选与摘要交给用户核对，"
            "问清楚「这次要按哪个 Flow？」，用户确认后再创建。",
        ]

    lines += [
        "",
        "⚠️ **不要因为关键词命中就直接创建需求，也不要自动开始流程。**",
        "请按用户这句话的真实意图判断：",
        "- 归档 / 删除 / 查看 / 查询 / 继续当前任务 / 闲聊 → 直接用对应工具或正常回答，**不建需求**；",
        "- 用户明确要求「新建 / 开工 / 按某流程做」，且已明确匹配 → **一次调用** "
        "`issue(action='create', entity='story', title='<一句话摘要>', flow='<流程名>')`。"
        "这个调用会**同时创建需求单与该 Flow 的实例/阶段**；不要先建裸需求再 `flow_bind`，"
        "也不要计划第二次创建；",
        "- 多个候选 / 弱信号 / 用户没说清要按哪个流程 → **先不创建**，"
        "把候选与摘要列给用户核对，确认 Flow 后再用上面的方式一次创建；",
        "- 拿不准用户是否要新建 —— 先用一句话问用户"
        "「你是要新建这个流程，还是只是处理当前任务？」，等答复再动。",
        "注意：当前会话可能没有绑定需求；不要假设已有 Story，也不要为「归档」这类动作补建新需求。",
    ]
    return "\n".join(lines)


def _inject_flow_context(instruction, story_id, workspace_path):
    """Inject Flow Story context into a flow instruction."""
    phases = flow_db.get_story_phases(story_id)
    phase_list = "\n".join(f"  {p.sequence}. [{p.status}] {p.title}" for p in phases)
    return (
        f"【📋 Flow Story — 已自动创建】\n"
        f"story_id: {story_id}\n"
        f"workspace: {workspace_path}\n\n"
        f"## 阶段列表\n{phase_list}\n\n"
        f"## 操作方式\n"
        f"- report_progress / advance_phase / complete_story\n\n"
        f"{instruction}"
    )


def _build_flow_selection_prompt(run_flow_matches, story_id: str = "", story_auto_created: bool = False):
    """多 Flow 命中时生成意图澄清提示，让 Agent 反问用户选择，而非同时执行多个流程。

    选择 prompt 通过 user 消息前缀强注入（Zone 2 易被忽略），并明确：
    - 本轮只澄清，不执行任何流程步骤
    - 用户选定后 issue(action='create', entity="story", flow="<所选>") **一次创建**
      需求单与该 Flow 的阶段（hook 模式不再自动建容器；只有已有焦点时才复用 story_id）
    """
    lines = [
        "【⚠️ 检测到多个可能的 Flow — 请先澄清用户意图】",
        "当前消息同时命中了以下 Flow，你不能同时执行多个流程：",
        "",
    ]
    for i, fm in enumerate(run_flow_matches, 1):
        summary = _flow_summary_for_hook(fm.rule)
        lines.append(f"{i}. `{fm.rule.target}`")
        lines.append(f"   流程摘要：{summary}")
    lines.append("")
    if story_id:
        if story_auto_created:
            lines.append(
                f"✅ Story 容器已自动建好（story_id: {story_id}，裸容器，尚未绑定 Flow）。"
                "用户选定 Flow 后：issue(action='create', entity=\"story\", title=\"<任务一句话摘要>\", "
                "flow=\"<所选 Flow>\") **一次创建**带流程的 Story（含阶段），"
                "再 issue(action='bind', story_id='<新 story_id>') 切换焦点，然后按所选 Flow 执行。"
            )
        else:
            lines.append(
                f"（当前会话已有 Story 容器：{story_id}。若用户选定 Flow 开始新任务："
                "issue(action='create', entity=\"story\", title=\"<任务一句话摘要>\", flow=\"<所选 Flow>\") "
                "**一次创建**带流程的 Story（含阶段），再 issue(action='bind', story_id='<新 story_id>') 切换焦点。）"
            )
    lines.append("本轮只做澄清：请向用户反问确认想执行哪个 Flow，不要开始执行任何流程步骤。")
    lines.append("不要擅自开始任何流程，等用户明确选择后再继续。")
    return "\n".join(lines)


# ── 注入通道边界标记 · Injection-channel boundary markers ──────────────────
# 🔴 注入（→ 模型，强通道：user 消息前缀）与人看得到的出站通知（→ 人类，投递层）是
#    两条**独立通道**，文案键**永不复用**（AST 断言 tests/test_injection_channel_audit.py）：
#      出站 → 人 ：``_deliver_out(..., kind=...)``                    键位 ``commands.*``
#      注入 → 模型：``_build_injected_block`` ⇒ ``_prepend_user_message``  键位 ``inject.*``
#    注入块必须带**来源标记**：模型据此分清「系统说的」与「用户说的」——事故
#    （Story 建后 4 秒被归档）的根因之一正是注入块裸拼进 user 文本、又无标记，
#    系统给的上下文被模型读成了用户指令。参考 steer 的既有做法（loop.format_steer）。
#: locale 取不到时的兜底标记（与 zh 文案逐字一致；保证强注入通道永不静默失效）
_INJECT_MARKER_OPEN_FALLBACK = "【系统上下文 · 由网关注入，不是用户发言】"
_INJECT_MARKER_CLOSE_FALLBACK = "【系统上下文结束】"


def _inject_markers() -> tuple[str, str]:
    """取注入边界标记（``inject.*`` 文案）· Boundary markers for the injection block."""
    try:
        t = reporter.locales.t
        return t("inject.marker_open"), t("inject.marker_close")
    except Exception:
        return _INJECT_MARKER_OPEN_FALLBACK, _INJECT_MARKER_CLOSE_FALLBACK


def _inject_channel_note() -> str:
    """取注入通道说明（``inject.*``）· Channel note: this block is not the user speaking."""
    try:
        return reporter.locales.t("inject.channel_note")
    except Exception:
        return ""


def _build_injected_block(parts: list[str]) -> str:
    """把机制提示块包成**带来源标记的系统上下文块** · Wrap parts into a marked block.

    通道：注入 → 模型（随后由 ``_prepend_user_message`` 拼进 user 消息前缀，模型必见）。
    文案一律取自 ``inject.*`` —— **禁止**引用 ``commands.*``（那是给人看的）：
    两条通道的键永不复用（见 tests/test_injection_channel_audit.py）。
    """
    marker_open, marker_close = _inject_markers()
    note = _inject_channel_note()
    body = "\n\n---\n\n".join(parts)
    return f"{marker_open}\n{note}\n\n{body}\n{marker_close}"


def _build_story_bound_injection(story_id: str) -> str:
    """模型侧「已绑定 Story」事实行 · Model-facing binding fact line.

    与人类侧 ``commands.story_bound``（含「撤销入口」，发给人看）**语义不同 ⇒ 拆两条**：
    人类侧要告诉人怎么撤销；模型侧只陈述事实，并明确「用户没有要求归档/解绑」——
    绝不把「归档」写成系统建议的动作（事故诱因：「回复归档即撤销」被模型读成用户指令）。
    """
    status = ""
    try:
        story = flow_db.get_issue_opt(story_id)
        status = (getattr(story, "status", "") or "") if story is not None else ""
    except Exception:
        status = ""
    try:
        return reporter.locales.t("inject.story_bound", id=story_id, status=status)
    except Exception:
        return ""


# ── 复盘结论回注：学习复盘产物 ⇒ 智能体上下文（只 Top N）· Review-insight part ──
# 复盘（``gateway/learning_task.py``）的结论性条目此前**只发飞书给人看** ⇒ 智能体
# 自己拿不到任何一条（「复盘修好了也不会变聪明」）。本段把结论回注进**模型上下文**：
#
#   ✅ 只回注 **Top N**：矛盾 / 过时 / 建议（缺省 3 条）
#   🔴 **不**把整份报告塞进上下文 —— 那会污染上下文并稀释注意力
#   ✅ 通道 = **既有注入通道**（前缀 ⇒ ``_build_injected_block`` ⇒
#      ``_prepend_user_message`` ⇒ 注入留痕），**不另造第二套注入机制**
#
# 🔴 开关（约束「可开关 · 可摘除」）：``deployment.learning_review.inject_insights``
#    缺省开；显式 ``false`` ⇒ 本段完全不产出（回到接线前）。
#    ``deployment.learning_review.inject_top_n`` 控制回注条数（缺省 3）。
# 文案一律取自 ``inject.*``（**禁止**引用 ``commands.*``：那是给人看的）——
# 结构性断言见 tests/test_injection_channel_audit.py。
_REVIEW_INJECT_FLAG = "inject_insights"
_REVIEW_INJECT_TOP_N_KEY = "inject_top_n"
_REVIEW_INJECT_TOP_N_DEFAULT = 3
#: 单条建议的展示上限（收件箱已截断，这里再兜一层，防超长行撑爆注入块）
_REVIEW_ITEM_TEXT_LIMIT = 300


def _review_inject_settings() -> tuple[bool, int]:
    """读回注开关 + Top N · (enabled, top_n)。

    缺省 ``(True, 3)``；配置读不到 / 取值非法一律按缺省 —— 不因配置错误丢功能。
    """
    cfg: dict = {}
    try:
        raw = (_profile_config.get("deployment", {}) or {}).get("learning_review") or {}
        if isinstance(raw, dict):
            cfg = raw
    except Exception:
        cfg = {}
    enabled = bool(cfg.get(_REVIEW_INJECT_FLAG, True))
    try:
        top_n = int(cfg.get(_REVIEW_INJECT_TOP_N_KEY, _REVIEW_INJECT_TOP_N_DEFAULT))
    except (TypeError, ValueError):
        top_n = _REVIEW_INJECT_TOP_N_DEFAULT
    if top_n <= 0:
        top_n = _REVIEW_INJECT_TOP_N_DEFAULT
    return enabled, top_n


def _build_review_insight_injection(profile_id: str = "", *, limit: int = 0) -> str:
    """取复盘结论（Top N）并渲染成注入段 · Review-insight injection part.

    **取即消费**（``review_insight_inbox.take_pending``）⇒ 一批结论只回注一次，
    不会在之后每条消息里重复出现 —— 重复出现会立刻退化成噪声。
    没有待回注结论 / 任何异常 ⇒ 返回空串（不注入、不报错、不阻塞消息处理）。

    标题与脚注里**自带**「回注了几条 / 共几条 / 来源」：模型看到的这一段本身就是
    留痕（另有收件箱行与注入审计两条可查记录）。
    """
    try:
        from shepherd.gateway import review_insight_inbox as _inbox

        batch = _inbox.take_pending(
            profile_id or PROFILE,
            limit=limit or _REVIEW_INJECT_TOP_N_DEFAULT,
        )
    except Exception:
        return ""
    items = (batch or {}).get("items") or []
    if not items:
        return ""
    try:
        t = reporter.locales.t
        lines: list[str] = []
        for item in items:
            kind = str((item or {}).get("kind") or "")
            if kind == "contradiction":
                lines.append(
                    t("inject.review_item_contradiction", count=item.get("count", 0))
                )
            elif kind == "stale":
                lines.append(t("inject.review_item_stale", count=item.get("count", 0)))
            elif kind == "suggestion":
                text = str(item.get("text") or "").strip()
                if len(text) > _REVIEW_ITEM_TEXT_LIMIT:
                    text = text[:_REVIEW_ITEM_TEXT_LIMIT] + "…"
                if text:
                    lines.append(t("inject.review_item_suggestion", text=text))
        if not lines:
            return ""
        shown = len(lines)
        total = int(batch.get("total") or shown)
        body = [t("inject.review_insight_header", shown=shown, total=total)]
        body.extend(lines)
        body.append(
            t("inject.review_insight_footer", source=str(batch.get("source") or ""))
        )
    except Exception:
        return ""
    print(
        f"[review] 回注复盘结论 {shown}/{total} 条 -> 模型上下文 "
        f"(row={batch.get('id')} source={batch.get('source') or '-'})",
        flush=True,
    )
    return "\n".join(body)


# ── 汇总回合标记（docs/design/story-authority.md §6.2 / §6.3）──────────
#
# 唤醒本体 ⇒ 进入**汇总回合**：本体这一次处理的是**信息流**（结果 → 人类），
# 不是**动作流**（任务 → 产出）。⚠️ 它是**一次性临时态**（有明确的结束时刻，
# 见 §L2.7 的四条退出路径）—— 不是长期身份，所以术语统一用「回合」（Summarise
# Turn）而非「模式」；**已用「模式」命名的标识符 / locale 键不推翻**（对外行为
# 与既有接线逐字不变），但注释与日志一律按「回合」写。
#
# 🔴 本段是**软约束**的一半：把「这一轮只总结、不执行」**明确告诉**模型；
#    另一半（硬）是**工具集收窄**（``core/loop.py`` 置策略 ⇒ 写盘 / 执行 / 新派发
#    类工具在 schema 与执行面都不存在；**调度类除外** —— 给已有的、自己拥有的
#    Story 派活是本体的活）。两半**各自独立可关**（设计 §九 第 8 条）。
#
# 🔴 本块只**告知**本轮性质：不产生授权、不改变入站来源（它不是用户发言）。
#    与引用段 / 复盘结论段同一规约：文案取 ``inject.*``、经唯一入口
#    ``_prepend_user_message``、随注入块落**注入留痕**（tag=summary 可筛）。
#    结构性断言见 tests/test_injection_channel_audit.py。
#
# ⚠️ 本轮**只覆盖唤醒那一条**：回合开着时收到的**催**（对端消息）会在工具面按
#    「可调度、不执行」收窄（``summary_mode.on_inbound`` 的判定），但**不注入**本段
#    —— 那段文案自述「本条入站是分身干完活后的结论回注」，对一条「催」是**不实描述**；
#    被收窄的工具会当场给出归因（``tool.summary_mode_denied``），信息不丢。
#: locale 取不到时的兜底文案（与 zh 逐字一致；保证汇总模式的标记永不静默消失）
_SUMMARY_MODE_FALLBACK = (
    "【汇总模式 —— 只总结、不执行】本体被唤醒，是因为「有结果要处理」，"
    "不是「有活要干」。本条入站是分身干完活后的结论回注（署名 {by} · 锚点 {anchor}）。"
    "本轮只做三件事：① 收敛结果 ② 向用户汇报 ③ 决策下一步。"
    "不要下场执行（不写文件、不跑命令、不派发新任务、不建 Story）；要干活就派分身。"
)


def _build_summary_mode_injection(wake: dict) -> str:
    """构造「汇总模式」注入段（带唤醒事实）· Build the summary-mode injection part.

    带上**唤醒事实**（署名 / 锚点）：模型据此知道「这是谁干的活、为哪件事」，
    而不是把一条凭空出现的结论当成新任务（本次事故的形态）。

    取不到文案 ⇒ 用兜底常量（**强注入通道永不静默失效**，与边界标记同款纪律）。
    """
    by = str((wake or {}).get("by") or "-")
    anchor_kind = str((wake or {}).get("anchor_kind") or "")
    anchor = str((wake or {}).get("anchor") or "")
    anchor_text = f"{anchor_kind}:{anchor}" if anchor else "-"
    try:
        return reporter.locales.t("inject.summary_mode", by=by, anchor=anchor_text)
    except Exception:
        return _SUMMARY_MODE_FALLBACK.format(by=by, anchor=anchor_text)


def _summary_wake_from_raw(raw: dict) -> dict:
    """读「唤醒本体」的**框架标记** · Read the wake mark off the inbound payload.

    判据在**载荷**里（``summary_mode.WAKE_KEY``），不在提示词里，也不在工具参数里
    —— 因此模型改不了它（与 ``_flute_original`` 同一处置位：都是「这条消息
    **从哪来**」的进程级事实）。

    读不到 / 开关关 / 读取本身坏掉 ⇒ ``{}`` = **普通入站**（回到接线前形态）：
    不注入标记。绝不因为「判据层出问题」而把一条普通消息当成汇总模式。
    """
    try:
        from shepherd.flow import summary_mode as _summary

        if not _summary.enabled(PROFILE):
            return {}
        return _summary.wake_from_payload(raw)
    except Exception as exc:  # noqa: BLE001 - 判据层坏掉 ⇒ 按普通入站处理
        print(f"[summary-mode] ⚠️ 唤醒标记读取失败（本次按普通入站处理）: {exc}", flush=True)
        return {}


# 出站给人类的消息**一律不进模型**（通道分离，见上）；**唯一例外**是「人类显式引用了
# 那条系统消息」——那不是「系统往模型里塞内容」，而是「人类把系统消息作为讨论对象
# 带回模型」。因此引用段必须满足三条：
#   ① **标明角色**：被引用的是**系统消息**，不是用户发言 —— 否则模型会把
#      「🗂️ 已自动创建需求 … 若不需要：回复「归档」即撤销」读成自己的系统指令
#      （「建后 4 秒被归档」事故正是这个形态）。
#   ② 走注入通道规约：文案取 ``inject.*``、经唯一入口 ``_prepend_user_message``、
#      随注入块一起落**注入留痕**（可回放「当时模型看到了什么」）。
#   ③ 认不出来就降级：无 ``parent_id`` / 不在登记表里 / 已过期 ⇒ 静默按普通回复处理，
#      **不报错、不额外注入**。
# 判据的「登记表」由出站侧打标（投递层成功后登记 message_id，卡片 ①）：
# ``shepherd.gateway.system_message_log``。
#: 被引用系统消息原文的截断上限（与适配器 ``[引用]`` 同量级）
_QUOTED_SYSTEM_SNIPPET_LIMIT = 500
#: locale 取不到时的兜底文案（与 zh 逐字一致；保证引用段的角色标记永不静默消失）
_QUOTE_HEADER_FALLBACK = "【用户引用了一条系统消息 · 以下是被引用的系统消息原文，不是用户发言】"
_QUOTE_BODY_FALLBACK = "被引用（系统消息）：{text}"


def _quoted_system_message_id(raw: dict) -> str:
    """取「被引用系统消息」ID · Tagged quoted-message id (``""`` when none).

    判据（②）：``parent_id`` **存在** ∧ 被引用消息**在系统消息登记表里**（未过期）。
    其余情况一律返回 ``""`` ⇒ 调用方按普通回复处理，**不额外注入**。
    """
    try:
        ev = raw.get("event", {}) or {}
        parent_id = ((ev.get("message", {}) or {}).get("parent_id") or "").strip()
    except Exception:
        return ""
    if not parent_id:
        return ""
    try:
        from shepherd.gateway.system_message_log import is_system_message

        if not is_system_message(parent_id):
            return ""
    except Exception:
        return ""
    return parent_id


def _quoted_system_locale_text() -> tuple[str, str]:
    """取引用段文案（``inject.quote_*``）· Header + body template for the quote part."""
    try:
        t = reporter.locales.t
        return t("inject.quote_header"), t("inject.quote_body")
    except Exception:
        return _QUOTE_HEADER_FALLBACK, _QUOTE_BODY_FALLBACK


def _build_quoted_system_injection(message_id: str) -> str:
    """构造引用注入段（**带角色标记**）· Role-marked quoted-system injection part.

    只放**系统消息原文**：用户自己的话留在标记块之外（``_prepend_user_message``
    把用户原文逐字保留在末尾）—— 标记块自称「不是用户发言」，夹带用户原话即自相矛盾。
    文案一律取自 ``inject.*``（**禁止**复用 ``commands.*``，那是给人看的）。
    """
    try:
        from shepherd.gateway.system_message_log import lookup

        record = lookup(message_id)
    except Exception:
        record = None
    if not record:
        return ""
    text = str(record.get("snippet") or "").strip()
    if not text:
        return ""
    if len(text) > _QUOTED_SYSTEM_SNIPPET_LIMIT:
        text = text[:_QUOTED_SYSTEM_SNIPPET_LIMIT] + "…"
    header, body_template = _quoted_system_locale_text()
    try:
        body = body_template.format(text=text)
    except Exception:
        body = text
    return f"{header}\n{body}"


#: 注入留痕审计器（懒建）· Lazy audit logger for the injection channel.
_INJECTION_AUDIT: Any = None


def _injection_audit(chat_id: str, block: str, tag: str = "") -> None:
    """注入留痕：把**模型实际看到的注入块**落审计 · Audit sink for injections.

    与 ``_delivery_audit`` 对称：出站留痕记「人看到了什么」，注入留痕记
    「模型看到了什么」—— 注入通道的排查入口（「建后 4 秒被归档」这类事故就是
    靠 tool_audit + 日志拼出来的）。懒建审计器，失败静默（正常路径零 DB 开销）。

    ``tag``：注入来源标记（如 ``quote`` = 本轮含「人类引用系统消息」段）——
    让「当时模型看到了什么」在审计里**按来源可筛**。
    """
    global _INJECTION_AUDIT
    if _INJECTION_AUDIT is None:
        try:
            from shepherd.security.audit import create_audit_logger

            _INJECTION_AUDIT = create_audit_logger()
        except Exception as exc:
            print(f"[inject] ⚠️ audit init failed: {exc}", flush=True)
            return
    try:
        summary = f"target={chat_id} · chars={len(block or '')}"
        if tag:
            summary += f" · tag={tag}"
        _INJECTION_AUDIT.log_decision(
            session_id=chat_id or "gateway:injection",
            decision_type="prompt_injection",
            summary=summary,
            context_snapshot=(block or "")[:500],
        )
    except Exception as exc:
        print(f"[inject] ⚠️ audit log failed: {exc}", flush=True)


def _prepend_user_message(raw: dict, prefix_parts: list[str]) -> None:
    """把提示块拼进 user 消息前缀 · Prepend prompt parts to the user message.

    强注入通道：直接改写消息 content 顶层文本，模型必见（比 Zone 2 system
    prompt 中段可靠——代码注释自认 agent 常忽略 Zone 2）。
    强注入通道规约：多命中选择 prompt /
    确认式切换 / Story 上下文统一走此通道。

    消息类型统一处理：先按 message_type 提取原始文本（text / post / image …），
    再把 content 重写为 ``{"text": "<prefix>\\n---\\n<原文>"}`` 的 text 格式。
    - text 消息：直接改写 parsed["text"]（原逻辑等价）
    - post 富文本：提取 content 数组内全部文本后同样拼前缀，网关后续
      adapter.extract_message 按 msg_type=post 也能看到前缀（统一文本通道）
    失败静默：拿不到 content / 解析失败 → 不注入，不阻塞主流程。
    """
    if not prefix_parts:
        return
    try:
        ev_msg = raw.get("event", {}).get("message", {}) or {}
        content_str = ev_msg.get("content", "")
        if not content_str:
            return
        _msg_type = ev_msg.get("message_type", ev_msg.get("msg_type", "text"))
        _mentions = _feishu_build_mentions_map(raw.get("event", {}) or {})
        user_text = _feishu_extract_text(content_str, _msg_type, _mentions)
        parsed = {"text": "\n\n---\n\n".join(prefix_parts) + "\n---\n" + user_text}
        ev_msg["content"] = json.dumps(parsed)
        ev_msg["message_type"] = "text"
        ev_msg["msg_type"] = "text"
    except Exception:
        pass


# ── 硬超时：进展感知的等待 + 成果不丢弃 ────────────────────────────────────
# 事故（2026-09-19，PID 2263858）：一个**一直在推进**的长任务跑满墙钟
# gateway_timeout（600s）被掐 —— 掐断发生在 turn 41 已产出 1052 字最终回复、
# 且该回复**已经发出**（投递层登记表 13:49:35 kind=response）之后 4 秒；
# 用户却还收到一条「处理超时（超过 600 秒），请重试。」（灰字）。
#
# 两个判据缺陷，本段一起修：
#   ① 判据是「墙钟总时长」，不区分「卡住」与「正常推进」⇒ 长任务必然撞线。
#      改成：`timeout` 只当「**连续无进展**的容忍窗口」，只要 loop 还在出
#      轮次/工具（进展时钟在动）就续期，直到 `hard_cap` 这个**绝对上限**。
#   ② 停止等待时**丢弃已完成的成果**。实际上 `with ThreadPoolExecutor` 退出会
#      等目标线程跑完（join）⇒ 异常抛出时 pipeline 早就结束了，成果就在
#      future 里 ⇒ 必须取出来交给调用方（`GatewayHardTimeout.result`）。
#      只停止「等」，不停止「用」。
# 设计：design-message-visual-tiers-v1.0 §二（整轮失败 = 框架事件）
# 硬超时（进展感知）设计：docs/design/gateway.md §六

#: 续期的**绝对上限**倍数 · Absolute-cap factor for progress-based extension.
#: 上限 = ``gateway_timeout × 本倍数``（例：600s ⇒ 最多 1800s）。
#: 存在的意义只有一个：**防无限跑**（一个永远在出轮次的任务不许占满网关）。
#: ⚠️ 刻意不做成配置项：本卡只修判据，加配置键要动 config_validator / 默认值
#: 单一真源 / 文档三处 —— 留作后续议题，先写常量并在此注明。
_GW_HARD_CAP_FACTOR = 3

#: 心跳间隔（秒）· Heartbeat interval.
#: 与「无进展窗口」无关：心跳只说明「这一轮还活着」，判据命中后只要 pipeline 还在跑
#: 就继续发（GitHub #532 ⇒ 判据命中不是停止心跳的理由，pipeline 真正结束才是）。
_HEARTBEAT_INTERVAL_SECONDS = 180


class GatewayHardTimeout(concurrent.futures.TimeoutError):
    """到达硬超时判据而**停止等待**整条 pipeline · Hard-timeout signal.

    身份仍是 ``concurrent.futures.TimeoutError``（Python 3.11+ 即内置
    ``TimeoutError``）⇒ 既有 ``except (TimeoutError, …)`` 调用方**一行都不用改**，
    只多带三个诊断/交付字段：

    - ``result``：停止等待时 pipeline **已产出**的结果（取不到给 ``None``）。
      线程池 join 之后 pipeline 必然已结束，所以这里通常不是 ``None`` ——
      调用方据此**交付已有成果**，而不是把整轮工作丢掉（缺陷②）。
    - ``reason``：``"stall"`` 连续无进展 ／ ``"hard_cap"`` 撞绝对上限 ／
      ``"timeout"`` 旧式墙钟超时（未开启进展感知的调用方）。
    - ``elapsed``：**整轮墙钟用时**（秒）—— ``_run_async`` 在线程池 join（pipeline
      真正结束）之后才测量（GitHub #532：判据命中 ⇒ 停止等待，但 pipeline 可能还在
      跑好几分钟；那一刻的读数 ≠ 整轮用时，不许当整轮用时告诉用户）。
    - ``criterion_elapsed``：判据命中（停止等待）那一刻的等待时长（秒）。
      ``_await_with_progress`` 抛出时两者相同；``_run_async`` 重新抛出时把
      ``elapsed`` 换成最终用时、把判据时刻留在本字段。
    """

    def __init__(
        self,
        message: str = "",
        *,
        reason: str = "timeout",
        result: Any = None,
        elapsed: float = 0.0,
        criterion_elapsed: float | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.result = result
        self.elapsed = elapsed
        self.criterion_elapsed = (
            float(elapsed) if criterion_elapsed is None else float(criterion_elapsed)
        )


def _await_with_progress(
    fut: "concurrent.futures.Future",
    *,
    started_at: float,
    stall_timeout: float,
    hard_cap: float,
    progress_stamp: Any,
) -> Any:
    """等 future 结束；**只要还有进展就续期**（缺陷①的判据实现）· Progress-aware wait.

    判据（别自行发挥）：

    - ``fut`` 已完成 ⇒ 直接取结果（哪怕刚好越过上限：**成果优先于判据**）
    - 连续 ``stall_timeout`` 秒**没有任何进展** ⇒ 判「卡死」⇒ 认输
    - 累计 ``hard_cap`` 秒 ⇒ 判「撞绝对上限」⇒ 认输（防无限跑）
    - 两次 tick 之间进展时钟有变化（loop 出了新轮次 / 执行了新工具）⇒ 续期

    Args:
        fut: 目标协程的 future（线程池里跑）。
        started_at: 本次等待起算时刻（``time.time()``）。
        stall_timeout: 无进展容忍窗口（= ``runtime.gateway_timeout``）。
        hard_cap: 绝对上限（= ``gateway_timeout × _GW_HARD_CAP_FACTOR``）。
        progress_stamp: 进展时钟回调 ``() -> float``，返回「最近一次有进展的时刻」；
            返回值**变化**即视为有进展。

    Raises:
        GatewayHardTimeout: 卡死 / 撞上限（``reason`` 区分；``result`` 空 —— 此刻
            pipeline 可能仍在跑，交付判据由调用方在 join 之后决定）。
    """
    _last_stamp = progress_stamp()
    while True:
        if fut.done():
            return fut.result()
        _elapsed = time.time() - started_at
        if _elapsed >= hard_cap:
            raise GatewayHardTimeout(
                f"absolute cap {hard_cap:g}s reached after {_elapsed:.0f}s",
                reason="hard_cap",
                elapsed=_elapsed,
            )
        try:
            return fut.result(timeout=max(0.0, min(stall_timeout, hard_cap - _elapsed)))
        except (concurrent.futures.TimeoutError, TimeoutError):
            _stamp = progress_stamp()
            if _stamp != _last_stamp:
                # 还在推进（新轮次 / 新工具）⇒ 续期，不掐
                _last_stamp = _stamp
                print(
                    f"[gateway] ⏱️ still progressing — extending wait "
                    f"(no-progress window {stall_timeout:g}s, "
                    f"elapsed {time.time() - started_at:.0f}s)",
                    flush=True,
                )
                continue
            raise GatewayHardTimeout(
                f"no progress for {stall_timeout:g}s",
                reason="stall",
                elapsed=time.time() - started_at,
            )


def _run_async(
    coro,
    timeout=30,
    heartbeat_chat_id=None,
    heartbeat_adapter=None,
    progress_stamp=None,
    hard_cap=None,
):
    """Run async coroutine in a dedicated thread with fresh event loop.

    lark_oapi calls on_msg from its event-loop thread, so we must create a
    *separate OS thread* with its own loop.  Using asyncio.run() instead of
    manual loop management — it correctly handles loop lifecycle in a new
    thread and avoids Python 3.11's nesting detection.

    🔴 会话上下文会**随线程一起交接**（Flute-10 · F1）：目标线程以调用线程的
    ``contextvars`` 快照启动（``copy_context()``）—— 调用方（消息处理线程）先
    调 ``self_guard.set_session(chat_id, …)``，执行线程内的 asyncio 任务 /
    ``asyncio.to_thread`` 即可读到**同一份**会话上下文（审批卡据此定位回会话）。
    没有这一步，工具执行与消息处理「写读不同线程」⇒ 上下文丢失 ⇒ 审批 fail-closed。

    If heartbeat_chat_id and heartbeat_adapter are provided, sends a progress
    message every 3 minutes — but only when no tool activity has occurred
    recently (tools are already visible to the user). 心跳**不随判据命中断**：
    判据只停止「等」，线程池 join 期间 pipeline 仍在跑（可能好几分钟）⇒ 心跳线程
    一直活到 pipeline 真正结束（GitHub #532）。

    ``progress_stamp``（可选）：进展时钟回调。**给了它** ⇒ ``timeout`` 的语义从
    「墙钟总时长」变为「**连续无进展**的容忍窗口」（见 :func:`_await_with_progress`），
    绝对上限取 ``hard_cap``（缺省 ``timeout × _GW_HARD_CAP_FACTOR``）。
    **不给** ⇒ 与改动前逐字一致（单次 ``result(timeout=…)``，只多一层
    :class:`GatewayHardTimeout` 包装 —— 它仍是 ``TimeoutError``）。

    ⚠️ 超时后**不再丢弃成果**：``with ThreadPoolExecutor`` 退出时会等目标线程
    跑完，因此抛出的 :class:`GatewayHardTimeout` 里带着 ``result``（= pipeline 已
    产出的结果）。调用方据此交付，而不是当「整轮失败」处理（卡片缺陷②）。
    抛出的 ``elapsed`` = **整轮墙钟用时**（join 之后才测）；判据命中时刻另记在
    ``criterion_elapsed``（GitHub #532）。
    """
    start_time = time.time()

    # 🔇 ``cot`` + 话题锚点 ⇒ 心跳也静默（设计「有话题锚点零输出」第 3 条）。
    #    判据必须在**调用线程**算：锚点是 ContextVar，心跳线程里读不到
    #    （它是新建线程，没有本回合的上下文快照）。``txt`` 模式恒 False
    #    ⇒ 心跳门禁逐字不变（群聊静默、私聊保留）。
    if (
        heartbeat_chat_id
        and heartbeat_adapter
        and feishu_cot.suppress_heartbeat(heartbeat_chat_id, agent=PROFILE)
    ):
        print(
            f"[feishu-cot] 🔇 有话题锚点 ⇒ 本轮不发心跳（chat={heartbeat_chat_id}）",
            flush=True,
        )
        heartbeat_chat_id = None

    # 🔴 会话上下文交接 · Hand the calling thread's context to the worker thread
    #    （Flute-10 · F1）：``contextvars`` **不会**自动跨
    #    ``ThreadPoolExecutor`` 的线程（Executor 线程以空上下文启动）。消息线程里
    #    ``sg_set_session(chat_id, …)`` 写入的会话上下文必须在这里**显式复制**，
    #    否则工具执行（另起线程 + 另起事件循环）读到的是空 ``chat_id``
    #    ⇒ 审批卡没有会话上下文 ⇒ 无从投递 ⇒ fail-closed（实测 12/12）。
    #    复制的是**当场快照**：执行线程内对上下文的改动不回流到调用线程，
    #    线程隔离（不串号）语义与 thread-local 时期逐字一致。
    _session_ctx = contextvars.copy_context()

    def _target():
        return _session_ctx.run(asyncio.run, coro)

    def _heartbeat():
        while not _hb_stop.wait(_HEARTBEAT_INTERVAL_SECONDS):
            # Check again: might have finished while waiting
            if _hb_stop.is_set():
                break
            # Skip if tool activity happened in last 2 minutes
            if time.time() - _last_activity < 120:
                continue
            elapsed = int((time.time() - start_time) / 60)
            # 工具进度：心跳「处理中…」保持 text 灰字（不升级形态）
            _deliver_out(
                heartbeat_chat_id,
                f"⏳ 处理中… {elapsed} 分钟",
                kind=KIND_TOOL_PROGRESS,
                adapter=heartbeat_adapter,
            )

    _fut: Any = None
    _raised: Any = None
    _hb: Any = None
    _reason = "timeout"
    _outcome: Any = None
    # 心跳线程的生杀开关：**pipeline 真正结束**（线程池 join 返回）才 set（GitHub #532）。
    # 判据命中只是「停止等待」，不是「整轮结束」——那段收尾时间（事故里 1084s）用户
    # 同样在看，心跳必须继续发。⚠️ 心跳跑在**独立守护线程**里而不是线程池：线程池
    # 退出要 join 所有 worker，心跳若在池里就会和 join 互等（或反过来被提前停）。
    _hb_stop = threading.Event()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            if heartbeat_chat_id and heartbeat_adapter:
                _hb = threading.Thread(
                    target=_heartbeat, name="feishu-heartbeat", daemon=True
                )
                _hb.start()
            _fut = pool.submit(_target)
            try:
                if progress_stamp is not None:
                    _outcome = _await_with_progress(
                        _fut,
                        started_at=start_time,
                        stall_timeout=timeout,
                        hard_cap=(
                            hard_cap
                            if hard_cap
                            else timeout * _GW_HARD_CAP_FACTOR
                        ),
                        progress_stamp=progress_stamp,
                    )
                else:
                    _outcome = _fut.result(timeout=timeout)
            except (concurrent.futures.TimeoutError, TimeoutError) as exc:
                _reason = getattr(exc, "reason", "timeout")
                _raised = exc
    finally:
        # 走到这里 = 线程池已退出（``shutdown(wait=True)`` 等目标线程跑完）
        # ⇒ pipeline 真正结束 ⇒ 心跳收工。等它在途投递落地（有界 1s，绝不拖住收尾）。
        _hb_stop.set()
        if _hb is not None:
            _hb.join(timeout=1.0)
    if _raised is None:
        return _outcome
    # ⚠️ 走到这里 = 线程池已退出（``shutdown(wait=True)`` **等目标线程跑完**）
    #    ⇒ pipeline 必然已结束 ⇒ 它的成果就在 future 里，**不是「丢在半路」**。
    #    ⇒ 停止的是「等」，不是「用」：把成果取出来交给调用方（卡片缺陷②）。
    _captured = None
    try:
        if _fut is not None and _fut.done() and _fut.exception() is None:
            _captured = _fut.result()
    except Exception:  # pragma: no cover - 取成果失败绝不再抛一次
        _captured = None
    # ``elapsed`` = **整轮墙钟用时**（pipeline 真正结束才测，GitHub #532）：
    # 判据命中时读到的是「停止等待那一刻」，事故里 1800s 被当成「整轮用时」，
    # 而整轮实际 2884s（剩下 1084s 在 join）。那个读数留在 ``criterion_elapsed``，
    # 两个数都如实带给调用方 —— 文案里「整轮用时」只能是前者。
    _criterion_elapsed = float(getattr(_raised, "elapsed", 0.0) or 0.0)
    _final_elapsed = time.time() - start_time
    if not _criterion_elapsed:
        _criterion_elapsed = _final_elapsed
    raise GatewayHardTimeout(
        str(_raised) if _raised else "hard timeout",
        reason=_reason,
        result=_captured,
        elapsed=_final_elapsed,
        criterion_elapsed=_criterion_elapsed,
    ) from _raised


# ── 收到消息回执策略（Typing reaction + ✅ 完成前缀 + 文本降级）──
# mode=reaction（默认）：先经 adapter.on_processing_start 探测加 Typing reaction
#   （成功会记入 _pending_reactions → core.process 内钩子再触发时按 message_id 去重，
#   不会双触发）；失败且 text_fallback=true → 降级发「⏳ 处理中...」文本
#   （任何失败场景用户都有「已收到」反馈）。
# mode=text：始终发文本（旧行为）；mode=none：静默。
def _send_ack_text(adapter, chat_id, t_fn) -> None:
    """发送文本降级回执（commands.processing），失败静默。

    经投递层出站（``kind=tool_progress`` ⇒ 保持 text 灰字，不升级形态）。
    """
    try:
        _deliver_out(
            chat_id,
            t_fn("commands.processing"),
            kind=KIND_TOOL_PROGRESS,
            adapter=adapter,
        )
    except Exception:
        pass


def _ack_processing(
    adapter, chat_id: str, message_id: str, t_fn, profile_config: dict
) -> None:
    """按 runtime.ack.mode 分发收到消息回执。"""
    try:
        ack_cfg = (profile_config.get("runtime") or {}).get("ack") or {}
    except Exception:
        ack_cfg = {}
    mode = ack_cfg.get("mode", "reaction")
    if mode == "none":
        return
    if mode == "text":
        _send_ack_text(adapter, chat_id, t_fn)
        return
    # mode == "reaction" — probe via the adapter hook (records into
    # _pending_reactions so the core.process start-hook dedupes).
    reacted = False
    if chat_id and message_id:
        try:
            _inbound = InboundMessage(
                platform="feishu",
                message_id=message_id,
                user_id="",
                chat_id=chat_id,
                chat_type="dm",  # 仅回执路径用 message_id，chat_type 不影响
                content="",
            )
            _run_async(adapter.on_processing_start(_inbound))
            reacted = message_id in getattr(adapter, "_pending_reactions", {})
        except Exception:
            reacted = False
    if not reacted and ack_cfg.get("text_fallback", True):
        _send_ack_text(adapter, chat_id, t_fn)


def _ack_inbound_from_raw(message_id: str, chat_id: str, sender: dict) -> InboundMessage:
    """构造最小 InboundMessage（超时/异常分支补 complete 用）。"""
    _uid = ""
    try:
        from shepherd.gateway.feishu_identity import resolve_sender as _resolve_sender

        _ident = _resolve_sender(sender)
        _uid = _ident.user_id
    except Exception:
        try:
            _uid = (sender or {}).get("sender_id", {}).get("open_id", "")
        except Exception:
            _uid = ""
    return InboundMessage(
        platform="feishu",
        message_id=message_id,
        user_id=_uid,
        chat_id=chat_id,
        chat_type="dm",  # 仅清理 reaction 用，chat_type 不影响
        content="",
    )


# ── 卡片回调共享后台 executor · Shared card-callback executor ──
# 对齐 Hermes `_submit_on_loop`（feishu.py L2570）：卡片回调内只做
# 解析 + 校验 + 调度，resolve 提交后台线程执行（fire-and-forget），
# 回调立即返回，避免 ws 事件循环被同步等待阻塞（秒级超时 + CLOSE-WAIT 根因）。
# 模块级单例，替代 `_run_async` 每次新建 ThreadPoolExecutor(2) 的卡片回调路径。
_CARD_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="card-cb"
)

# ── Sender name cache: open_id → display name ──────────────────────────
# 审批卡 decided_by 显示飞书名字（对齐 Hermes `_get_cached_sender_name`）：
# 消息事件解析 sender 时收集（on_msg / _handle_approval_engine_callback），
# `_display_name(open_id, chat_id)` 按三级链解析名字，末级是**掩码**（不回退 open_id）。
_sender_name_cache: dict[str, str] = {}


def _remember_sender_name(open_id: str, name: str) -> None:
    """收集 open_id → name 映射（空值忽略）."""
    if open_id and name:
        _sender_name_cache[open_id] = name


def _display_name(open_id: str, chat_id: str = "", *, deep: bool = True) -> str:
    """open_id → 显示名（缓存 → 人员库 → 掩码）· Resolve a human-readable name.

    链路（真源在 :func:`shepherd.gateway.people_lookup.display_name`）：

    1. 身份账本 ``account_bindings(feishu/open_id) → identities.display_name``（O(1)）；
    2. 进程内 ``_sender_name_cache``；
    3. ``chat_members_cache`` 主键读（``chat_id`` + ``open_id``，O(1)）；
    4. ``deep=True`` 时 ``people_lookup.resolve_person`` 里 ``matched_by == "open_id"``
       的那条 ``name``（**会扫 ``messages``**）；
    5. 掩码 ``ou_04b4…d07``（前 6 + ``…`` + 后 4）。

    🔴 **绝不回退完整 36 位 open_id**：那串东西对人不携带信息，还把卡片版面撑破；
       审计要精确回查请用 ``approval_requests.decided_by``（机器键）。
    🔴 ``deep=False`` 是**卡片回调同步路径**专用：只做进程缓存 + 成员缓存主键读，
       不扫 ``messages`` —— ws 回调必须立刻返回，无界增长的表不能挂在它上面。
    """
    return resolve_display_name(
        open_id, chat_id=chat_id, cache=_sender_name_cache, deep=deep
    )


def _get_allowed_users() -> set[str]:
    """读取审批操作授权 open_id 集合 · Authorized card-operator open_ids.

    来源 profile.yaml `deployment.feishu.allowed_users`（可选）。
    未配置 → 空集（默认放行，对齐 Hermes `_is_interactive_operator_authorized`：
    白名单为空时全部放行）；配置 → 仅白名单内 open_id 可操作（含 "*" 通配）。
    """
    try:
        raw = (
            _profile_config.get("deployment", {})
            .get("feishu", {})
            .get("allowed_users", [])
        )
        if not isinstance(raw, (list, tuple, set)):
            return set()
        return {str(u).strip() for u in raw if str(u).strip()}
    except Exception:
        return set()


def _is_operator_authorized(open_id: str) -> bool:
    """审批卡操作者授权检查 · Check whether card operator is authorized.

    对齐 Hermes `_is_interactive_operator_authorized`（feishu.py L2584）：
    - 空 open_id → 拒绝
    - 白名单为空（未配置）→ 放行
    - 白名单含 "*" → 放行
    - 否则仅白名单内 open_id 放行
    """
    normalized = str(open_id or "").strip()
    if not normalized:
        return False
    allowed = _get_allowed_users()
    if not allowed:
        return True
    return "*" in allowed or normalized in allowed


def _extract_callback_chat_id(raw: dict) -> str:
    """从回调事件提取 chat_id · Extract callback chat_id from raw event.

    飞书 card.action.trigger 回调的 chat 上下文在 `event.context.open_chat_id`；
    兜底读 `event.chat_id`（旧数据/测试构造）。
    """
    event = raw.get("event", {}) or {}
    ctx = event.get("context", {}) or {}
    return str(ctx.get("open_chat_id", "") or event.get("chat_id", "") or "")


def _run_resolve_background(callback, done_notify: dict | None = None) -> None:
    """后台线程执行引擎决策 + 回执 · Run approval resolve in background thread.

    fire-and-forget：提交给 _CARD_EXECUTOR，异常只记录不抛出（回调线程已返回）。

    ``done_notify`` 是验收通过（``done``）完成提示的信号（由验收卡回调线程从
    :func:`apply_acceptance_decision` 的结果里取回）—— 在 resolve 成功之后才投递。
    """
    try:
        asyncio.run(_resolve_approval_and_notify(callback, done_notify))
    except Exception as exc:
        print(f"[approval] background resolve failed: {callback.approval_id}: {exc}", flush=True)

def _handle_card_action(raw: dict) -> dict | None:
    """处理飞书授权卡按钮回调 · Handle Feishu approval card button callback.

    分发规则 · Dispatch:
    - value 含 `shepherd_action` → 通用审批引擎（approval/engine.py）→ 返回决策信息
    - 否则 → 旧 Story 删除审批逻辑（迁移前保持可用）→ 返回 None
    """
    action = raw.get("event", {}).get("action", {})
    value_raw = action.get("value", {})
    # 归一化 value：兼容 dict / JSON 字符串 / 飞书双重编码（复用适配器循环剥层，
    # json.loads 一层后可能仍是 str——剥到 dict 为止，不再打印 invalid value type 丢弃）
    value = FeishuApprovalAdapter._normalize_value(value_raw)
    if not isinstance(value, dict):
        print(f"[card_action] invalid value type: {type(value_raw).__name__}", flush=True)
        return None

    # ── 新分发：shepherd_action → 通用审批引擎 ──
    # 0.8.0 · #213：可记忆卡的 3 个批准动作 + 旧卡 approve/reject 都走引擎
    # （parse_callback 把 approve_once/session/always 译成 (approve, scope)）。
    shepherd_action = value.get("shepherd_action", "")
    approval_id = value.get("approval_id", "")
    if (
        shepherd_action
        in ("approve", "reject", "approve_once", "approve_session", "approve_always")
        and approval_id
    ):
        return _handle_approval_engine_callback(raw, approval_id)

    # ── 旧逻辑：Story 删除审批（迁移前保持可用） ──
    button = value.get("button", "")  # "approve" | "reject"
    chat_id = raw.get("event", {}).get("operator", {}).get("open_id", "")

    if not approval_id or button not in ("approve", "reject"):
        print(f"[card_action] missing approval_id or invalid button: {button}", flush=True)
        return None

    from shepherd.flow.db import (
        get_approval, update_approval_status, delete_issue, ensure_schema,
        get_issue,
    )
    ensure_schema()

    approval = get_approval(approval_id)
    if not approval:
        print(f"[card_action] approval not found: {approval_id}", flush=True)
        return None
    if approval.status != "pending":
        print(f"[card_action] approval already resolved: {approval_id} -> {approval.status}", flush=True)
        return None

    target_chat = approval.chat_id or chat_id

    if button == "approve":
        # 执行删除 · Execute deletion
        story_title = approval.story_id
        try:
            story = get_issue(approval.story_id)
            story_title = f"{story.title} ({approval.story_id})"
            existed = delete_issue(approval.story_id)
        except KeyError:
            existed = delete_issue(approval.story_id)
        update_approval_status(approval_id, "approved")
        msg = (
            f"✅ Story 已删除 · Deleted\n"
            f"**{story_title}**\n"
            f"approval_id: `{approval_id}`"
        )
    else:
        # 取消删除 · Cancel deletion
        try:
            story = get_issue(approval.story_id)
            story_title = f"{story.title} ({approval.story_id})"
        except KeyError:
            story_title = approval.story_id
        update_approval_status(approval_id, "rejected")
        msg = (
            f"❌ 已取消删除 · Canceled\n"
            f"**{story_title}** 保留未删除 · Story preserved\n"
            f"approval_id: `{approval_id}`"
        )

    # Send confirmation message
    if target_chat:
        # 框架事件：Story 删除审批已决议（持久状态变更）⇒ post + md
        _deliver_out(target_chat, msg, kind=KIND_FRAMEWORK_EVENT)
    return None


def _handle_approval_engine_callback(raw: dict, approval_id: str) -> dict | None:
    """通用审批引擎回调 · Handle generic approval engine callback (shepherd_action).

    对齐 Hermes `_on_card_action_trigger`（feishu.py L2528）：回调内只做
    解析 + 校验 + 调度 + 构建响应，全部同步快速操作；resolve 通过共享
    `_CARD_EXECUTOR` 后台异步执行（fire-and-forget），回调立即返回。

    返回决策信息 `{"decision": "approve"|"reject", "decided_by": str, "req": ApprovalRequest,
    "decided_at": str}` 供 `on_card_action` 构建 resolved card；
    校验失败返回 None（拒绝处理）。

    权限校验 · Permission checks:
    1. 操作者 open_id 授权（未授权点按钮 → 拒绝并记录）
    2. 回调 chat 与审批请求 chat 匹配（不匹配 → 拒绝）
    """
    # 审批时间 = **卡片回调到达时刻**（不是 DB 的 resolved_at）：在第一行取，
    # 后面解析/校验/调度耗时不会让时间漂移。
    callback_at = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    callback = feishu_approval_adapter.parse_callback(raw)
    if callback is None or callback.approval_id != approval_id:
        print(f"[card_action] approval callback parse failed: {approval_id}", flush=True)
        return None

    # 收集 operator name → 缓存（卡片回调 operator 若带 name 字段可直接取）
    operator = raw.get("event", {}).get("operator", {}) or {}
    _remember_sender_name(
        operator.get("open_id", "") or operator.get("user_id", ""),
        operator.get("name", ""),
    )

    # 权限校验 1：操作者 open_id 授权 · Operator authorization
    if not _is_operator_authorized(callback.decided_by):
        print(
            f"[card_action] unauthorized operator {callback.decided_by!r} for approval {approval_id}",
            flush=True,
        )
        return None

    # 权限校验 2：回调 chat 与审批请求 chat 匹配 · Chat match
    req = approval_engine.get(approval_id)
    if req is None:
        print(f"[approval] approval not found: {approval_id}", flush=True)
        return None
    if not req.is_pending():
        print(f"[approval] approval already resolved: {approval_id} -> {req.status}", flush=True)
        return None
    callback_chat = _extract_callback_chat_id(raw)
    if callback_chat and req.chat_id and callback_chat != req.chat_id:
        print(
            f"[card_action] callback chat mismatch for {approval_id} "
            f"(expected={req.chat_id}, got={callback_chat})",
            flush=True,
        )
        return None

    # 权限校验 3：验收卡只能由该 Story 的人类验收人点击
    #（owner 是执行 agent，不能点；其他人类也不能代点）
    if getattr(req, "action", "") == "story.complete":
        ctx_fn = getattr(req, "context_dict", None)
        ctx = ctx_fn() if callable(ctx_fn) else {}
        confirmer = str((ctx or {}).get("confirmer") or "").strip()
        if confirmer:
            # 绝对导入：脚本方式启动时 ``__package__`` 为空，相对导入必炸
            # （验收卡回调曾因此整条挂掉，见 issue #171）。
            from shepherd.gateway.feishu_identity import resolve_sender_id

            ident = resolve_sender_id(
                {"open_id": callback.decided_by}, allow_create=False
            )
            operator_uid = ident.uid or callback.decided_by
            if operator_uid != confirmer and callback.decided_by != confirmer:
                print(
                    f"[card_action] acceptance approver mismatch for {approval_id} "
                    f"(confirmer={confirmer}, operator={operator_uid})",
                    flush=True,
                )
                return None

    # 验收卡：先把决策落到生命周期状态，再 resolve 审批（卡片回执才不说空话）
    done_notify: dict | None = None
    if getattr(req, "action", "") == "story.complete":
        try:
            applied = story_flow_apply_acceptance_decision(req, callback.action)
        except Exception as exc:  # noqa: BLE001 - 卡片回调不得炸
            print(
                f"[card_action] acceptance apply failed for {approval_id}: {exc}",
                flush=True,
            )
            return None
        if not applied.get("ok"):
            print(
                f"[card_action] acceptance apply rejected for {approval_id}: "
                f"{applied.get('code')} {applied.get('message')}",
                flush=True,
            )
            return None
        # 完成提示信号**只回传给后台执行路径**（resolve 成功之后才发）：
        # 本回调线程只做解析/校验/调度，绝不在这里同步投递消息。
        signal = applied.get("done_notify")
        if applied.get("notify_done") and isinstance(signal, dict):
            done_notify = dict(signal)

    # fire-and-forget：提交后台线程执行 resolve；验收通过（done）时由后台在
    # resolve 成功之后再发完成提示（顺序 resolve → notice）。
    _CARD_EXECUTOR.submit(_run_resolve_background, callback, done_notify)
    # 0.8.0 · #213：回执状态句按**生效**作用域 —— 伪造 scope（不可记忆的卡点了
    # approve_always / 无 session id 点 approve_session）会被引擎降级成 once，
    # 卡片不能谎报「已记住」（§8.3 / §10.1：resolve 侧还会再判一次 eligible）。
    requested_scope = str(getattr(callback, "scope", "once") or "once")
    effective_scope = "once"
    if requested_scope != "once":
        # 与 engine.resolve 的 _grant_plan 同一套判据（只读预算，不落库）：
        # 不可记忆 / 无 pattern_key / profile 解析不到 / session 无 id ⇒ once。
        from shepherd.approval.engine import effective_scope_for

        context_text = str(getattr(req, "context", "") or "")
        if not context_text:
            ctx_fn = getattr(req, "context_dict", None)
            req_ctx = ctx_fn() if callable(ctx_fn) else {}
            try:
                context_text = json.dumps(req_ctx or {}, ensure_ascii=False)
            except (TypeError, ValueError):
                context_text = ""
        effective_scope = effective_scope_for(
            requested_scope,
            context_text=context_text,
            requester=str(getattr(req, "requester", "") or ""),
        )
    # 卡片回执上的审批人：**浅链**解析（缓存 + 成员缓存主键读，不扫 messages）。
    # 后台线程随后用深链解析**同一个名字**并落快照；浅链未命中 ⇒ 显示掩码，
    # 绝不放完整 open_id（审计用库里的机器键 decided_by）。
    return {
        "decision": callback.action,
        "decided_by": _display_name(
            callback.decided_by, getattr(req, "chat_id", "") or "", deep=False
        ),
        # 三段式：主体逐字留存要靠 req（缓存未命中时重建）+ 回执底部要审批时间
        "req": req,
        "decided_at": callback_at,
        "scope": effective_scope,
    }


async def _resolve_approval_and_notify(callback, done_notify: dict | None = None) -> None:
    """引擎决策 · Resolve approval via engine (receipt suppressed).

    v2: 决策结果通过卡片回调响应中的 resolved card 直接展示（build_resolved_card），
    不再发送额外复述消息。story_delete handler 的返回（rejected/deleted）仍会
    作为工具结果给 agent 汇报 — 那是 agent 层回复，保留。

    ``done_notify``（验收通过 ``done`` 的完成提示信号，由 :func:`_handle_approval_engine_callback`
    回传）：**在 resolve 成功之后**才投递 —— 顺序 resolve → notice，且投递发生在
    后台线程（不在卡片回调线程里阻塞）。投递失败只记日志，不影响验收结果。
    """
    req = approval_engine.get(callback.approval_id)
    if req is None:
        print(f"[approval] approval not found: {callback.approval_id}", flush=True)
        return
    if not req.is_pending():
        print(f"[approval] approval already resolved: {callback.approval_id} -> {req.status}", flush=True)
        return
    try:
        # 审批人显示名：**快照优先**（老行 decided_by_name 是空串 ⇒ 这里实时深链
        # 解析：缓存 → 成员缓存 → people_lookup → 掩码），与卡片回执同口径。
        # decided_by 仍是机器键，原样落库、不改写（审计精确回查靠它）。
        name = decided_by_display(
            callback.decided_by,
            getattr(req, "decided_by_name", "") or "",
            chat_id=getattr(req, "chat_id", "") or "",
            cache=_sender_name_cache,
            mask_fallback=False,
        )
        # 0.8.0 · #405：审批人规范身份解析（只读）——
        # open_id 只是证据：跟随显式身份链接归到规范人类 uid，落 decided_by_uid +
        # context.decided_identity 证据（fail closed：解析不到就 ''，不猜）。
        # 局部导入：本模块 import 期会起网关依赖，测试用 AST 提取本函数。
        from shepherd.approval.decider_identity import resolve_decider

        decider = resolve_decider(callback.decided_by, channel="feishu")
        # 0.8.0 · #213：作用域透传到引擎（resolve 侧再判 eligible / session id，
        # 伪造 scope 会被降级 once + grant_refused 审计）。
        scope = str(getattr(callback, "scope", "once") or "once")
        if scope not in ("once", "session", "always"):
            scope = "once"
        await approval_engine.resolve(
            callback.approval_id,
            callback.action,
            decided_by=callback.decided_by,
            decided_by_name=name,
            decided_by_uid=decider.uid,
            decided_identity=decider.as_evidence(),
            scope=scope,
        )
    except Exception as exc:
        print(f"[approval] resolve failed: {callback.approval_id}: {exc}", flush=True)
        return
    fresh = approval_engine.get(callback.approval_id)
    if fresh:
        print(
            f"[approval] resolved {fresh.id} -> {fresh.status} "
            f"(card updated, receipt suppressed)",
            flush=True,
        )
    # 完成提示：resolve 成功（审批行已是 approved）之后才发 —— 顺序 resolve →
    # notice。resolve 未成功 ⇒ 不发；投递失败只记日志，不影响已经落地的验收结果。
    if done_notify and getattr(fresh, "status", "") == "approved":
        try:
            _send_story_completed_notify(
                str(done_notify.get("story_id") or ""),
                {
                    "chat_id": str(done_notify.get("chat_id") or ""),
                    "confirmer": str(done_notify.get("confirmer") or ""),
                },
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响验收结果
            print(f"[story-notify] completed notice failed: {exc}", flush=True)


def on_card_action(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    """SDK 卡片回调处理器 · Feishu card.action.trigger event handler.

    之前 `card.action.trigger` 只写在 on_msg 的分支里，但 SDK 按事件类型分发，
    未注册的事件进不来 — 该分支是死代码。这里通过 register_p2_card_action_trigger
    正式注册，回调内复用 _handle_card_action 的处理逻辑。

    对齐 Hermes `_on_card_action_trigger`（feishu.py L2528）：回调内同步快速
    返回 `P2CardActionTriggerResponse`；审批分支返回更新后的卡片（resolved card，
    按钮移除 + 显示决策结果），resolve 已在后台线程 fire-and-forget 执行。
    """
    try:
        raw = json.loads(LarkJSON.marshal(data))
    except Exception:
        print("[card_action] failed to marshal card action payload", flush=True)
        return P2CardActionTriggerResponse()
    decision = _handle_card_action(raw)
    response = P2CardActionTriggerResponse()
    if decision:
        try:
            card = CallBackCard()
            card.type = "raw"
            card.data = feishu_approval_adapter.build_resolved_card(
                decision=decision["decision"],
                decided_by=decision["decided_by"],
                locale=feishu_approval_adapter.locales.lang,
                # 三段式：原文请求（缓存未命中时重建正文）+ 回调到达时刻
                req=decision.get("req"),
                decided_at=decision.get("decided_at", ""),
                action=getattr(decision.get("req"), "action", "") or "",
                # 0.8.0 · #213：生效作用域 ⇒ 决策状态句（once/session/always）
                scope=decision.get("scope", "once") or "once",
            )
            response.card = card
        except Exception as exc:
            print(f"[card_action] failed to build resolved card: {exc}", flush=True)
    return response


# ── Dedup: Feishu WebSocket delivers each message twice for reliability ──
# Layer 1: memory set (fast, per-process)
# Layer 2: SQLite persistent (survives restart)
# Layer 3: 5-min time window filter (catches re-delivery after restart)

import sqlite3 as _sqlite3

_seen_message_ids: set = set()
_in_flight_message_ids: set = set()  # 处理中消息（内存级，防同一进程内双投/并发）
_dedup_pending: list = []  # batch write buffer: [(message_id, platform, seen_at), ...]
_dedup_last_flush: float = time.time()
_DEDUP_BATCH_SIZE = 50
_DEDUP_FLUSH_INTERVAL = 30  # seconds
_DEDUP_TTL_SECONDS = 86400  # 24 hours
_dedup_ttl_last_clean: float = time.time()
_DEDUP_TTL_CLEAN_INTERVAL = 3600  # clean expired every hour

def _dedup_load_from_db(db_path: str) -> set:
    """Load existing message IDs from SQLite into memory set on startup."""
    try:
        conn = _sqlite3.connect(db_path)
        conn.row_factory = _sqlite3.Row
        rows = conn.execute(
            "SELECT message_id, platform FROM seen_message_ids"
        ).fetchall()
        conn.close()
        result = {(r["message_id"], r["platform"]) for r in rows}
        print(f"[dedup] loaded {len(result)} message IDs from {db_path}", flush=True)
        return result
    except Exception as e:
        print(f"[dedup] failed to load from {db_path}: {e}", flush=True)
        return set()

def _dedup_flush_batch(db_path: str) -> int:
    """Write pending message IDs to SQLite. Returns count written."""
    global _dedup_pending
    if not _dedup_pending:
        return 0
    try:
        conn = _sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executemany(
            "INSERT OR IGNORE INTO seen_message_ids (message_id, platform, seen_at) VALUES (?, ?, ?)",
            _dedup_pending,
        )
        conn.commit()
        n = len(_dedup_pending)
        _dedup_pending = []
        conn.close()
        return n
    except Exception as e:
        print(f"[dedup] flush error: {e}", flush=True)
        return 0

def _dedup_clean_ttl(db_path: str) -> int:
    """Remove message IDs older than TTL. Returns count deleted."""
    cutoff = time.time() - _DEDUP_TTL_SECONDS
    try:
        conn = _sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        cur = conn.execute("DELETE FROM seen_message_ids WHERE seen_at < ?", (cutoff,))
        conn.commit()
        deleted = cur.rowcount
        conn.close()
        if deleted:
            print(f"[dedup] TTL cleanup: removed {deleted} old IDs", flush=True)
        return deleted
    except Exception as e:
        print(f"[dedup] TTL cleanup error: {e}", flush=True)
        return 0

def _dedup_maybe_flush(db_path: str) -> None:
    """Flush pending batch if buffer is full or interval elapsed."""
    global _dedup_last_flush, _dedup_ttl_last_clean
    now = time.time()
    should_flush = (
        len(_dedup_pending) >= _DEDUP_BATCH_SIZE
        or (now - _dedup_last_flush) >= _DEDUP_FLUSH_INTERVAL
    )
    if should_flush:
        n = _dedup_flush_batch(db_path)
        if n:
            print(f"[dedup] batch flush: {n} IDs written", flush=True)
        _dedup_last_flush = now

    # Periodic TTL cleanup
    if (now - _dedup_ttl_last_clean) >= _DEDUP_TTL_CLEAN_INTERVAL:
        _dedup_clean_ttl(db_path)
        _dedup_ttl_last_clean = now

# Load persisted IDs into memory set at startup
_seen_message_ids = _dedup_load_from_db(RUNTIME_DB_PATH)


def _mark_processed(message_id: str, platform: str = "feishu") -> None:
    """处理完成后标记 seen 并持久化（供飞书重投去重）。

    关键修复（重启后消息接续）：
    - 旧逻辑：消息【收到时】即写入 seen_message_ids → 处理中断后重启，
      飞书重投被误判为重复 → 消息丢失。
    - 新逻辑：只有【处理完成】后才写入 seen_message_ids → 重启时 DB 里
      只有已处理完的消息，中断的消息重投后会被重新处理，会话接上。
    """
    if not message_id:
        return
    _dedup_key = (message_id, platform)
    _in_flight_message_ids.discard(_dedup_key)
    if _dedup_key in _seen_message_ids:
        return
    _seen_message_ids.add(_dedup_key)
    _dedup_pending.append((message_id, platform, time.time()))
    # 立即 flush，确保重启前已处理消息的 ID 一定落盘（防止重投重复处理）
    _dedup_flush_batch(RUNTIME_DB_PATH)
    # 触发 TTL 清理检查（pending 已空，不会重复 flush；仅按间隔清理过期 ID）
    _dedup_maybe_flush(RUNTIME_DB_PATH)


# ── 消息后台串行执行器 · Serial background message executor ──
# 对齐 Hermes `_submit_on_loop`（feishu.py L2300）：on_msg 收到消息立即提交
# 后台执行、立即返回，ws 事件循环（心跳/recv/重连）永不阻塞。
#
# 根因（第二轮）：上一轮只把 on_card_action 改 fire-and-forget（_CARD_EXECUTOR），
# on_msg 仍同步等待 `_run_async(gateway.process, timeout=_gw_timeout)`（最长 300s）。
# story_delete 审批等待期间整个 ws 事件循环线程被拖死 → ping_loop 停摆 →
# 飞书判定连接死 → CLOSE-WAIT + 重连失败 → 卡片回调超时。
#
# 串行性：单工作线程 + FIFO `queue.Queue`，消息按到达顺序逐条处理
# （单用户场景后续消息排队可接受；绝不阻塞 ws 事件循环）。
_MSG_QUEUE: "queue.Queue" = queue.Queue()
_MSG_WORKER: "threading.Thread | None" = None
_MSG_WORKER_LOCK = threading.Lock()
_MSG_SHUTDOWN_SENTINEL = None


def _start_msg_worker() -> None:
    """启动消息后台串行工作线程（幂等）· Start serial message worker (idempotent)."""
    global _MSG_WORKER
    with _MSG_WORKER_LOCK:
        if _MSG_WORKER is not None and _MSG_WORKER.is_alive():
            return
        _MSG_WORKER = threading.Thread(
            target=_msg_worker_loop,
            daemon=True,
            name="msg-worker",
        )
        _MSG_WORKER.start()


def _msg_worker_loop() -> None:
    """后台串行消费队列 · Consume queued messages serially in background thread.

    单条消息的异常不会杀死 worker：记录 traceback 后继续处理下一条。
    None sentinel 触发优雅退出（供 _shutdown_handler 调用）。

    每条消息处理前后各做一次任务状态收口（``_begin_task_state`` /
    ``_finish_task_state``）—— 前者让忙碌回执能看到进度，后者把**没来得及
    注入**的 steer 保底回队（绝不丢）。
    """
    while True:
        try:
            item = _MSG_QUEUE.get()
        except Exception:
            break
        if item is _MSG_SHUTDOWN_SENTINEL:
            _MSG_QUEUE.task_done()
            break
        try:
            raw, message_id, chat_id, sender = item
            _begin_task_state()
            _process_message(raw, message_id, chat_id, sender)
        except Exception:
            print("[msg-worker] unhandled error processing message", flush=True)
            import traceback
            traceback.print_exc()
        finally:
            # 收尾守卫：清理路径自身失败绝不杀 worker（不丢保底在 helper 内部）
            try:
                _finish_task_state()
            except Exception as exc:
                print(f"[steer] ⚠️ finish_task_state failed: {exc}", flush=True)
            _MSG_QUEUE.task_done()


# ── Steering：忙碌中注入 · Mid-turn steering (busy → inject) ──────────────
# 设计: docs/design/message-reliability.md（A 档排队感知回执 + B 档 steer 注入）
#
# Hermes 默认 interrupt —— 它是**并发**架构（每个 session 一个 running agent），
# 中断成本低；Shepherd 是**串行单 worker**，中断一个 turn = 卡住整个队列，
# 所以校准为 **steer 为主**：当前工具批次继续跑完，用户消息挂到下一轮
# tool_result 末尾（注入实现见 core/loop.py），不杀任务、不重放、有回执。
#
# A 档 = 保底：worker 忙碌时任何消息都**立即回执**（带 elapsed / iteration / tool）；
# B 档 = 核心：忙碌 + 普通文本 → 进 `_PENDING_STEER` 槽，等 loop 每轮取走注入。
# 图片/文件/命令/超长 → 不支持 steer，照旧排队（设计 §4.4 / §4.9）。
#
# 🔴 不丢：槽里没被取走的消息，在任务收尾时**回队**当下一轮处理
#    （A 异常崩溃同理 —— 槽清空 + 保底为下一条）。

#: 槽内条目 = ``(文本, 队列条目)``；队列条目形如 ``(raw, message_id, chat_id, sender)``。
_PENDING_STEER: list = []
#: 保护 ``_PENDING_STEER`` / ``_TASK_STATE`` / ``_WORKER_BUSY`` 的互斥锁
#: （ws 事件循环线程写入，msg-worker 线程的 agent loop 取走）。
_STEER_LOCK = threading.Lock()
#: 当前任务进度快照（供忙碌回执透传）：started_at / iteration / max_turns / tool / tools
#: ``tools`` = 本任务已执行的工具次数（loop 每次执行工具前上报一次工具名）
_TASK_STATE: dict = {
    "started_at": 0.0, "iteration": 0, "max_turns": 0, "tool": "", "tools": 0,
}

#: 进展时钟 · Progress stamp（**卡死判定的唯一硬证据**）
#: loop 每出一轮 / 每执行一个工具都会经 ``_task_progress_hook`` 刷新它；
#: 硬超时判据（``_await_with_progress``）据此区分「卡死」与「正常推进」——
#: 只有**连续 N 秒不动**才算卡死（docs/design/gateway.md §六 缺陷①）。
_LAST_PROGRESS_AT: float = 0.0


def _mark_progress() -> None:
    """刷新进展时钟 · Refresh the progress stamp.

    调用点：``_task_progress_hook``（loop 每轮 / 每次工具执行）+ 任务开工
    （``_begin_task_state``）。**无条件**刷新 —— 它是「这条 pipeline 还活着」
    的证据，不受「是否忙碌」影响。
    """
    global _LAST_PROGRESS_AT
    _LAST_PROGRESS_AT = time.time()


def _progress_stamp() -> float:
    """最近一次「有进展」的时刻 · Latest-progress timestamp (liveness signal)."""
    return _LAST_PROGRESS_AT


#: worker 是否**正在处理**某条消息（队列非空 ≠ 忙碌：当前条目已被 get 走）
_WORKER_BUSY = False

#: 可 steer 的消息类型（普通文本；图片/文件/卡片走排队）
_STEER_TEXT_TYPES = ("text", "post")

# ── C 档：显式中断（硬打断）· Explicit interrupt (hard stop) ──────────────
# 设计: docs/design/message-reliability.md §十二（中断：显式触发）
#
# 🔴 **只有显式意图才触发**：Shepherd 是串行单 worker，打断一个 turn 会**卡住整个
#    队列** ⇒ 默认打断的代价远高于 Hermes（并发架构，中断只影响单个会话）。
#    普通文本**一律不触发** —— 误杀长任务的代价比晚一点生效大得多。
#    （这条边界的断言锚点在 tests/test_run_feishu_interrupt.py）
# ⏱️ **freshness 窗口**（仿 Hermes 1 小时）：过期请求不生效 —— 防进程重启 / 长时间
#    挂起后误唤醒旧任务（一个陈旧的「停下」绝不该杀掉此刻正在跑的新任务）。
# 🔴 中断事件落 audit：请求 / 生效 / 过期 / 未及 四种结局都有记录。
#
# 中断与队列的交互（设计 §4.3 标注的风险点，此处写死语义）：
#   - 中断指令**被消费**（不入队、不重放）：它是一次性控制指令，不是待办内容。
#   - 作用域 = **当前 run**：用户说「停」停的是正在跑的那条，不追杀队列里的下一条
#     —— 队列继续正常消费（不卡死），这也是「中断不改变串行模型」的体现。
#   - 当前任务**半途结束**：只返回部分结果（已完成工具之后模型留下的文本），
#     剩余工作丢弃（不重跑、不排队）。

#: 显式中断命令（取首个词，可带参数与 ``@提及`` 后缀，如 ``/stop now``）
_INTERRUPT_COMMANDS = ("/stop", "/cancel")
#: 显式中断文本前缀（设计 §4.4「停 / 别做 / 先停」开头）
_INTERRUPT_PREFIXES = (
    "停下", "停一下", "停止", "先停",
    "别做", "先别做", "别继续", "不用做", "不要再做",
)
#: 「停」开头的**极短**消息（≤ 本长度）也算显式（「停！」「停」）——
#: 「停机维护窗口在哪？」这类普通句子不得触发（长度闸门就是为它设的）。
_INTERRUPT_BARE_STOP_MAX_CHARS = 4

#: 中断请求槽 · ``{"reason", "ts", "message_id", "chat_id"}`` 或 ``None``。
#: ws 事件循环线程写入；msg-worker 里的 agent loop 在检查点轮询读走。
_INTERRUPT_REQUEST: dict | None = None
#: 本次任务内中断检查点**实际生效**的次数（>0 ⇒ 任务是半途结束的，收尾要告知）
_INTERRUPT_HITS = 0
#: 网关侧中断审计落点（懒建：正常路径不碰 audit.db）· Lazy audit sink.
_INTERRUPT_AUDIT: Any = None

#: 回执发送线程池 —— 回执**绝不阻塞 ws 事件循环**
#: （CLOSE-WAIT 根因：ws 线程上任何同步等待都会拖死心跳/重连）。
_STEER_ACK_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="steer-ack"
)


def _begin_task_state() -> None:
    """标记 worker 开始处理一条消息 · Mark the worker busy + reset progress.

    同时**清掉上一条任务遗留的中断请求与计数**：中断的作用域是**当前 run**
    （用户说「停」停的是正在跑的那条，不追杀队列里的下一条）。
    """
    global _WORKER_BUSY, _INTERRUPT_REQUEST, _INTERRUPT_HITS
    with _STEER_LOCK:
        _WORKER_BUSY = True
        _TASK_STATE["started_at"] = time.time()
        _TASK_STATE["iteration"] = 0
        _TASK_STATE["max_turns"] = 0
        _TASK_STATE["tool"] = ""
        _TASK_STATE["tools"] = 0
        _INTERRUPT_REQUEST = None
        _INTERRUPT_HITS = 0
    # 开工即视为「有进展」：硬超时的无进展窗口从开工起算，不从上一轮任务算
    _mark_progress()


def _finish_task_state() -> None:
    """收尾：清忙碌标记 + 清中断槽 + **未注入的 steer 保底回队** · Finish task.

    A 跑完（或崩溃）时槽里还剩的补充消息，说明**没来得及注入** ——
    回队当作下一条消息处理（「绝不丢」是硬约束，不依赖 loop 一定取走）。

    中断槽同步清空：没有生效的请求不跨任务遗留（+ freshness 窗口双保险）——
    陈旧的「停下」绝不该作用到下一条消息上。
    """
    global _WORKER_BUSY, _INTERRUPT_REQUEST
    with _STEER_LOCK:
        _WORKER_BUSY = False
        leftover = list(_PENDING_STEER)
        _PENDING_STEER.clear()
        _INTERRUPT_REQUEST = None
    for _text, _item in leftover:
        print(
            "[steer] pending mid-turn message was not injected → requeued "
            "as next message (no loss)",
            flush=True,
        )
        try:
            _MSG_QUEUE.put(_item)
        except Exception as exc:  # pragma: no cover - 回队失败只记日志
            print(f"[steer] ⚠️ requeue failed: {exc}", flush=True)


def _is_busy() -> bool:
    """worker 是否正在处理消息 · Whether the serial worker is mid-message."""
    with _STEER_LOCK:
        return _WORKER_BUSY


def _take_pending_steer() -> list:
    """取走槽内全部待注入消息（线程安全）· Drain pending steers."""
    with _STEER_LOCK:
        items = list(_PENDING_STEER)
        _PENDING_STEER.clear()
    return items


def _steer_provider() -> "str | None":
    """loop 每轮轮询：取走待注入消息并拼成一条 · Drain steers for injection.

    多条补充用 ``\\n`` 拼接（设计 §4.9「连发多条」）；取走即视为**已处理**
    —— 打 seen 标记防飞书重投后重复注入（不重放的对偶保证）。
    没有待注入消息时返回 ``None``（loop 不做任何事）。
    """
    global _last_activity
    items = _take_pending_steer()
    if not items:
        return None
    texts = []
    for _text, _item in items:
        texts.append(_text)
        try:
            _mark_processed(_item[1])  # 已注入 = 已处理，防重投重复注入
        except Exception:
            pass
    _last_activity = time.time()  # 用户有动作 → 心跳进度不必再补发
    print(
        f"[steer] 📨 draining {len(items)} pending message(s) for injection",
        flush=True,
    )
    return "\n".join(texts)


def _task_progress_hook(fields: dict) -> None:
    """loop 进度上报 → 任务状态快照（忙碌回执透传用）· Progress sink.

    只在 worker 忙碌时记（空闲时 loop 的进度无意义，也避免与下一条消息的
    初始状态竞争）。异常不外抛（上报失败绝不影响主流程）。

    ⚠️ **进展时钟无条件刷新**（``_mark_progress``）：它是硬超时判据区分
    「卡死」与「正常推进」的唯一证据 —— 只在忙碌时刷会让「开工前的那段」
    被误判成无进展（docs/design/gateway.md §六 缺陷①）。
    """
    _mark_progress()
    with _STEER_LOCK:
        if not _WORKER_BUSY:
            return
        for _key in ("iteration", "max_turns", "tool"):
            if _key in fields:
                _TASK_STATE[_key] = fields[_key]
        if fields.get("tool"):
            # 一次工具执行 = 一次带上工具名的上报（loop 在执行**前**上报工具名、
            # 批次跑完上报空串）⇒ 计数即「本任务已执行的工具次数」。
            _TASK_STATE["tools"] = int(_TASK_STATE.get("tools", 0)) + 1


def _busy_status_text() -> str:
    """当前任务状态文案 · Current-task status detail for the busy ack.

    形如 ``5 分钟，第 3/10 轮，正在执行: read_file``（英文同理）。
    状态快照来自 ``_TASK_STATE``（loop 通过 ``_task_progress_hook`` 上报）。
    """
    t = reporter.locales.t
    with _STEER_LOCK:
        started = _TASK_STATE.get("started_at", 0.0) or 0.0
        iteration = _TASK_STATE.get("iteration", 0)
        max_turns = _TASK_STATE.get("max_turns", 0)
        tool = _TASK_STATE.get("tool", "") or "-"
    elapsed_s = max(0.0, time.time() - started) if started else 0.0
    if elapsed_s >= 60:
        elapsed = t("commands.busy_elapsed_min", minutes=int(elapsed_s // 60))
    else:
        elapsed = t("commands.busy_elapsed_sec", seconds=int(elapsed_s))
    return t(
        "commands.busy_status",
        elapsed=elapsed,
        iteration=iteration,
        max_turns=max_turns,
        tool=tool,
    )


# ── 硬超时收尾：交付「已产出的成果」，而不是丢弃 ────────────────────────────
# docs/design/gateway.md §六 缺陷②。实测事故（PID 2263858）：turn 41 已产出 1052 字结论、
# 且该结论**已经发出**（投递层登记表 2026-09-19 13:49:35 kind=response），
# 4 秒后仍报了「处理超时，请重试」—— 判据停在「超时」两字上，没人看「成果」。
#
# 判据（纯函数，便于单测）：
#   产出 ∧ 已交付  ⇒ 框架事件（事实：结论已发出，**不再发第二遍**）
#   产出 ∧ 未交付  ⇒ 补发正文 + 一行「超阈」说明（成果不丢）
#   没有产出       ⇒ 框架事件（卡死 / 撞上限：如实说清 + 给出下一步）


def _task_facts() -> dict:
    """当前任务的事实行数据（轮次 / 已执行工具次数）· Task facts for the notice."""
    with _STEER_LOCK:
        return {
            "turns": int(_TASK_STATE.get("iteration", 0) or 0),
            "tools": int(_TASK_STATE.get("tools", 0) or 0),
        }


def _delivery_failed(result: dict) -> bool:
    """pipeline 自己报过投递失败？· Did the pipeline report a failed delivery?

    ``core.process`` 收尾时把投递层的失败逐条记进 ``result["warnings"]``
    （``Delivery failed: …``）。**这是「成果到底发出去没有」唯一可信的判据**：
    没有这条告警 ⇒ 已经发出去了 ⇒ 超时兜底**绝不能**再补发一遍（否则用户在同一
    轮里收到两份结论）。
    """
    for _w in (result.get("warnings") or []):
        if str(_w).startswith("Delivery failed"):
            return True
    return False


def _timeout_outcome(
    captured,
    *,
    t,
    seconds: int,
    elapsed: float,
    turns: int,
    tools: int,
    reason: str = "timeout",
    hard_cap: float | None = None,
    criterion_elapsed: float | None = None,
) -> "tuple[str, str]":
    """硬超时收尾要交付什么？· What to deliver when the hard timeout fires.

    Args:
        captured: ``GatewayHardTimeout.result`` —— pipeline 已产出的结果
            （列表，元素含 ``response`` / ``warnings``）；取不到给 ``None``。
        t: 文案函数（``reporter.locales.t``）。
        seconds: 配置的 ``gateway_timeout``（无进展容忍窗口）—— 只对 ``stall``
            判据成立。``reason == "hard_cap"`` 时命中阈值是绝对上限 ``hard_cap``
            （= ``gateway_timeout × _GW_HARD_CAP_FACTOR``，如 1800s 而非 600s），
            模板里打印的阈值必须是**真正命中的那个**（GitHub #532）。
        elapsed: **整轮墙钟用时**（秒）—— pipeline 真正结束后测量（GitHub #532：
            旧实现把判据命中时的读数当整轮用时，1800s 说成「整轮」实际 2884s）。
        turns / tools: 已跑轮次 / 已执行工具次数（四要素的「关键事实」）。
        reason: ``"stall"`` / ``"hard_cap"`` / ``"timeout"``。
        hard_cap: 绝对上限（秒）。``reason == "hard_cap"`` 时作为阈值打印。
        criterion_elapsed: 判据命中（停止等待）时刻的耗时（秒）；缺省 = ``elapsed``。

    Returns:
        ``(kind, text)`` —— ``kind`` 直接喂 :func:`_deliver_out`（**形态由投递层定**，
        本函数不选 msg_type）。
    """
    # 命中的阈值：撞绝对上限 ⇒ 打上限（1800s），不是 stall 窗口（600s）
    _threshold = int(seconds)
    if reason == "hard_cap" and hard_cap:
        _threshold = int(hard_cap)
    _elapsed = int(elapsed)
    _criterion = _elapsed if criterion_elapsed is None else int(criterion_elapsed)
    final_text = ""
    delivered = False
    for _r in (captured or []):
        if not isinstance(_r, dict):
            continue
        _resp = _r.get("response") or ""
        if not _resp:
            continue
        final_text = _resp
        if not _delivery_failed(_r):
            delivered = True

    if final_text and not delivered:
        # 成果在手上但没发出去（投递失败 / 被掐在投递前）⇒ 补发，成果不丢
        return KIND_RESPONSE, final_text + "\n\n" + t(
            "commands.hard_timeout_note", seconds=_threshold
        )
    if final_text:
        # 已经交付过 ⇒ 只报事实（框架事件），**不再发第二遍结论**
        return KIND_FRAMEWORK_EVENT, t(
            "commands.hard_timeout_event_delivered",
            seconds=_threshold,
            elapsed=_elapsed,
            criterion_elapsed=_criterion,
            turns=int(turns),
            tools=int(tools),
        )
    # 没有可交付的成果 ⇒ 区分「卡死」与「撞上限」，四要素说清
    _key = (
        "commands.hard_timeout_event_capped"
        if reason == "hard_cap"
        else "commands.hard_timeout_event_stalled"
    )
    return KIND_FRAMEWORK_EVENT, t(
        _key,
        seconds=_threshold,
        elapsed=_elapsed,
        criterion_elapsed=_criterion,
        turns=int(turns),
        tools=int(tools),
    )


def _message_text_and_type(raw: dict) -> "tuple[str, str]":
    """提取消息文本与类型（与 ``_process_message`` 同一提取路径）.

    ⚠️ 必须同源：否则会出现「回执说是文本可 steer，处理分支却当命令」的错位。
    """
    try:
        _ev_msg = raw.get("event", {}).get("message", {}) or {}
        _content_str = _ev_msg.get("content", "")
        _msg_type = _ev_msg.get("message_type", _ev_msg.get("msg_type", "text"))
        _mentions = _feishu_build_mentions_map(raw.get("event", {}) or {})
        return _feishu_extract_text(_content_str, _msg_type, _mentions), _msg_type
    except Exception:
        return "", ""


def _steerable_reason(text: str, msg_type: str) -> str:
    """判断能否 steer，返回**不能**的原因（空串 = 可以）· Steer eligibility.

    规则（设计 §4.4 / §4.9，别自行发挥）：
      - 非文本（图片/文件/卡片）→ 排队
      - 空文本 → 排队
      - 命令（``/`` 开头，含 ``/stop`` ``/new``）→ 排队（v1 不做 interrupt；
        命令必须走命令分支，绝不能当普通文本注入模型）
      - 单条超 :data:`_STEER_MAX_CHARS` → 排队
      - 槽内累积将超上限 → 排队（防上下文爆炸）
    """
    if msg_type not in _STEER_TEXT_TYPES:
        return "non_text"
    body = text or ""
    if not body.strip():
        return "empty"
    if body.lstrip().startswith("/"):
        return "command"
    if len(body) > _STEER_MAX_CHARS:
        return "too_long"
    with _STEER_LOCK:
        _pending_len = sum(len(_t) for _t, _ in _PENDING_STEER)
    # 拼接符（\n）只在槽里已有内容时占一个字符
    if _pending_len + len(body) + (1 if _pending_len else 0) > _STEER_MAX_CHARS:
        return "pending_full"
    return ""


def _send_busy_ack(chat_id: str, text: str) -> None:
    """异步发送忙碌回执（不阻塞 ws 事件循环）· Fire-and-forget busy ack."""
    if not chat_id or not text:
        return

    def _target() -> None:
        try:
            _deliver_out(chat_id, text, kind=KIND_TOOL_PROGRESS)
        except Exception as exc:
            print(f"[steer] ⚠️ busy ack send failed: {exc}", flush=True)

    try:
        _STEER_ACK_EXECUTOR.submit(_target)
    except Exception as exc:  # pragma: no cover - 线程池已关（关停中）
        print(f"[steer] ⚠️ busy ack dispatch failed: {exc}", flush=True)


# ── C 档：显式中断（实现）· Explicit interrupt ───────────────────────────
# 判定 / 登记 / 轮询 / 结局四件事，逐一对应设计 §4.2 C 档的四条要求。


def _interrupt_reason(text: str) -> "str | None":
    """显式中断意图判定 · Explicit interrupt intent (design §4.2 C / §4.4).

    命中返回原因字符串（进日志与审计），否则 ``None``。规则写死、不自行发挥：

      - 命令：``/stop`` ``/cancel``（可带参数 / ``@提及`` 后缀）
      - 文本以「停下 / 停一下 / 停止 / 先停 / 别做 / 先别做 / …」开头
      - **极短**（≤ :data:`_INTERRUPT_BARE_STOP_MAX_CHARS` 字）的「停…」（「停！」）

    🔴 普通文本**一律**返回 ``None`` —— 包括「别动骨架」（补充，走 steer）与
    「停机维护窗口在哪？」（问句，走 steer）。这条边界有专门断言，别放宽：
    误杀长任务的代价远大于晚一点生效。
    """
    body = (text or "").strip()
    if not body:
        return None
    _parts = body.split()
    head = _parts[0] if _parts else ""
    cmd = head.split("@", 1)[0].lower()
    if cmd in _INTERRUPT_COMMANDS:
        return "stop_command" if cmd == "/stop" else "cancel_command"
    for _prefix in _INTERRUPT_PREFIXES:
        if body.startswith(_prefix):
            return f"text_prefix:{_prefix}"
    if body.startswith("停") and len(body) <= _INTERRUPT_BARE_STOP_MAX_CHARS:
        return "text_prefix:停"
    return None


def _interrupt_audit(
    decision_type: str, summary: str, chat_id: str = "", detail: str = ""
) -> None:
    """中断事件落 audit（失败静默）· Audit sink for interrupt events.

    懒建审计器：**只有真的发生中断**才碰 audit.db（正常路径零开销、零回归）。
    ``session_id`` 取 chat_id —— 网关层中断没有 session 上下文，用会话标识保证
    审计行可追溯。任何失败只打日志，绝不影响中断主流程。
    """
    global _INTERRUPT_AUDIT
    if _INTERRUPT_AUDIT is None:
        try:
            from shepherd.security.audit import create_audit_logger

            _INTERRUPT_AUDIT = create_audit_logger()
        except Exception as exc:
            print(f"[interrupt] ⚠️ audit init failed: {exc}", flush=True)
            return
    try:
        _INTERRUPT_AUDIT.log_decision(
            session_id=chat_id or "gateway:interrupt",
            decision_type=decision_type,
            summary=summary,
            context_snapshot=detail,
        )
    except Exception as exc:
        print(f"[interrupt] ⚠️ audit log failed: {exc}", flush=True)


def _request_interrupt(reason: str, message_id: str = "", chat_id: str = "") -> None:
    """登记中断请求（线程安全）· Record an explicit interrupt request.

    ws 事件循环线程写入，msg-worker 里的 agent loop 在检查点轮询读走。
    ``ts`` 用于 **freshness 窗口**（见 :data:`_INTERRUPT_FRESHNESS_SECONDS`）。
    """
    global _INTERRUPT_REQUEST
    with _STEER_LOCK:
        _INTERRUPT_REQUEST = {
            "reason": reason,
            "ts": time.time(),
            "message_id": message_id,
            "chat_id": chat_id,
        }
    print(f"[interrupt] ⛔ explicit interrupt requested (reason={reason})", flush=True)
    _interrupt_audit(
        "interrupt_request",
        f"Explicit interrupt requested by user (reason={reason})",
        chat_id=chat_id,
        detail=f"message_id={message_id}",
    )


def _interrupt_provider() -> "str | None":
    """loop 检查点轮询：有生效中的中断请求则返回原因 · Interrupt poll.

    返回非空字符串 = 请求中断（loop 在下一个检查点退出并返回部分结果）；
    无请求 / 请求已过期 → ``None``。过期请求**顺带清除并落审计**：
    freshness 窗口防「重启 / 长时间挂起后误唤醒旧任务」。
    """
    global _INTERRUPT_REQUEST, _INTERRUPT_HITS
    with _STEER_LOCK:
        req = _INTERRUPT_REQUEST
        if not req:
            return None
        if time.time() - float(req.get("ts", 0.0)) > _INTERRUPT_FRESHNESS_SECONDS:
            _INTERRUPT_REQUEST = None
            _stale = req
        else:
            _INTERRUPT_HITS += 1
            _stale = None
    if _stale is not None:
        print(
            "[interrupt] ⚠️ stale interrupt request dropped "
            f"(freshness window {_INTERRUPT_FRESHNESS_SECONDS}s)",
            flush=True,
        )
        _interrupt_audit(
            "interrupt_stale",
            "Stale interrupt request dropped (freshness window expired)",
            chat_id=str(_stale.get("chat_id") or ""),
            detail=(
                f"reason={_stale.get('reason')} "
                f"age>{_INTERRUPT_FRESHNESS_SECONDS}s"
            ),
        )
        return None
    return str(req.get("reason") or "user_request")


def _interrupt_outcome() -> str:
    """本次任务的中断结局（并落审计）· Outcome of this task's interrupt request.

    - ``"honored"`` —— 请求在检查点生效（任务**半途**结束，只返回部分结果）
    - ``"pending"`` —— 请求登记了但没有检查点命中（任务恰好已跑完，来不及中断）
    - ``""``        —— 本次任务没有中断请求

    调用点在 `_process_message` 收尾处（`_finish_task_state` 清槽**之前**）——
    晚了就看不到结局了。
    """
    with _STEER_LOCK:
        _hits = _INTERRUPT_HITS
        _req = _INTERRUPT_REQUEST
    if _hits:
        _outcome = "honored"
    elif _req:
        _outcome = "pending"
    else:
        return ""
    _interrupt_audit(
        f"interrupt_{_outcome}",
        (
            f"Interrupt request honoured ({_hits} checkpoint(s) fired); "
            "task ended mid-way with a partial result"
            if _outcome == "honored"
            else "Interrupt request not honoured: the task had already finished"
        ),
        chat_id=str((_req or {}).get("chat_id") or ""),
        detail=str((_req or {}).get("reason") or ""),
    )
    return _outcome


# 注册进度上报（模块级，进程内一次）—— 忙碌回执的 iteration/tool 靠它透传。
_set_progress_hook(_task_progress_hook)


def _submit_msg(raw: dict, message_id: str, chat_id: str, sender: dict) -> None:
    """提交消息到后台串行队列（fire-and-forget）· Enqueue message for background processing.

    ws 事件循环线程只做「收事件 + 入队/注入」；业务处理在后台单工作线程串行执行。

    A 档（排队感知回执）：worker 忙碌 → **立即回执**（带当前任务状态），
    用户不必猜「消息收到没有 / 现在在干嘛」。
    B 档（steer 注入）：忙碌 + 普通文本 → 进 steer 槽，由 loop 注入正在跑的
    run（**不重放**为下一条）；图片/文件/命令/超长 → 照旧排队。
    C 档（显式中断）：忙碌 + **显式停止意图**（``/stop`` ``/cancel``「停…」开头）
    → 登记中断请求 + 立即回执；指令被消费（不入队、不重放）。
    """
    _start_msg_worker()
    item = (raw, message_id, chat_id, sender)

    # ── 群聊：按话题分 lane（同话题串行、不同话题并行）─────────────────
    # 群聊**不走** busy 回执 / steer 注入：串行队列的忙闲是**全局单例**状态
    # （``_TASK_STATE`` / ``_PENDING_STEER``），两条话题 lane 并行时它会串线
    # —— 宁可群聊没有「排队中」回执，也不让 A 话题的进度出现在 B 话题里。
    # 判据只看载荷（chat_type），DM 逐字走原路径。
    _lane_msg = (raw.get("event", {}) or {}).get("message", {}) or {}
    if str(_lane_msg.get("chat_type") or "") == "group":
        _policy = chat_policy.for_chat("group", chat_id)
        if _policy.session_scope == "topic":
            _topic = group_topic.topic_id_from_message(_lane_msg, "group") or message_id
        else:
            # session_scope: chat ⇒ 整群一个会话 ⇒ lane 也按群收敛（仍串行，不乱序）
            _topic = chat_id or "__group__"
        print(
            f"[group] lane submit topic={_topic[:16]}... id={message_id[:16]}...",
            flush=True,
        )
        _lane_state = _group_lanes().submit(_topic, item)
        # 排队可见性：不是「马上开跑」⇒ 登记 + 2.5s 定时器。
        # 等待不足 2.5s 就开跑时 `_run_group_item` 会先取消定时器 ⇒ 不出表情（防闪烁）。
        # 判定（started/running/waiting）与入队在同一临界区，这里只是消费返回值。
        if _lane_state != "started":
            print(
                f"[group] ⏸ queued state={_lane_state} id={message_id[:16]}...",
                flush=True,
            )
            try:
                queue_ack.note_queued(message_id, adapter, chat_id)
            except Exception:  # noqa: BLE001 - 回执失败绝不挡住消息处理
                pass
        return

    # 空闲 → 行为与改动前**逐字一致**（不入槽、不回执）
    if not _is_busy():
        _MSG_QUEUE.put(item)
        return

    text, msg_type = _message_text_and_type(raw)

    # ── C 档：显式中断（只有显式意图才触发；普通文本绝不打断）──
    # 中断指令**被消费**：不入队、不重放 —— 它是一次性控制指令，不是待办内容。
    # 立即回执（带当前任务状态），结局在任务收尾时由 `_interrupt_outcome` 再报一次。
    if msg_type in _STEER_TEXT_TYPES:
        _ireason = _interrupt_reason(text)
        if _ireason:
            _request_interrupt(_ireason, message_id, chat_id)
            _send_busy_ack(
                chat_id,
                reporter.locales.t(
                    "commands.busy_interrupting", status=_busy_status_text()
                ),
            )
            # 消费即打 seen：控制指令只认一次。不这样做的话，重启后平台重投的
            # `/stop` 会落到**新任务**上（正是 freshness 窗口要防的「误杀」）。
            try:
                _mark_processed(message_id)
            except Exception:
                pass
            return

    reason = _steerable_reason(text, msg_type)
    if not reason:
        # 竞态兜底：刚判定可 steer 时任务可能已收尾（收尾会清空槽）——
        # 在锁内复核忙碌标记，避免消息卡在槽里等下一个任务。
        with _STEER_LOCK:
            if _WORKER_BUSY:
                _PENDING_STEER.append((text, item))
            else:
                reason = "worker_idle"
        if not reason:
            print(
                f"[steer] 📨 accepted mid-turn message → pending injection "
                f"({len(text)} chars)",
                flush=True,
            )
            _send_busy_ack(chat_id, reporter.locales.t("commands.busy_steered"))
            return

    print(f"[steer] ⏳ busy → queued (reason={reason})", flush=True)
    _send_busy_ack(
        chat_id,
        reporter.locales.t("commands.busy_queued", status=_busy_status_text()),
    )
    _MSG_QUEUE.put(item)


def _stop_msg_worker() -> None:
    """优雅停止消息 worker（非阻塞）· Gracefully stop message worker (non-blocking).

    投递 None sentinel；不 join —— 信号 handler 里不能做可能阻塞的操作，
    3 秒兜底 os._exit(0) 会终止 worker。仅用于关停路径。
    """
    try:
        _MSG_QUEUE.put(_MSG_SHUTDOWN_SENTINEL)
    except Exception:
        pass
    # 群聊 lane 一并停收（已经跑起来的条目由 3 秒兜底 os._exit 收尾）
    try:
        if _GROUP_LANES is not None:
            _GROUP_LANES.shutdown(wait=False)
    except Exception:
        pass


#: ``/help`` 指令开关 · Toggle for the ``/help`` command.
#: 关掉 = 退回「没有 /help」的旧行为（消息继续走 Flow Enforcer + agent 循环）。
#: 连同本常量、下面那个分支、``gateway/commands.py`` 与注册表守卫测试一起摘除即完全还原。
_HELP_COMMAND_ENABLED = True


def _open_acceptance_card(chat_id: str, user_id: str, target_id: str) -> str:
    """人类说「验收」→ 发验收授权卡（只发卡，不替人做决定）.

    与 ``/archive`` 的授权卡同范式：卡片弹出后由人类点按钮；批准/打回由
    卡片回调落地。这里只负责把卡发到当前会话，并把人话结果返回给聊天。
    """
    t = reporter.locales.t
    try:
        from shepherd.flow.db import ensure_schema, get_issue_opt

        ensure_schema()
        story = get_issue_opt(target_id)
    except Exception as exc:  # noqa: BLE001 - 查库失败按发送失败告知
        return t("commands.accept_card_failed", error=str(exc))
    if story is None:
        return t("commands.story_not_found", id=target_id)

    story_flow_set_approval_context(chat_id, PROFILE)
    try:
        result = _run_async(
            story_flow_request_acceptance_card(target_id, story=story), timeout=30
        )
    except Exception as exc:  # noqa: BLE001 - 网络/审批库异常不炸消息线程
        return t("commands.accept_card_failed", error=str(exc))

    outcome = str(result.get("outcome") or "")
    if outcome == "sent":
        return t("commands.accept_card_sent")
    if outcome == "pending":
        return t("commands.accept_card_pending")
    if outcome == "already_done":
        return t("commands.accept_card_already_done")
    if outcome == "not_resolved":
        return t(
            "commands.accept_card_not_resolved",
            status=str(result.get("status") or "-"),
        )
    if outcome == "no_confirmer":
        return t("commands.accept_card_no_confirmer")
    if outcome == "no_channel":
        return t("commands.accept_card_no_channel")
    return t(
        "commands.accept_card_failed",
        error=str(result.get("error") or outcome or "unknown"),
    )


def _process_message(raw: dict, message_id: str, chat_id: str, sender: dict) -> None:
    """后台串行处理单条飞书消息 · Process one Feishu message in background worker.

    从 on_msg 剥离的完整业务管线（命令分支 + flow enforcer + gateway.process），
    在后台单工作线程按到达顺序串行执行。dedup 语义与硬超时处理保持原样：
    - 处理完成 → `_mark_processed`（seen + 落 DB，防重启后飞书重投重复处理）
    - hard timeout / 异常 → `_in_flight_message_ids.discard`（不标记 seen，
      飞书重投后重新处理，消息不丢失）
    """
    global _last_activity, _shutting_down
    _dedup_key = (message_id, "feishu")

    # Extract chat_id + text for processing
    # 平台消息统一提取：复用 feishu_adapter 的 _extract_text_from_content ——
    # 先判断 message_type（text/post/image/...），再按类型取文本。
    # 历史教训：这里曾手写 json.loads().get("text")，只支持 text 格式；
    # 用户经飞书富文本（post）发送时 text 为空 → flow scan 永不命中 → 不自动建 Story
    # （网关命令分支与 flow scan 必须与 gateway.process 内部
    #   adapter.extract_message 看到同一份文本）。
    text = ""
    try:
        _ev_msg = raw.get("event", {}).get("message", {}) or {}
        content_str = _ev_msg.get("content", "")
        _msg_type = _ev_msg.get("message_type", _ev_msg.get("msg_type", "text"))
        _mentions = _feishu_build_mentions_map(raw.get("event", {}) or {})
        text = _feishu_extract_text(content_str, _msg_type, _mentions)
    except Exception:
        pass

    # ── 身份：union_id 做身份、open_id 做路由（docs/design/unified-uid.md §六）──
    # 解析成功 ⇒ ``user_id`` 是 16 位 uid：会话 / 记忆 / Story 焦点 / 回执键一律用它；
    # ``open_id`` 只留在回发与 ``_display_name`` 缓存里。解析失败（未识别）⇒
    # ``user_id`` 回落 ``open_id`` —— 消息照常路由，绝不丢。
    try:
        from shepherd.gateway.feishu_identity import resolve_sender as _resolve_sender

        _identity = _resolve_sender(sender)
        user_id = _identity.user_id
        open_id = _identity.open_id
        if _identity.uid and open_id:
            # 双读期别名（只用于读历史焦点 / 历史绑定，绝不写）
            _identity_open_ids[_identity.uid] = open_id
    except Exception:  # noqa: BLE001 - 身份链故障不得挡住入站
        open_id = (sender or {}).get("sender_id", {}).get("open_id", "")
        user_id = open_id

    # ── /restart: trigger clean restart ──
    if text.strip() == "/restart":
        _shutting_down = True
        print(f"\n[restart] Gateway restart requested — profile: {PROFILE}", flush=True)
        # 通知 home_channel 正在重启（复用公共发送 helper，避免 token 获取 + 发送逻辑重复）
        _send_home_channel_text(reporter.locales.t("commands.restart_started"))
        # 延迟退出，给飞书 WS 足够时间 ACK 消息，避免重复投递
        _mark_processed(message_id)
        threading.Timer(1.0, lambda: os._exit(0)).start()
        return

    # ── /new command: force-end current session and unbind Story ──
    if text.strip() == "/new":
        if chat_id and user_id:
            try:
                # 群聊话题 = 会话边界 ⇒ /new 只结束**这个话题**的会话
                # （不按话题收窄会把同群其他人正在进行的对话一起掐掉）。
                # 私聊 / session_scope=chat ⇒ 空串 ⇒ 与接线前逐字一致。
                _new_topic = ""
                _msg_block = (raw.get("event", {}) or {}).get("message", {}) or {}
                if str(_msg_block.get("chat_type") or "") == "group":
                    if chat_policy.for_chat("group", chat_id).session_scope == "topic":
                        _new_topic = group_topic.topic_id_from_message(_msg_block, "group")
                _run_async(gateway.end_session(user_id, chat_id, topic_id=_new_topic))
            except Exception:
                pass
            old_story = _unbind_session_story(chat_id, user_id)

            # Reset flow instructions and context (prevent stale state from
            # coding-flow steps, module state, etc. leaking into new session)
            try:
                context_builder.set_flow_instructions("")
            except Exception:
                pass

            # Build enhanced /new feedback with model info + random tip
            model_name = _profile_config.get("model", {}).get("default", "unknown")
            provider = "deepseek"
            # 显示**解析后**的窗口（不是配置原值）：未声明时原值是 null，
            # 直接上屏会变成「上下文 nullK」—— 这里要说的是真正生效的那个数。
            _ctx_raw = _window.context_length
            if _ctx_raw >= 1024:
                context = f"{_ctx_raw // 1024}K"
            else:
                context = f"{_ctx_raw}"

            tip_keys = [f"commands.tip_{i}" for i in range(6)]
            tip_pool = [reporter.locales.t(k) for k in tip_keys]
            tip = random.choice(tip_pool)

            t = reporter.locales.t
            msg_parts = [
                t("commands.new_session"),
                t("commands.new_session_model", model=model_name),
                t("commands.new_session_provider", provider=provider),
                t("commands.new_session_context", context=context),
                "",
                t("commands.new_session_tip", tip=tip),
            ]
            if old_story:
                try:
                    from shepherd.flow.db import get_issue, ensure_schema
                    ensure_schema()
                    story = get_issue(old_story)
                    title = story.title if story else old_story
                except Exception:
                    title = old_story
                msg_parts.append("")
                msg_parts.append(t("commands.new_session_story_unbound", story_id=old_story))

            _deliver_out(chat_id, "\n".join(msg_parts), kind=KIND_RESPONSE)
        _mark_processed(message_id)
        return

    # ── /continue <story_id>: rebind session to Story（done 回顾 + archived reopen）──
    if text.strip().startswith("/continue"):
        t = reporter.locales.t
        parts = text.strip().split()
        if len(parts) >= 2:
            target_id = parts[1]
            try:
                from shepherd.flow.db import get_issue_opt, ensure_schema, reopen_story_detail
                ensure_schema()
                story = get_issue_opt(target_id)
                if story is None:
                    _deliver_out(chat_id, t("commands.story_not_found", id=target_id), kind=KIND_RESPONSE)
                elif story.status == "archived":
                    # archived → reopen：有主 Flow ⇒ in_progress；没有 ⇒ 待办（036 · 阶段 3.5）
                    detail = reopen_story_detail(target_id)
                    if detail["reopened"]:
                        _bind_session_story(chat_id, user_id, target_id)
                        # 框架事件：落到哪个状态就如实说哪个状态 + 重新绑定焦点
                        to_backlog = str(detail.get("new_status") or "") == "open"
                        _deliver_out(
                            chat_id,
                            t(
                                "commands.story_reopened_unbound"
                                if to_backlog
                                else "commands.story_reopened",
                                title=story.title, id=target_id,
                            ),
                            kind=KIND_FRAMEWORK_EVENT,
                        )
                    else:
                        _deliver_out(
                            chat_id,
                            t("commands.story_invalid", id=target_id, error="reopen failed"),
                            kind=KIND_RESPONSE,
                        )
                elif story.status == "done":
                    # done → 回顾模式：绑定焦点（可复盘/补充，焦点保持）
                    _bind_session_story(chat_id, user_id, target_id)
                    # 框架事件：接管本会话焦点（done 回顾模式）
                    _deliver_out(
                        chat_id,
                        t("commands.story_resumed_done", title=story.title, id=target_id),
                        kind=KIND_FRAMEWORK_EVENT,
                    )
                else:
                    _bind_session_story(chat_id, user_id, target_id)
                    # 框架事件：绑定/接管本会话焦点
                    _deliver_out(
                        chat_id,
                        t("commands.story_bound", title=story.title, id=target_id, status=story.status),
                        kind=KIND_FRAMEWORK_EVENT,
                    )
            except Exception as e:
                _deliver_out(chat_id, t("commands.story_invalid", id=target_id, error=str(e)), kind=KIND_RESPONSE)
        else:
            # List user's active Stories (from DB — excludes done + archived)
            try:
                from shepherd.flow.db import ensure_schema, DB_PATH
                import sqlite3
                ensure_schema()
                conn = sqlite3.connect(os.path.expanduser(DB_PATH))
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT id, title, status FROM issues "
                    "WHERE status NOT IN ('done', 'archived') ORDER BY created_at DESC LIMIT 20"
                ).fetchall()
                conn.close()
                if rows:
                    lines = [t("commands.story_list_header"), ""]
                    for r in rows:
                        lines.append(f"- `{r['id']}` — {r['title']} [{r['status']}]")
                    _deliver_out(chat_id, "\n".join(lines), kind=KIND_RESPONSE)
                else:
                    _deliver_out(chat_id, t("commands.story_list_empty"), kind=KIND_RESPONSE)
            except Exception as e:
                _deliver_out(chat_id, t("commands.story_query_failed", error=str(e)), kind=KIND_RESPONSE)
        _mark_processed(message_id)
        return

    # ── 验收（人类说「验收」/ /验收 [story_id]）──
    #    与归档同范式：不在聊天里直接改状态，而是弹出验收授权卡；
    #    人类在卡上点「确认验收 / 打回整改」，回调再落 done / in_progress。
    #    `/完成`、`/done`、`/accept` 保留为兼容别名。
    _accept_text = text.strip()
    _accept_plain = re.fullmatch(
        r"验收(?:\s+(story-[A-Za-z0-9_-]+))?", _accept_text
    )
    _accept_slash = _accept_text.startswith(("/验收", "/accept", "/完成", "/done"))
    if _accept_plain or _accept_slash:
        t = reporter.locales.t
        if _accept_plain:
            target_id = _accept_plain.group(1) or _get_session_story(chat_id, user_id)
        else:
            parts = _accept_text.split(maxsplit=1)
            target_id = (
                parts[1].strip()
                if len(parts) >= 2
                else _get_session_story(chat_id, user_id)
            )
        if not target_id:
            _deliver_out(chat_id, t("commands.done_no_focus"), kind=KIND_RESPONSE)
        else:
            _deliver_out(
                chat_id,
                _open_acceptance_card(chat_id, user_id, target_id),
                kind=KIND_RESPONSE,
            )
        _mark_processed(message_id)
        return

    # ── /archive [story_id] [原因]: 显式归档 Story（done ≠ archived — 归档才终结话题）──
    #    人类命令 = **检查后可以显式覆盖**：门禁不通过 ⇒ 先回报 blockers；
    #    带上原因再发一次 ⇒ 签发带 override_reason 的 token、写审计、原因永久留痕。
    if text.strip().startswith("/archive"):
        t = reporter.locales.t
        parts = text.strip().split(maxsplit=2)
        target_id = parts[1] if len(parts) >= 2 else _get_session_story(chat_id, user_id)
        override_reason = parts[2].strip() if len(parts) >= 3 else ""
        if not target_id:
            _deliver_out(chat_id, t("commands.archive_no_focus"), kind=KIND_RESPONSE)
        else:
            try:
                from shepherd.flow.db import get_issue_opt, ensure_schema
                from shepherd.flow.human_archive import (
                    STATUS_ALREADY,
                    STATUS_BLOCKED,
                    STATUS_NOT_FOUND,
                    archive_as_human,
                )
                ensure_schema()
                story = get_issue_opt(target_id)
                if story is None:
                    _deliver_out(chat_id, t("commands.story_not_found", id=target_id), kind=KIND_RESPONSE)
                else:
                    result = archive_as_human(
                        target_id,
                        reason=override_reason,
                        issued_by=user_id,
                        surface="gateway.feishu.archive",
                    )
                    if result.status == STATUS_ALREADY:
                        _deliver_out(
                            chat_id,
                            t("commands.archive_already", title=story.title, id=target_id),
                            kind=KIND_RESPONSE,
                        )
                    elif result.status == STATUS_NOT_FOUND:
                        _deliver_out(chat_id, t("commands.story_not_found", id=target_id), kind=KIND_RESPONSE)
                    elif result.status == STATUS_BLOCKED:
                        # 🚪 门禁启用且不通过：状态未变，只回报清单 + 覆盖方式
                        _deliver_out(
                            chat_id, _archive_blocked_note(result, t), kind=KIND_RESPONSE
                        )
                    elif result.ok:
                        # 若归档的是当前焦点 → 解绑会话焦点
                        current = _get_session_story(chat_id, user_id)
                        if current == target_id:
                            _unbind_session_story(chat_id, user_id)
                        # 框架事件：Story 归档（终结话题 —— 生命周期通知族）
                        _deliver_out(
                            chat_id,
                            t("commands.archive_done", title=story.title, id=target_id)
                            + (
                                _archive_override_note(result, t)
                                if result.overrode
                                else _unfinished_archive_note(target_id, story, t)
                            ),
                            kind=KIND_FRAMEWORK_EVENT,
                        )
                    else:
                        _deliver_out(
                            chat_id,
                            t("commands.story_invalid", id=target_id, error=result.error or "archive failed"),
                            kind=KIND_RESPONSE,
                        )
            except Exception as e:
                _deliver_out(chat_id, t("commands.story_invalid", id=target_id, error=str(e)), kind=KIND_RESPONSE)
        _mark_processed(message_id)
        return

    # ── /tools on|off: toggle tool progress visibility ──
    if text.strip().startswith("/tools"):
        if hasattr(reporter, 'show_tools'):
            t = reporter.locales.t
            cmd = text.strip().split()
            if len(cmd) >= 2 and cmd[1] == "off":
                reporter.show_tools = False
                _deliver_out(chat_id, t("commands.tools_off"), kind=KIND_RESPONSE)
            else:
                reporter.show_tools = True
                _deliver_out(chat_id, t("commands.tools_on"), kind=KIND_RESPONSE)
        _mark_processed(message_id)
        return

    # ── /storm: 会话风暴熔断的查看 / 人工解除（P0 · 设计 §L2.5 兜底）──
    # 裁定原文：「熔断后**停止处理这一对的消息**，直到**人工解除**」——
    # 熔断**不自动过期**（自动过期 = 风暴在冷却期后自己复活），所以解除必须
    # 有一扇**人**能推开、智能体推不开的门：入口就是这条人类通道的显式指令。
    if text.strip().startswith("/storm"):
        from shepherd.gateway import storm_fuse

        t = reporter.locales.t
        parts = text.strip().split()
        sub = parts[1].lower() if len(parts) >= 2 else "status"
        if sub == "release":
            if len(parts) >= 4:
                pair = storm_fuse.pair_key(parts[2], parts[3])
            elif len(parts) == 3:
                pair = parts[2]                     # 也接受直接给 pair_key（``a|b``）
            else:
                _deliver_out(chat_id, t("commands.storm_release_usage"), kind=KIND_RESPONSE)
                _mark_processed(message_id)
                return
            changed = storm_fuse.release(pair, by=f"human:{chat_id or '-'}")
            _deliver_out(
                chat_id,
                t("commands.storm_released", pair=pair) if changed
                else t("commands.storm_not_fused", pair=pair),
                kind=KIND_FRAMEWORK_EVENT,
            )
        else:
            open_fuses = storm_fuse.open_fuses()
            if not open_fuses:
                _deliver_out(chat_id, t("commands.storm_status_empty"), kind=KIND_RESPONSE)
            else:
                lines = [t("commands.storm_status_header")]
                lines += [
                    t(
                        "commands.storm_status_line",
                        pair=row.get("pair_key", ""),
                        count=row.get("trigger_count", 0),
                        threshold=row.get("threshold", 0),
                        window=row.get("window_seconds", 0),
                    )
                    for row in open_fuses
                ]
                _deliver_out(chat_id, "\n".join(lines), kind=KIND_RESPONSE)
        _mark_processed(message_id)
        return

    # ── /homechannel: set home channel for gateway notifications ──
    if text.strip() == "/homechannel":
        if chat_id:
            profile_path = os.path.expanduser(f"~/.shepherd/profiles/{PROFILE}/profile.yaml")
            with open(profile_path, "r") as f:
                cfg = yaml.safe_load(f)
            cfg.setdefault("deployment", {}).setdefault("home_channel", {})["feishu_chat_id"] = chat_id
            with open(profile_path, "w") as f:
                yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True)
            # Update in-memory config so shutdown notification uses new home channel immediately
            _profile_config.setdefault("deployment", {}).setdefault("home_channel", {})["feishu_chat_id"] = chat_id
            _deliver_out(chat_id, reporter.locales.t("commands.home_channel_set", chat_id=chat_id), kind=KIND_RESPONSE)
            print(f"[homechannel] set to {chat_id} for profile {PROFILE}", flush=True)
        _mark_processed(message_id)
        return

    # ── /help: 指令清单（**从注册表生成**，不手写）· Command listing ──
    # 唯一真源 = gateway/commands.py:COMMANDS；新增 /xxx 分支必须同时登记
    # （守卫测试 tests/test_command_registry.py 双向校验源码 <-> 注册表）。
    if _HELP_COMMAND_ENABLED and text.strip() == "/help":
        _deliver_out(chat_id, _render_help(reporter.locales.t), kind=KIND_RESPONSE)
        _mark_processed(message_id)
        return

    # ── Flow Enforcer: scan for keyword triggers ──
    flow_matches, flow_manifests = enforcer.scan_with_manifest(text)

    # RUN_FLOW 匹配（INJECT_SKILL 不进入 Story 建单 / 流程注入路径）
    run_flow_matches = [fm for fm in flow_matches if fm.rule.action == Action.RUN_FLOW]

    # Flow 命中统计埋点（scan 命中）：每消息批量一次，写失败静默跳过
    _usage_tracker.record_scan_hits([fm.rule.target for fm in run_flow_matches])

    # ── 动作指令闸门（R5）：剔除「把动作当成新需求」的命中 ──
    # 「归档这个 story …看下」这类消息里命中的只是动作词 ⇒ 不是新需求：
    # 既不建 Story、也不注入流程指令（INJECT_SKILL 不受影响，用户仍拿到工具指引）。
    # 埋点仍按 scan 原始命中记录（可观测「哪个弱 pattern 在过度触发」），
    # 但所有下游决策（SelfGuard 模式 / Story / 流程注入）一律用闸门后的候选集。
    # docs/design/flow-engine.md §触发（弱 pattern 与动作指令闸门）
    run_flow_matches = _drop_action_instruction_matches(run_flow_matches, text)

    # ── 两把闸门（P0.5）：来源闸 + 绑定闸 —— 都在 multi_hit 判定之前 ──────────
    # 见上方两把闸门说明（模块级 helper `_flow_gate_plan`）。判据层坏掉一律
    # **放行**（回到接线前）：宁可偶发一次误反问，也绝不吞掉人类的新需求 /
    # 阻断消息处理。绑定闸的「本条消息所属 Story」= 会话焦点 Story（无焦点 ⇒
    # 空串 ⇒ 不生效，「另起新任务」照旧可在无绑定时选 Flow）。
    run_flow_matches, flow_manifests, _suppress_flow_ask = _flow_gate_plan(
        run_flow_matches,
        flow_manifests,
        raw,
        _get_session_story(chat_id, user_id) or "",
    )

    # ── SelfGuard 会话上下文 · SelfGuard session context（docs/security/self-guard.md）──
    # ⚠️ 这里**不再**按流程推算自我防护模式（v2.5 已废弃该机制）：豁免与否只看
    #    profile.yaml 顶层 developer_mode 显式开关 × role 字段（判据唯一真源：
    #    docs/security/developer-mode.md §二/§三）。流程命中只影响 Story 与流程指令注入，
    #    与「能不能改框架源码」无关（无并行判据）。
    from shepherd.security.self_guard import set_session as sg_set_session

    # 归因身份用 ``ATTRIBUTION_PROFILE``（**显式声明**的那一个；未声明 ⇒ 空 ⇒
    # 审批 requester / 留痕如实记 unknown），**不是**运行身份的默认回落值 ——
    # 见文件头「身份两轨」（Flute-10 · F5）。
    # 会话上下文的传递见 ``_run_async``：那里 ``copy_context()`` 把这两个值
    # 交给执行线程（工具执行与消息处理不在同一线程；Flute-10 · F1）。
    sg_set_session(chat_id, ATTRIBUTION_PROFILE)

    # 流程命中 → 只复用已有焦点；**不再自动创建 Story**（hook 模式）。
    # 命中候选由下方 hook prompt 交给大模型判断；模型确认要开工时才调 story(action='create')。
    story_id, story_confirm, story_is_new = _resolve_auto_story(run_flow_matches, text, user_id, chat_id)
    # hook 只针对「流程型」候选（auto_story=True）；工具型 RUN_FLOW 仍按原逻辑处理。
    story_hook_matches = [
        fm for fm in run_flow_matches
        if fm.rule.action == Action.RUN_FLOW and fm.rule.target in AUTO_STORY_FLOWS
    ]
    story_hook = bool(
        story_hook_matches and not story_id and not story_confirm and not _suppress_flow_ask
    )

    # 注入 Flow 指令
    flow_instructions_parts = []

    if story_confirm:
        # 完成态焦点 + 新 Flow 命中：本轮只反问确认，不注入流程指令。
        # 清空 manifests，避免 PostLoopGuard 用未确定的 manifest 强制检查。
        flow_manifests = []
    elif story_hook:
        # 关键词命中但无焦点：不建 Story、不注入具体流程；只把候选交给模型判断。
        flow_manifests = []
    elif len(run_flow_matches) == 1:
        # 唯一命中 → 直接注入该流程
        fm = run_flow_matches[0]
        instr = build_flow_instruction(
            fm.rule.target,
            _workspace_path,
            # 隐式加载埋点：流程正文从 SKILL.md 读入才算「用过」（见 _record_skill_load）
            on_inject=_record_skill_load,
        )
        if instr:
            # 唯一命中采纳埋点：use_count；若上轮多命中反问过 → 落选者
            # rejected_count + adopted_over 纠偏。写失败静默跳过。
            _usage_tracker.record_adoption(
                fm.rule.target,
                rejected=_consume_pending_losers(chat_id, user_id, fm.rule.target),
            )
            if story_id and fm.rule.target in AUTO_STORY_FLOWS:
                instr = _inject_flow_context(instr, story_id, _workspace_path)
            flow_instructions_parts.append(instr)
        # 主从规则链：主规则命中后注入从规则选中的领域清单（docs/design/coding-flow.md）
        for checklist_name in fm.companion_skills:
            checklist_instr = build_checklist_instruction(
                checklist_name,
                note=fm.companion_note,
                companion_flow=fm.rule.target,
                # 环境画像：清单按 host 选配（无 host_profile 的老清单输出逐字符不变）
                host=_environment_host(),
                # 清单正文真被读入才算「用过」；技能缺失走降级文案 ⇒ 不记
                on_inject=lambda n: _record_skill_load(n, kind="skill"),
            )
            if checklist_instr:
                flow_instructions_parts.append(checklist_instr)
    elif len(run_flow_matches) > 1:
        # 多 Flow 命中且已有焦点 → 反问用户意图，不注入任何具体流程。
        # 强注入走 user 前缀（增强版含 story_id + story(action='create') 绑定指令）。
        # 🔴 两把闸门（P0.5）：已 bound 的 Story / 非人类新需求 ⇒ **不反问**
        #    （沿用绑定）—— 反问只对「人类 + 未绑定」成立，见上方闸门说明。
        if _suppress_flow_ask:
            # 不反问：清空 manifests，避免 PostLoopGuard 用第一个 manifest
            # 强制检查一条**未确定**的流程（对齐既有清空语义）。
            flow_manifests = []
        else:
            flow_instructions_parts.append(_build_flow_selection_prompt(run_flow_matches))
            # 记录多命中候选（用户澄清后唯一命中 → 纠偏数据 rejected/adopted_over）
            _pending_flow_selection[(chat_id, user_id)] = (
                frozenset(fm.rule.target for fm in run_flow_matches),
                time.time(),
            )
            # 多命中时清空 manifests，避免 PostLoopGuard 用第一个 manifest 强制检查未确定的流程
            flow_manifests = []

    # 裸 Story（无 Flow）→ 注入 flow-selector 指导选 Flow。
    # 多命中本轮不注入通用 flow-selector：Story 刚裸建，候选列表 + story(action='create') 绑定
    # 指令已由选择 prompt 覆盖（Zone 2 弱通道 + user 前缀强通道），避免双注入冲突
    # （防双注入风险：同一选择意图不被两条 prompt 重复强注入）。
    # story_confirm（R2/R3 低置信命中）同样不注入：容器是**猜测**建出来的，
    # 「不确定就用 coding-flow」会抢在被反问之前替用户决定流程。
    if story_id and len(run_flow_matches) <= 1 and not story_confirm:
        phases = flow_db.get_story_phases(story_id)
        if not phases:
            story = flow_db.get_issue(story_id)
            story_title = story.title if story else "未命名需求"
            flow_instructions_parts.insert(0, (
                f"【🎯 Flow Selector — Story 尚未绑定流程】\n"
                f"story_id: {story_id}\n"
                f"当前 Story 没有绑定任何 Flow。\n"
                f"在 Phase 1（对齐需求）结束时，根据对任务的理解选择合适的 Flow：\n"
                f"→ story(action='create', entity=\"story\", title=\"{story_title}\", flow=\"<模板名>\")\n\n"
                f"{FLOW_SELECTOR_OPTIONS}\n"
                f"不确定就用 coding-flow。"
            ))

    # ── 业务线命中路径（设计 §八：接线点 = 本文件）────────────────────────────
    # 单命中 ⇒ 四段式装配块（Zone 2，与流程注入同通道）；多命中 / 漏命中弱信号 ⇒
    # 反问块（user 前缀强注入）；每一次判定都落一条事件（append-only JSONL）。
    # 🔴 与 flow 的反问互斥：本轮 flow 已在反问（多命中 / 低置信确认 / 闸门抑制）⇒
    #    业务线这一轮**只采集不反问** —— 同一轮两条反问会把模型带偏。
    _bl_zone2_part, _bl_ask_part = _business_line_path(
        text,
        chat_id=chat_id,
        user_id=user_id,
        raw=raw,
        story_id=story_id,
        flow_asking=bool(
            story_confirm or story_hook or len(run_flow_matches) > 1 or _suppress_flow_ask
        ),
    )
    if _bl_zone2_part:
        flow_instructions_parts.append(_bl_zone2_part)

    if flow_instructions_parts:
        context_builder.set_flow_instructions("\n\n".join(flow_instructions_parts))

    # 任务类消息未绑定 Story → 硬提示
    # ⚠️ 该提示**只走注入通道**（下方 prefix_parts ⇒ _build_injected_block ⇒
    #    _prepend_user_message 的同一入口）：块内**不得**夹带用户原文 ——
    #    标记块自称「不是用户发言」，夹带用户的话就是自相矛盾（模型据此分不清来源，
    #    正是「建后 4 秒被归档」事故的形态）。用户原文留在标记块之外，逐字保留。
    _unbound_story_hints: list[str] = []
    if not story_id and not _get_session_story(chat_id, user_id):
        for fm in flow_matches:
            if fm.rule.target == "shepherd-story":
                _unbound_story_hints.append(
                    "【⚠️ 当前会话未绑定 Story】\n"
                    "建议先调 story(action='list') 查看现有 Story：\n"
                    "- 有新任务 → story(action='create')\n"
                    "- 有未完成的 → 列出并询问用户选哪个，不要直接绑定\n"
                    "- 临时咨询 → 忽略此提示\n"
                )
                break

    # 收到消息回执：reaction 探测 → 文本降级
    if chat_id:
        try:
            _ack_processing(adapter, chat_id, message_id,
                            reporter.locales.t, _profile_config)
        except Exception:
            # 兜底：策略分发意外异常 → 仍保证用户收到「已收到」反馈
            _send_ack_text(adapter, chat_id, reporter.locales.t)

    print("Received message, processing...")
    _last_activity = time.time()
    
    # ── Per-message prompt prefix injection（强注入：user 消息前缀）──
    # 直接改写 parsed["text"]，模型必见（set_flow_instructions 走 Zone 2 system
    # prompt 中段，Agent 常忽略）。Story 上下文 / 确认式切换 / 多命中选择 prompt
    # 统一在此拼装，由公共函数 _prepend_user_message 注入
    # （反问提示必须走 user 前缀强注入，不走 Zone 2）。
    _current_bind_context["chat_id"] = chat_id
    _current_bind_context["user_id"] = user_id
    set_delete_context(chat_id, PROFILE)
    # cron 移除审批也要当前会话上下文（授权卡发到本会话）
    set_cron_remove_context(chat_id, PROFILE)
    # 建项目审批同款：授权卡发到当前会话；无会话时工具**即时拒绝**（不挂 TTL）
    set_project_context(chat_id, PROFILE)
    # 群 → 项目绑定（bind_project）：人类说「本群」时 chat_id 就来自这里；发言人身份
    # 由网关解析后注入（工具**不取模型自述**）。白名单每轮读一次配置 ⇒ 改配置即时生效。
    set_project_admin_context(
        chat_id=chat_id, open_id=open_id, user_id=user_id, agent_profile=PROFILE
    )
    set_project_admin_allowlist(_get_allowed_users())
    # story_archive 工具也需要当前会话上下文（默认归档焦点 Story）
    story_archive_set_bind_context(chat_id, user_id)
    # story 工具创建时记录人类提出者（个人模式完成确认人，不等同于 owner）
    story_set_bind_context(chat_id, user_id)
    # story_flow 完成 → 验收授权卡发到本会话
    story_flow_set_approval_context(chat_id, PROFILE)
    # 归档闸门：授权卡发到本会话；无会话 ⇒ 工具内**即时拒绝**（不挂 TTL）
    story_archive_set_approval_context(chat_id, PROFILE)
    existing_story = _get_session_story(chat_id, user_id)

    # ── 引用注入（**唯一例外**）：人类显式引用了「系统消息」──
    # 出站给人类的系统消息默认不进模型；只有人类**显式引用**才注入。
    # 判据见 _quoted_system_message_id（parent_id ∧ 在系统消息登记表里）；
    # 认不出来 ⇒ 空串 ⇒ 普通回复，不额外注入（不报错）。
    _quoted_system_id = _quoted_system_message_id(raw)

    multi_hit = len(run_flow_matches) > 1
    # 本轮容器保险新建的裸 Story（多命中机制层已建 + 绑定 → existing_story 即它）
    fresh_insured = bool(story_id and story_is_new)

    prefix_parts = list(_unbound_story_hints)
    if _quoted_system_id:
        # 带角色标记的引用段（inject.quote_*）：被引用的是系统消息，不是用户发言
        prefix_parts.append(_build_quoted_system_injection(_quoted_system_id))
    if story_hook:
        # 关键词命中但没有可复用焦点：明确提醒模型「不自动建单，先判断意图」。
        prefix_parts.append(_build_story_hook_prompt(story_hook_matches))
    if story_confirm and existing_story:
        if story_id:
            # ② 低置信命中（R2/R3 确认闸门）：裸容器已建 → 反问「是否按该 Flow 开工」
            prefix_parts.append(
                _build_low_confidence_confirm_prompt(run_flow_matches, story_id)
            )
        else:
            # ① 确认式切换（done 焦点 + 新 Flow 唯一命中）→ 确认提示最优先
            new_flow = run_flow_matches[0].rule.target if run_flow_matches else ""
            prefix_parts.append(_build_story_confirm_prompt(existing_story, new_flow))
    if multi_hit and not _suppress_flow_ask and story_id:
        # 容器保险：选择 prompt 强注入 user 前缀（增强版：story_id + 绑定指令 +
        # 本轮只澄清不执行）。Zone 2 仅保留弱通道（见上方 flow_instructions_parts）。
        sel = _build_flow_selection_prompt(
            run_flow_matches,
            story_id=story_id or existing_story or "",
            story_auto_created=fresh_insured,
        )
        if sel:
            prefix_parts.append(sel)
    if existing_story and not (multi_hit and fresh_insured):
        # 普通 Story 上下文（本轮刚裸建时省略：选择 prompt 已含 story_id，避免重复）
        # ① 文案命名空间拆分：模型侧事实行走 ``inject.story_bound``（人类侧发人看的是
        #    ``commands.story_bound``，含「撤销入口」——语义不同 ⇒ 两条键，禁止复用）
        bound_fact = _build_story_bound_injection(existing_story)
        if bound_fact:
            prefix_parts.append(bound_fact)
        story_ctx = _build_story_context(existing_story)
        if story_ctx:
            prefix_parts.append(story_ctx)

    # ── 业务线反问（多命中 / 漏命中弱信号）⇒ user 前缀强注入 ──────────────────
    # 与 flow 的反问同通道、同理由：Zone 2（system prompt 中段）易被忽略，
    # 「请先向用户确认」这类反问必须走 user 前缀。本轮是否反问已在
    # ``_business_line_path`` 里与 flow 的反问互斥判定（flow_asking）。
    if _bl_ask_part:
        prefix_parts.append(_bl_ask_part)

    # ── 复盘结论回注（只 Top N 结论条目）──────────────────────────────────
    # 学习复盘的结论性条目（矛盾 / 过时 / 建议）回注进模型上下文 —— 只有结论进来，
    # 整份报告不进上下文（会污染 + 稀释注意力）。回注**取即消费**：一批结论只在
    # 下一条消息上出现一次。开关/条数见 _review_inject_settings。
    _review_enabled, _review_top_n = _review_inject_settings()
    _review_part = (
        _build_review_insight_injection(PROFILE, limit=_review_top_n)
        if _review_enabled
        else ""
    )
    if _review_part:
        prefix_parts.append(_review_part)

    # ── 汇总模式标记（docs/design/story-authority.md §6.2）──────────────────────────
    # 唤醒本体（分身结论回注）⇒ 这一轮只做「收敛 / 汇报 / 决策下一步」。
    # 本段是**软约束**（明确告知本轮性质）；**硬约束**（工具集收窄，写盘 / 执行 /
    # 派发 / 建 Story 一律拿不到）在 core/loop.py 由**同一份载荷判据**置位 ——
    # 两半各自独立可关：只关收窄时本段仍在（分档退让，退一步而不是全退）。
    # 🔴 判据只认载荷里的框架标记 ⇒ 普通消息（含用户发言）永远不进这一段。
    _summary_wake = _summary_wake_from_raw(raw)
    _summary_part = (
        _build_summary_mode_injection(_summary_wake) if _summary_wake else ""
    )
    if _summary_part:
        prefix_parts.append(_summary_part)

    # 空段不参与成块（避免注入块里出现孤立的 ``---`` 分隔）
    prefix_parts = [p for p in prefix_parts if p]
    if prefix_parts:
        # ② 边界标记 + ④ 注入留痕：**先成块**，审计记的才是「模型实际看到的内容」
        #    含引用段时打 tag=quote / 含复盘结论时打 tag=review：审计里这两个来源可筛
        _tags = (["quote"] if _quoted_system_id else []) + (
            ["review"] if _review_part else []
        ) + (["summary"] if _summary_part else [])
        _block = _build_injected_block(prefix_parts)
        _injection_audit(chat_id, _block, ",".join(_tags))
        prefix_parts = [_block]
        _prepend_user_message(raw, prefix_parts)
    
    # ── 传递本次消息的 FlowManifest 给 gateway，供 PostLoopGuard 交叉验证 ──
    # Bug A 修复：scan 出了 flow_manifests，但此前从未传给 gateway，
    # 导致 _consume_flow_manifests() 永远返回空 → PostLoopGuard 从未生效。
    gateway.set_flow_manifests(flow_manifests)

    _gw_timeout = _profile_config.get("runtime", {}).get("gateway_timeout", 300)
    # ── 进展感知的两条线（docs/design/gateway.md §六 缺陷①）─────────────────────────
    #   stall 窗口 = gateway_timeout：**连续**这么久没有任何进展 ⇒ 判「卡死」
    #   绝对上限   = gateway_timeout × _GW_HARD_CAP_FACTOR：有进展也不许无限续期
    # 语义变化：gateway_timeout 从「墙钟总时长」变成「无进展容忍窗口」——
    # 一个一直在出轮次/工具的长任务不会再必然撞线（实测事故就是这么被掐的）。
    _gw_hard_cap = _gw_timeout * _GW_HARD_CAP_FACTOR
    try:
        # steering：把「忙碌中到达的补充」供给 loop（每轮取一次，可多次注入）。
        # 空闲场景 provider 恒返回 None ⇒ 行为与改动前逐字一致。
        # interrupt：显式中断（C 档）同样以供给形式进 loop —— loop 在检查点
        # 轮询，生效即退出并返回部分结果（见 run_feishu._interrupt_provider）。
        results = _run_async(gateway.process(
            raw,
            steer_provider=_steer_provider,
            interrupt_provider=_interrupt_provider,
        ),
                            timeout=_gw_timeout,
                            hard_cap=_gw_hard_cap,
                            progress_stamp=_progress_stamp,
                            heartbeat_chat_id=chat_id, heartbeat_adapter=adapter)
        has_response = False
        for r in results:
            if r.get("response"):
                has_response = True
                print(f"Response: {r['response'][:80]}...")
        if not has_response and results and not any(
            isinstance(r, dict) and r.get("error_notice_delivered") for r in results
        ):
            # Agent 正常跑完但 response 为空（非时间超时）→ 明确告知，避免与「硬超时」混淆。
            # 文案走**唯一真源** ``empty_reply_text``（三种病因：轮次预算耗尽 /
            # 输出预算耗尽 / 真·空）—— 判据是网关回填的 ``exit_reason``，不是
            # 「模型返回空内容」这个笼统说法（归因错误会让用户走错下一步）。
            # ⚠️ 失败提示已由状态层送达（``error_notice_delivered``）⇒ 空响应是预期，
            #    不得再补一条「空回复解释」—— 一个失败回合只发一条消息（GitHub #555）。
            try:
                from shepherd.core.loop import empty_reply_text

                _reason = str(results[0].get("exit_reason") or "")
                _tool_counts = results[0].get("tool_counts")
                _tool_count = (
                    sum(int(v) for v in _tool_counts.values())
                    if isinstance(_tool_counts, dict)
                    else 0
                )
                _note = empty_reply_text(
                    _reason,
                    stop_reason=str(results[0].get("stop_reason") or ""),
                    # GitHub #286：已执行过工具 ⇒ 文案分叉（详见 empty_reply_text）
                    tool_count=_tool_count,
                ) or reporter.locales.t("loop.empty_genuine")
                _deliver_out(chat_id, _note, kind=KIND_RESPONSE)
            except Exception:
                pass
        # ── C 档：本次任务的中断结局（有请求才发第二条回执）──
        # honored → 任务是**半途**结束、只返回了部分结果，必须明确告知，用户才
        #           知道「停下了」而不是「正好跑完」；
        # pending → 请求到达时任务已经跑完（来不及中断），同样如实说：不能让用户
        #           以为停止生效了。两种结局都已落 audit。
        _ioutcome = _interrupt_outcome()
        if _ioutcome:
            try:
                # 工具进度：中断结局提示（短暂提示、不改变持久状态）⇒ 保持 text
                _deliver_out(
                    chat_id,
                    reporter.locales.t(
                        "commands.interrupted_partial"
                        if _ioutcome == "honored"
                        else "commands.interrupt_too_late"
                    ),
                    kind=KIND_TOOL_PROGRESS,
                )
            except Exception:
                pass
        # 处理完成（无论有无 response）→ 标记 seen + 落 DB，防重启后飞书重投重复处理
        _mark_processed(message_id)
    except (concurrent.futures.TimeoutError, TimeoutError) as _to:
        # 判据命中（连续无进展 / 撞绝对上限）：**停止等待**，但**成果不丢** ——
        # `_run_async` 退出线程池时已等 pipeline 跑完，它的结果就在异常里
        # （`_to.result`）。分类见 `_timeout_outcome`：
        #   结论已交付 ⇒ 框架事件说明事实（不再发第二遍结论）
        #   结论没交付 ⇒ 补发正文（成果不丢）
        #   没有结论   ⇒ 框架事件（卡死/撞上限，四要素）
        # 不标记 seen + 从 in_flight 移除 → 飞书重投后该消息会被重新处理（消息不丢失）
        _t_reason = getattr(_to, "reason", "timeout")
        _t_elapsed = float(getattr(_to, "elapsed", 0.0) or 0.0)
        _t_criterion = float(getattr(_to, "criterion_elapsed", 0.0) or 0.0)
        if not _t_criterion:
            _t_criterion = _t_elapsed
        _t_captured = getattr(_to, "result", None)
        _facts = _task_facts()
        print(f"Gateway hard timeout after {_gw_timeout}s", flush=True)
        print(
            f"[gateway] ⏱️ hard timeout detail: reason={_t_reason} "
            f"elapsed={_t_elapsed:.0f}s criterion_elapsed={_t_criterion:.0f}s "
            f"hard_cap={_gw_hard_cap}s "
            f"turns={_facts['turns']} tools={_facts['tools']} "
            f"captured={'yes' if _t_captured else 'no'}",
            flush=True,
        )
        _in_flight_message_ids.discard(_dedup_key)
        try:
            # 形态由**判据**给出（`_timeout_outcome`），但出站点仍**显式声明
            # KIND_* 常量** —— 规范要求「不靠人记，靠参数」（源码级门禁：
            # tests/test_message_visual_tiers.py::test_every_deliver_call_declares_kind）。
            #   有成果 ⇒ 正文（response）｜无成果 ⇒ 框架事件（post+md）
            _t_kind, _t_text = _timeout_outcome(
                _t_captured,
                t=reporter.locales.t,
                seconds=_gw_timeout,
                hard_cap=_gw_hard_cap,
                elapsed=_t_elapsed,
                criterion_elapsed=_t_criterion,
                turns=_facts["turns"],
                tools=_facts["tools"],
                reason=_t_reason,
            )
            if _t_text.strip():
                if _t_kind == KIND_RESPONSE:
                    _deliver_out(chat_id, _t_text, kind=KIND_RESPONSE)
                else:
                    _deliver_out(chat_id, _t_text, kind=KIND_FRAMEWORK_EVENT)
        except Exception:
            pass
        # 思考过程收尾（cot）：本回合异常结束 ⇒ RUN_ERROR + complete。
        # 若上面已按「成果」投递了 response，`on_delivered` 已经正常收尾 ⇒ 这里是
        # no-op（会话已摘除），不会出现「先 FINISHED 再 ERROR」。
        feishu_cot.finish_turn(
            chat_id, reason="error", message=f"超时结束（{_t_reason}）"
        )
        # 补 complete(failure)：清理可能悬挂的 Typing reaction。
        # 守卫：仅当 Typing 仍挂起（process 的 finally 未执行/未走完）才调用——
        # _run_async 超时后后台协程仍会跑到 finally 并 complete(success)，
        # 若无守卫会双 complete → success 之后误补 CrossMark。
        try:
            _pending = getattr(adapter, "_pending_reactions", None)
            if _pending and message_id and message_id in _pending:
                _run_async(adapter.on_processing_complete(
                    _ack_inbound_from_raw(message_id, chat_id, sender),
                    PROCESSING_FAILURE,
                ))
        except Exception:
            pass
    except Exception as e:
        # 异常：不标记 seen + 从 in_flight 移除 → 飞书重投后重试
        print(f"Gateway error: {e}")
        _in_flight_message_ids.discard(_dedup_key)
        # 思考过程收尾（cot）：异常 ⇒ RUN_ERROR（否则客户端一直停在 Working）
        feishu_cot.finish_turn(chat_id, reason="error", message=str(e)[:200])
        import traceback
        traceback.print_exc()

def on_msg(data):
    try:
        raw = json.loads(LarkJSON.marshal(data))
    except Exception:
        return

    event_type = raw.get("event", {}).get("type", "?")
    sender = raw.get("event", {}).get("sender", {})
    sender_type = sender.get("sender_type", "?")
    message_id = raw.get("event", {}).get("message", {}).get("message_id", "")

    print(f"[on_msg] id={message_id[:16]}... type={event_type} sender={sender_type}", flush=True)

    # ── 收集 sender name → 缓存（open_id → name，审批卡 decided_by 显示用）──
    # 消息事件 sender 若带 name 直接取；mentions 数组里的 name+open_id 也收集
    sender_id = sender.get("sender_id", {}) or {}
    _remember_sender_name(
        sender_id.get("open_id", "") or sender_id.get("user_id", ""),
        sender.get("name", "") or sender_id.get("name", ""),
    )
    for _m in (raw.get("event", {}).get("mentions", []) or []):
        _m_id = (_m.get("id", {}) or {}).get("open_id", "")
        _remember_sender_name(_m_id, _m.get("name", ""))

    # ── Card action callback · 卡片按钮回调（快速路径，不入后台队列）──
    # resolve 已在 _handle_card_action 内通过 _CARD_EXECUTOR fire-and-forget 执行。
    if event_type == "card.action.trigger":
        _handle_card_action(raw)
        return

    if sender_type == "bot":
        print(f"[on_msg] skipping bot message", flush=True)
        return

    # ── 群聊准入（@ 门禁 + 表情过滤）· Group admission gate ───────────────
    # 只有「**直接 @ 本 bot**」的群消息才进管线；表情消息、没有直接 @ 本 bot
    # 的消息一律**入队前**丢弃（不做模型调用、不建会话、不回复）。
    # ``@所有人`` **不是**一票否决：``@所有人 + @本bot`` 必须响应（用户口径
    # 2026-11-30）；只有 ``@所有人`` 而没点名本 bot ⇒ 丢弃（广播不是找我）。
    # 🔴 位置在入队前：standalone 路由对所有群消息都返回绑定 profile，等管线里再判
    #    就晚了（钱花了、上下文脏了）。
    # 🔴 身份未知 ⇒ fail-closed（失败可见，并一次性 warning），绝不退化成
    #    「任何群消息都回」。
    _ev_obj = raw.get("event", {}) or {}
    _msg_obj = _ev_obj.get("message", {}) or {}
    _chat_type = str(_msg_obj.get("chat_type") or "")
    # 私聊开关（默认 true ⇒ 逐字不变）：`gateway.chat.dm.enabled: false` 才整类关掉。
    # 群聊的 `enabled` 由准入判据（admit_group_event）统一处理，不在这里分叉。
    if _chat_type and _chat_type != "group":
        if not chat_policy.for_chat(_chat_type, str(_msg_obj.get("chat_id") or "")).enabled:
            print(
                f"[on_msg] 🚫 chat disabled by policy (chat_type={_chat_type}) "
                f"id={message_id[:16]}...",
                flush=True,
            )
            return
    if _chat_type == "group":
        chat_id = str(_msg_obj.get("chat_id") or "")
        group_topic.note_group_chat(chat_id)
        _policy = chat_policy.for_chat("group", chat_id)
        _decision = group_admission.admit_group_event(
            _ev_obj, bot=_bot_identity(), policy=_policy
        )
        if not _decision.allowed:
            if _decision.reason == group_admission.REASON_BOT_IDENTITY_UNKNOWN:
                group_admission.warn_unknown_identity_once(APP_ID)
            print(
                f"[on_msg] 🚫 group message dropped ({_decision.reason}) "
                f"id={message_id[:16]}...",
                flush=True,
            )
            return

    # Dedup: skip already-processed messages
    # 收到时只标记 in-flight（内存级，防同一进程内双投/并发），不落 DB。
    # 处理完成后才调用 _mark_processed() 写入 seen_message_ids（见 _mark_processed 注释）。
    _dedup_key = (message_id, "feishu")
    if message_id:
        if _dedup_key in _in_flight_message_ids:
            print(f"[on_msg] duplicate in-flight message, skipping", flush=True)
            return
        if _dedup_key in _seen_message_ids:
            print(f"[on_msg] duplicate message_id, skipping", flush=True)
            return
        _in_flight_message_ids.add(_dedup_key)

    # ── Shutdown gate: reject messages while shutting down ──
    if _shutting_down:
        chat_id = raw.get("event", {}).get("message", {}).get("chat_id", "")
        if chat_id:
            _deliver_out(chat_id, reporter.locales.t("commands.busy_shutting_down"), kind=KIND_TOOL_PROGRESS)
        return

    chat_id = raw.get("event", {}).get("message", {}).get("chat_id", "")

    # ── Fire-and-forget: 提交后台串行队列，立即返回 ──
    # 对齐 Hermes `_submit_on_loop`（feishu.py L2300）：ws 事件循环线程只做
    # 「收事件 + 入队」，业务处理（gateway.process 最长 _gw_timeout=300s）在
    # 后台单工作线程串行执行，心跳/recv/重连永不阻塞（CLOSE-WAIT 根因修复）。
    _submit_msg(raw, message_id, chat_id, sender)

handler = (EventDispatcherHandler.builder("", "")
    .register_p2_im_message_receive_v1(on_msg)
    .register_p2_card_action_trigger(on_card_action)
    .build())

# ── F7：未实现的平台事件 ⇒ 静默忽略（不刷 ERROR）──────────────────────
# 依据：docs/design/message-reliability.md 附录 §三 · F7（2026-09-24 实测）。
# 只对配置清单（gateway.silent_events.types）里**显式声明**的类型挂静默接收器：
# 清单外的事件照旧由 lark_oapi 抛 EventException + logger.error（**不掩盖真问题**）；
# 已有真实处理器的事件**绝不覆盖**。接线失败只降级 —— 绝不让网关起不来。
_silent_installed = silent_events.install(handler, PROFILE)
print(
    f"[gateway] 未实现平台事件静默（F7）— 开关="
    f"{'on' if silent_events.enabled(PROFILE) else 'off'} "
    f"已挂={silent_events.describe(_silent_installed)}",
    flush=True,
)

client = Client(app_id=APP_ID, app_secret=APP_SECRET,
    event_handler=handler, domain=FEISHU_DOMAIN, auto_reconnect=True)

# ── 技能重名预检：冲突即拒绝启动 ──
# Startup preflight: cross-layer skill name conflicts abort gateway (exit 2).
from shepherd.skills.loader import validate_skill_conflicts as _validate_skill_conflicts

_conflicts = _validate_skill_conflicts(PROFILE)
if _conflicts:
    print("❌ 技能重名冲突，拒绝启动 · Skill name conflicts, refusing to start:", flush=True)
    for _c in _conflicts:
        print(f"  - {_c}", flush=True)
    print("请先重命名或归档冲突技能，再重启网关 · Rename or archive first.", flush=True)
    sys.exit(2)

print(f"Shepherd Gateway starting — profile: {PROFILE}")

# ── Shutdown notification ─────────────────────
import requests as _r
_shutting_down = False
_startup_time = time.time()  # 防飞书消息重投导致的双重重启


def _send_home_channel_text(text: str) -> None:
    """Fire-and-forget 给 home_channel 发一条文本消息，绝不阻塞。

    统一的「取 tenant_access_token → 发消息」实现（/restart 与关停通知共用；
    历史重复清理 · dedup refactor）。任何一步失败都静默吞掉，与调用方语义一致。

    ⚠️ **投递层唯一例外**（刻意保留）：这是**进程退出期**（daemon 线程 + 3 秒后
    ``os._exit``）的关停通知，走裸 HTTP 而不是异步适配器 —— 没有事件循环、也
    来不及等 ``_run_async`` 的线程池。形态固定为 ``text``（工具进度一类），
    与「网关正在关闭」的短暂状态提示语义一致。
    """
    try:
        hc = _profile_config.get('deployment', {}).get('home_channel', {}).get('feishu_chat_id', '')
        if not hc:
            return
        tok = _r.post(f"{resolve_feishu_base()}/auth/v3/tenant_access_token/internal",
            json={"app_id": APP_ID, "app_secret": APP_SECRET}, timeout=5).json().get("tenant_access_token", "")
        if not tok:
            return
        _r.post(f"{resolve_feishu_base()}/im/v1/messages?receive_id_type=chat_id",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={"receive_id": hc, "msg_type": "text",
                  "content": json.dumps({"text": text})}, timeout=5)
    except Exception:
        pass


def _notify_shutdown_feishu() -> None:
    """Fire-and-forget 飞书关停通知（在 daemon 线程执行，绝不阻塞退出）。"""
    _send_home_channel_text(reporter.locales.t("commands.shutting_down"))


def _flush_inflight_turns_on_stop() -> None:
    """关停收尾：把在途回合落成 ``interrupted``（GitHub #172）· Flush active turns.

    与 ``_drain_imprint_on_stop`` 同款纪律：**有界**（只更新本进程已开始回合的
    那一行台账，通常 0 或 1 行）且**失败不挡退出**。必须在强制退出计时器之前跑完
    —— 否则 SIGTERM 打断的回合又回到「用户消息 / 工具轨迹 / 部分回复全丢」。
    """
    try:
        flushed = gateway.flush_inflight_turns(reason="sigterm")
    except Exception as exc:  # noqa: BLE001 - 关停收尾失败绝不挡住退出
        print(f"[turn-journal] 关停收尾失败：{type(exc).__name__}: {exc}", flush=True)
        return
    if flushed:
        print(
            f"[turn-journal] 关停收尾：{flushed} 个在途回合标记为 interrupted"
            f"（用户消息 / 工具轨迹 / 部分输出已落 runtime.db）",
            flush=True,
        )


def _drain_imprint_on_stop(grace_seconds: float = 2.0) -> None:
    """关停收尾：给在跑的刻印一个有界窗口 · Bounded imprint drain before we go.

    超宽限的刻印跑在 ``imprint_async`` 的**常驻监督循环**上（脱离每条消息那次性
    循环）⇒ 进程关停是它**唯一**可能被掐掉的时刻。窗口内跑完 ⇒ 落盘
    （``outcome=done``）；跑不完 ⇒ 取消并留痕（``outcome=cancelled`` 带 ``ref``，
    可据此补跑）。**绝不静默丢弃**，也绝不无限期拖住退出。
    """
    try:
        residual = drain_imprint_jobs(grace_seconds)
    except Exception as exc:  # noqa: BLE001 - 收尾失败绝不挡住退出
        print(f"[imprint] 关停收尾失败：{type(exc).__name__}: {exc}", flush=True)
        return
    if residual:
        print(
            f"[imprint] 关停收尾：{residual} 次刻印未在 {grace_seconds:.0f}s 窗口内跑完"
            f" ⇒ 已取消并留痕（上方有 outcome=cancelled + ref，可据此补跑）",
            flush=True,
        )


def _shutdown_handler(signum, frame):
    global _shutting_down
    _shutting_down = True
    print(f"\n[SIGTERM] Gateway shutting down — profile: {PROFILE}", flush=True)
    # 消息后台 worker 优雅退出（非阻塞：投递 sentinel，不 join）
    _stop_msg_worker()
    # 🔴 在途回合落成 interrupted（GitHub #172）：先于可能的慢收尾（刻印 drain），
    #    确保 3 秒强制退出窗口内有界完成 —— 中断回合的用户消息 / 工具轨迹 / 部分
    #    输出落 runtime.db，重启后下一回合据此提示「可能有半成品副作用」。
    _flush_inflight_turns_on_stop()
    # 🔴 刻印收尾（本卡）：超宽限的后台刻印跑在常驻监督循环上，进程关停是它唯一
    #    可能被掐掉的时刻 —— 先给一个有界收尾窗口（落盘 / 留痕），再启动强制退出计时。
    _drain_imprint_on_stop()
    # 飞书关停通知移到 daemon 线程，避免信号 handler 里同步网络 I/O 卡死进程
    threading.Thread(target=_notify_shutdown_feishu, daemon=True).start()
    # 延迟 3 秒强制退出：给飞书通知 + WS ACK 留时间，os._exit 绕过可能卡住的清理
    threading.Timer(3.0, lambda: os._exit(0)).start()

signal.signal(signal.SIGTERM, _shutdown_handler)
signal.signal(signal.SIGINT, _shutdown_handler)

# ── Flute adapter (multi-platform) ──────────────────
_deployment = _profile_config.get("deployment", {})
_flute_enabled = "flute" in _deployment.get("platforms", [])
_flute_config = _deployment.get("flute", {})

# ── 启动就绪播报（就绪后再发 · 主路径）──────────────────────────────────
# 「网关已重启完成」这条消息的语义，从「**进程已拉起**」改成「**网关已就绪**」：
#
#   主路径（本段）= **网关自己在就绪后发** —— 只有网关知道平台什么时候真连上；
#   兜底路径      = `scripts/startup_notify.py` 轮询就绪标记，超时才发告警。
#
# 判据（两个都要到，缺一不算就绪）：
#   · 飞书：SDK 自己那条 `connected to wss://…`（`watch_lark_connection`）；
#   · 牧笛：适配器收到服务端 `connected` 首帧（`flute_adapter.on_connected`）。
#
# 🔴 三条约束（每条都是踩过的坑）：
#   1. **只走投递层**（`_DELIVERY_ENGINE.deliver`）—— 与「网关 → 人类」同一出口，
#      出站身份 / 系统消息登记 / 审计照旧生效。**不**用模块导入期就打印的
#      `Shepherd Gateway starting`（那时平台还没连上，拿它当就绪点就是谎报），
#      也**不**用 `_send_home_channel_text`（进程退出期的裸 HTTP 例外，会跳过
#      身份前缀）。
#   2. **发送异常一律吞掉** —— 播报失败绝不能让网关起不来。
#   3. **一次性闸** —— 就绪回调至多触发一次（`ReadinessTracker._fired`）：飞书
#      消息重投 / 牧笛重连后的二次握手都不会造成双发。
#
# 就绪标记文件（`profiles/<id>/gateway.ready.json`）既是**兜底脚本的判据**，
# 也是排查现场：里面有真实的平台状态、启动用时与 PID。
from shepherd import readiness as _readiness

#: 本网关**期望**就绪的平台集合 —— 少一个就不该说「已就绪」。
_ready_platforms = ["feishu"] + (["flute"] if _flute_enabled else [])

#: 播报文案里的 agent 显示名 / 图标（profile.yaml 是单一真源，不硬编码）。
_agent_profile = _profile_config.get("profile", {}) or {}
_agent_name = _agent_profile.get("name") or PROFILE
_agent_icon = _agent_profile.get("icon") or ""

#: 生命周期卡片底部 note 的「操作人」= 本 profile 的显示名（``profile.yaml`` 单一真源）。
#: 报到这一行才拿到（构造 reporter 时还没解析 profile）⇒ 在这里回填；空 ⇒
#: 报告器回退「智能体」（``story_card.operator_label``，**不得**显示空白）。
reporter.operator_name = _agent_name

#: home channel 取值路径与关停通知 / learning / 牧笛桥接**同一处**（单一真源）。
_ready_home_channel = (_deployment.get("home_channel", {}) or {}).get("feishu_chat_id", "")


def _note_platform_ready(platform: str) -> None:
    """记下一个平台就绪信号（并留一行日志 —— 就绪时刻要与 journal 对得上）."""
    if _ready_tracker is None:      # 接线失败 ⇒ 静默降级，网关照常跑
        return
    fired = _ready_tracker.mark_ready(platform)
    print(
        f"[readiness] platform ready: {platform} "
        f"(all-ready: {_ready_tracker.is_ready})"
        + (" → notice triggered" if fired else ""),
        flush=True,
    )


def _announce_ready(state: dict) -> None:
    """就绪回调：**另起线程**发播报（绝不阻塞触发它的那条线程）."""
    threading.Thread(
        target=_announce_ready_sync,
        args=(state,),
        daemon=True,
        name="ready-notice",
    ).start()


def _announce_ready_sync(state: dict) -> None:
    """播报的**发送腿** · The send leg（独立线程 + 自己的事件循环）.

    为什么要独立线程：就绪信号可能来自**已经跑着事件循环**的线程（飞书 SDK 的
    连接线程）—— 在那里直接 ``asyncio.run`` 会当场抛「已有事件循环在跑」。
    """
    sent = False
    try:
        if not _ready_home_channel:
            print("[readiness] home channel 未配置 ⇒ 跳过就绪播报", flush=True)
        else:
            text = _readiness.render_ready(
                state, reporter.locales, name=_agent_name, icon=_agent_icon
            )
            results = asyncio.run(
                _DELIVERY_ENGINE.deliver(
                    adapter, _ready_home_channel, text, kind=KIND_FRAMEWORK_EVENT
                )
            )
            sent = any(getattr(r, "success", False) for r in results)
            print(
                f"[readiness] ready notice {'sent' if sent else 'FAILED'} → "
                f"home channel (ready in {state.get('ready_seconds')}s, "
                f"pid {state.get('pid')})",
                flush=True,
            )
    except Exception as exc:  # noqa: BLE001 - 播报失败绝不能让网关起不来
        print(
            f"[readiness] ready notice raised (ignored, gateway keeps running): "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
    finally:
        try:
            _ready_tracker.note_notice_sent(sent)
        except Exception:  # noqa: BLE001 - 记账失败同样不许外溢
            pass


_ready_tracker: Any = None  # 由 `_wire_readiness()` 装配；失败保持 None（静默降级）


def _wire_readiness() -> None:
    """接上就绪信号（**接线失败绝不影响启动**）· Wire the startup readiness signals.

    启动路径的硬约束：这段是**旁路**，任何异常都只能降级（没有播报），绝不能把
    网关拦在启动之外。
    """
    global _ready_tracker
    try:
        _ready_tracker = _readiness.ReadinessTracker(
            profile=PROFILE,
            platforms=_ready_platforms,
            on_ready=_announce_ready,
        )
        # 飞书就绪：挂在 SDK 自己的日志上（它第一次连上没有回调，只有这条日志）。
        _readiness.watch_lark_connection(lambda: _note_platform_ready("feishu"))
    except Exception as exc:  # noqa: BLE001 - 播报是旁路，绝不影响启动
        _ready_tracker = None
        print(
            f"[readiness] 就绪信号接线失败（已吞掉，网关照常启动）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )


_wire_readiness()


# 回投腿的**角度判据**（v4.12 换轴）：回合末响应自动回传（回投）只对人类会话成立。
#   人类会话的 `origin` 以 `feishu:` 开头 ⇒ 有人类在等这一轮的回合末文本，回投必要且正确。
#   `origin` 以 `flute:` 开头（另一个智能体）⇒ 没有人类在等，回合末文本是**产出物**
#   （deliverable）而不是**回执**；对端的回执只由**显式协议消息**承担 ⇒ **无条件**不回投。
#   归属未知 ⇒ 不发明角度，保持旧行为（与既有「归属未知不替旧键体系裁决」同纪律）。
# 依据：docs/contracts/a2a-contract.md「回投的适用面」。
# ⚠️ 两个前缀**刻意用字面量写在本函数内**（不抽模块常量）：本文件的两个测试都用
#   AST 只提取被测函数、配一个空命名空间跑（`test_flute_reply_disposition.py` /
#   `test_flute_plugin_boundary.py`）—— 函数自含才能被它们原样跑起来。


def _flute_reply_disposition(
    msg_type: str, origin: str, suppress_reply: bool
) -> tuple[bool, str]:
    """牧笛出站**回话判据**：这一轮的响应要不要回传给对端？

    判据**换轴**（v4.12）—— 入站消息**一律进上下文**（见 ``_CONTEXT_TYPES``）；
    「是否回话」是**另一件事**，只在这里判定。**先看角度，再看类型**：

    ① ``no-a2a-auto-return``：**角度**判据（本卡新增，唯一的新轴）。
       ``origin = flute:*`` ⇒ 对端是另一个智能体，回投**无条件不适用**：
       **没有人类在旁等回合末文本**，回合末文本是**产出物**（deliverable）而不是
       **回执** —— 对端的回执只由**显式协议消息**承担。
       **不**叠加「本回合是否已发终态」之类的次级条件（那只是把一条语义错误的腿
       调窄，不是修好它）。归属未知 ⇒ 不发明角度，保持旧行为。

    以下两条只在**人类角度 / 归属未知**下适用，**逐字继承既有语义**：

    ② ``return-to-origin``：终态消息（``deliver``/``done``/``answer``）且 ``origin``
       指向飞书人类 → 报给人类，**不回对端**（v2.1 既有行为，本次逐字保留）。
    ③ ``no-reply-type``：``InboundMessage.suppress_reply``（flute 适配器按
       ``_SILENT_TYPES`` = ``answer``/``chat`` 置位）→ **进上下文但不回话**：
       ``answer`` 之后对话已闭合、``chat`` 不参与状态机，自动回传会把一次答复变成
       又一轮对话（状态机也不允许）。

    Returns:
        ``(是否抑制, 原因)``；原因只用于日志。
    """
    # ① 角度（唯一的新轴）：对端是另一个智能体 ⇒ 回投不适用（无条件）。
    if origin.startswith("flute:"):
        return True, "no-a2a-auto-return"
    # ② / ③ 人类角度 / 归属未知：既有规则逐字不变。
    if msg_type in ("deliver", "done", "answer") and origin.startswith("feishu:"):
        return True, "return-to-origin"
    if suppress_reply:
        return True, "no-reply-type"
    return False, ""


def _flute_origin_is_agent(origin: str) -> bool:
    """``origin`` 是否指向**另一个智能体**（A2A 角度）· Is the peer an agent?

    **委托给唯一定义** :func:`shepherd.gateway.status.origin_is_agent`（与
    ``_flute_reply_disposition`` ① 同一个轴，也与跨平台回落闸门
    ``core._inbound_is_a2a`` 同一个实现 —— 角度判据只有一份）。

    归属未知（空串 / 其它前缀）⇒ ``False``（**不发明角度**，与判据函数同一条纪律）。
    """
    return origin_is_agent(origin)


async def _finalize_flute_round(flute_adapter, inbound_msg) -> None:
    """牧笛回合边界：把本轮声明的收尾**写出一次**（收尾单一写者）· Round boundary.

    设计：``docs/design/flute-adapter.md`` §3.1（收尾走框架投递）/ §3.2（声明制）/
    §3.4（幂等键）。三条判据：

      ① **有声明 ⇒ 投一次**（同一投递层：重试 / 留痕 / 回落与人类渠道一致）
      ② **没有声明 ⇒ 一条都不发** —— 该会话留在**未闭合可见面**（可查 ＋ 注入下一轮
         上下文）；「宁可不发，不猜类型」
      ③ **失败即失败** —— 投递没成功就不算写出（会话仍未闭合，下一轮可重投；重投带
         **同一把** ``msg_id``，服务端只处理一次）

    ⚠️ 回合末的**文本回投**对 A2A 角度已由 :func:`_flute_reply_disposition` 无条件
    抑制（没有人类在等回合末文本）⇒ 本函数是 A2A 回合末**唯一**的写者。
    """
    payload = inbound_msg.raw_payload or {}
    peer = str(inbound_msg.user_id or "")
    if not peer:
        return
    from shepherd import flute_target as _flute_target

    # 状态机会话号（legacy 字段优先）—— 统一帧的 `conversation_id` 是 `cv_…` 统一号，
    # 拿它写 closure 会被 Flute 409 `conversation_limit`（issue #106）。
    conv = _flute_target.state_conversation_id(payload)
    msg_type = str(payload.get("type") or payload.get("msg_type") or "")
    # 「对端欠回话」⇒ 本轮**欠一条收尾**（未闭合面的候选）。通知类（chat/answer/
    # deliver）不欠回话 ⇒ 不进面（否则可见面会被无关噪声灌满）。
    if msg_type in flute_closure.ROUND_OPENING_TYPES:
        flute_closure.note_open(peer, conversation_id=conv)

    async def _deliver(record: dict):
        """声明 ⇒ 投递（**协议事实透传**：类型 / 幂等键 / 会话 / 脉络锚点）."""
        return await _deliver_out_async(
            record["target"],
            record["body"],
            kind=KIND_RESPONSE,
            adapter=flute_adapter,
            # 唤醒段在 ``process()`` 返回时已结束 ⇒ 本条无署名（``""`` 不是 None：
            # 不说「取寄存器里还剩着的那份」，那是时序侥幸）。
            sender="",
            platform_payload={
                "msg_type": record["closure_type"],
                "msg_id": record["msg_id"],
                "conversation_id": record["conversation_id"],
                "story_id": record["story_id"],
            },
        )

    outcomes = await flute_closure.write_declared_closures(_deliver)
    report = flute_closure.finalize_round()
    if not outcomes:
        print(
            f"[flute] 回合边界：**无收尾声明 ⇒ 本轮不出站**（会话留在未闭合可见面）"
            f" peer={peer} type={msg_type or '-'} conv={conv or '-'}",
            flush=True,
        )
    for outcome in outcomes:
        if not outcome["ok"]:
            print(
                f"[flute] ⛔ 收尾未写出（对端**没收到**） "
                f"type={outcome['closure_type']} → {outcome['target']} "
                f"msg_id={outcome['msg_id']}: {outcome['error'] or 'delivery failed'}",
                flush=True,
            )
    print(
        f"[flute] 回合结算 written={report['written'] or '-'} "
        f"awaiting={report['awaiting'] or '-'} unclosed={report['unclosed'] or '-'}",
        flush=True,
    )


async def _replay_pending_closure_deliveries(flute_adapter) -> list:
    """启动补投：被中断回合里已声明但没写出的收尾（GitHub #306）· Replay closures.

    与 :func:`_finalize_flute_round` 的 ``_deliver`` 同一投递口径（同一协议事实透传：
    类型 / 幂等键 / 会话 / 脉络锚点），只是待写的行来自 ``runtime.db`` 的 outbox。
    """
    async def _deliver(record: dict):
        return await _deliver_out_async(
            record["target"],
            record["body"],
            kind=KIND_RESPONSE,
            adapter=flute_adapter,
            sender="",
            platform_payload={
                "msg_type": record["closure_type"],
                "msg_id": record["msg_id"],
                "conversation_id": record["conversation_id"],
                "story_id": record["story_id"],
            },
        )

    return await flute_closure.replay_pending_closures(
        _deliver, db_path=RUNTIME_DB_PATH, profile_id=PROFILE
    )


def _replay_pending_closures_on_startup(flute_adapter) -> None:
    """尽力而为的启动补投（独立线程；失败绝不拦启动）· Best-effort replay on boot."""
    try:
        outcomes = asyncio.run(_replay_pending_closure_deliveries(flute_adapter))
    except Exception as exc:  # noqa: BLE001 - 补投是旁路，绝不拦启动
        print(
            f"[flute-closure] ⚠️ 启动补投异常（已吞掉，网关照常启动）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
    else:
        if outcomes:
            sent = sum(1 for outcome in outcomes if outcome.get("ok"))
            print(
                f"[flute-closure] 启动补投结算：{sent}/{len(outcomes)} 条写出"
                f"（其余留在 pending / abandoned，见上方逐条日志）",
                flush=True,
            )
    # 会话状态读面回灌（GitHub #307）—— 在补投**之后**：补投成功 / 失败的会话义务
    # 已经写穿进表，回灌读到的就是最新事实。
    _hydrate_flute_surface_on_startup()


def _hydrate_flute_surface_on_startup() -> None:
    """会话义务状态回灌（GitHub #307；旁路，失败绝不拦启动）· Hydrate on boot.

    读 ``runtime.db`` 的 ``flute_conversation_surface``：``awaiting_feedback`` /
    ``unclosed`` 回灌内存（``surface_notice()`` 重启后仍可见）；残留 ``open``
    （上次进程在回合中中断）转 ``unclosed`` ＋ ``reason='process-restart'``。
    """
    try:
        summary = flute_closure.hydrate_surface(PROFILE, RUNTIME_DB_PATH)
    except Exception as exc:  # noqa: BLE001 - 回灌是旁路，绝不拦启动
        print(
            f"[flute-closure] ⚠️ 会话状态回灌失败（已吞掉，网关照常启动）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        return
    if not any(summary.values()):
        return
    print(
        f"[flute-closure] 会话状态回灌：待答 {summary['awaiting']} 条 · "
        f"未闭合 {summary['unclosed']} 条（其中启动中断转未闭合 {summary['restarted']} 条）",
        flush=True,
    )


if _flute_enabled:
    # 组装归**插件工厂**（接口 I1）：网关不再字面量 import 具体适配器、不再逐键
    # 解析本平台配置、不再手工 ``new``。配置按插件清单（``plugin.yaml`` 的
    # ``config_schema``）解析后经**本 profile 的 spec** 注入；出站身份
    # ``shepherd:<profile>`` 也在插件里拼装（原先由网关代劳）。
    # ``_flute_config`` 即本 profile 的 ``deployment.flute`` 块（传谁的进来就解析谁的）。
    from shepherd.plugins import registry as _plugin_registry

    _flute_entry = _plugin_registry.get_platform("flute")
    flute_adapter = _flute_entry.build(profile=PROFILE, config=_flute_config)

    # 启动日志只报**适配器自己认下的**配置（公开属性）—— 网关不再另外读一遍配置，
    # 否则「日志说的」与「实际用的」可能各说各话。
    _flute_endpoint = flute_adapter.endpoint
    _flute_channels = flute_adapter.channels

    # ── 牧笛工具行 · 过程面接线（工具行按**回合平台**分流）─────────────────
    # 进程级报告器仍是**同一个实例、同一个对象**（飞书逐字不变）：只在**牧笛回合**
    # 把 `level=="tool"` 的行交给牧笛报告器 —— 上报事件账本（人看得到、A2A 对端
    # 收不到、不占 seq、不产生消息）；其余回合、其余 level 逐字走原路
    # （含 `_tracked_emit` 的活动时间戳刷新）。
    # 判定依据是**回合上下文**（本文件 `_on_flute_message` 置位），不是「最后一条
    # 入站」—— 两条通道并发时后者会串号。
    # 摘除：`route_tool_lines_to(reporter, None)` ⇒ 牧笛看不到过程行，飞书不变。
    route_tool_lines_to(
        reporter,
        StatusReporter.create(platform="flute", locale="zh", adapter=flute_adapter),
    )

    async def _on_flute_message(inbound_msg):
        """Process inbound flute message through gateway pipeline."""
        global _last_activity
        _last_activity = time.time()

        # Build a raw-like dict for gateway processing
        # Use platform-specific user_id and chat_id
        from shepherd.gateway.adapter_base import PlatformUser

        user = PlatformUser(
            user_id=inbound_msg.user_id,
            display_name=inbound_msg.user_id,
            platform="flute",
        )

        print(f"[flute] Processing: {inbound_msg.user_id} in #{inbound_msg.chat_id}: {inbound_msg.content[:80]}", flush=True)

        # Extract story_id from raw payload for cross-agent traceability
        _story_id = inbound_msg.raw_payload.get("story_id", "") if inbound_msg.raw_payload else ""
        _content = inbound_msg.content
        if _story_id:
            _content = f"[story_id: {_story_id}] {_content}"

        # 回合归属的清理凭据（置位在 try 内；异常早退时保持 None ⇒ 清理静默）
        _turn_token = None
        try:
            # 🔴 回合开始（投递归属 · 声明制）：清掉**回合级**状态 —— 上一轮崩在半路
            #    时留下的声明绝不能被本轮当成自己的（那是「张冠李戴地替上一轮写收尾」）。
            # 🔴 F7：同时置位**本轮入站归属**（对端 ＋ 会话号）—— 出站由此**知道**
            #    本回合在答哪一路会话（Hermes v4.7 §① 的会话键维度），不再从
            #    「最后一条入站」里猜 —— 后者正是「收尾 / 回投落到最后写入者」的成因。
            _flute_inbound = inbound_msg.raw_payload or {}
            from shepherd import flute_target as _flute_target

            # 🔴 状态机会话号取 **legacy 字段优先**（`state_conversation_id`）：统一 WS 帧
            #    （Flute 9cdb747+）的 `conversation_id` 是统一会话号 `cv_…`，状态机 /
            #    协议 closure 的会话键是 `legacy_conversation_id`（`conv-…`）—— 拿统一号
            #    去出站 closure 会被 Flute 409 `conversation_limit`（issue #106）。
            #    旧帧只有 `conversation_id`（那时它就是状态机号）⇒ helper 原样退回。
            flute_closure.begin_round(
                peer=str(inbound_msg.user_id or ""),
                conversation_id=_flute_target.state_conversation_id(_flute_inbound),
            )
            # 🔴 过程面归属（工具行去哪一路）：本回合是**牧笛**回合 ⇒ 置位
            #    「平台 ＋ 对端 ＋ 统一会话号 ＋ 角度」。工具行由状态层在**执行线程**
            #    里产出，值随 `_run_async` 的 `contextvars.copy_context()` 交接过去
            #    （与本函数上面的 `begin_round` 同一处置，回合末在 `finally` 清掉）。
            #    · 会话号取 **`unified_conv_id`**（统一会话号 `cv_…`）—— 与状态机 /
            #      closure 用的会话键（上一条 `begin_round`，legacy `conv-…`）**不是
            #      同一把**：进度接口只认统一会话号，拿状态机号去上报必然 404；
            #      取不到就交给适配器按对端（`chat_id`）查自己的表 —— 本层**不猜会话**。
            #    · 角度：对端是另一个**智能体**（A2A）⇒ 过程面没有人类观众，不上报
            #      （判据 `_flute_origin_is_agent` 与 `_flute_reply_disposition` ①
            #      同一个轴 —— 那边判「回投」，这边判「过程面」）。
            _turn_token = note_turn_origin(
                "flute",
                chat_id=str(inbound_msg.user_id or ""),
                conversation_id=str(_flute_inbound.get("unified_conv_id") or ""),
                peer_is_agent=_flute_origin_is_agent(_flute_inbound.get("origin") or ""),
            )
            # Build raw payload that gateway can process
            raw_flute = {
                "event": {
                    "type": "flute_message",
                    "sender": {
                        "sender_id": {"open_id": inbound_msg.user_id},
                        "sender_type": "user",
                    },
                    "message": {
                        "message_id": inbound_msg.message_id,
                        "chat_id": f"flute:{inbound_msg.chat_id}",
                        "content": json.dumps({"text": _content}),
                        "create_time": str(int(inbound_msg.timestamp * 1000)),
                    },
                },
                "_flute_original": inbound_msg.raw_payload,
            }

            # Run through gateway
            # 🔴 D4 逐字保留项 · `_run_async` 的**墙钟超时语义**（本调用点逐字保留）：
            #    * 起算点 = 进入 `_run_async` 那一刻（其内 `start_time = time.time()`）
            #      ⇒ timeout 量的是**墙钟总时长**，不是「连续无进展」的窗口；
            #    * 超时时长 = `runtime.gateway_timeout`（缺省 300s），经 `timeout=` 传入；
            #    * 超时后处置 = 判据归 `GatewayHardTimeout`（仍是 `TimeoutError`），且
            #      **不丢成果**：线程池退出时等目标线程跑完，成果随异常带给调用方。
            #    ⚠️ 故意**不**传 progress_stamp：Flute（Agent↔Agent 投递）暂无进度
            #    上报回路 —— 一旦传了它，`timeout` 语义就变成「连续无进展的容忍窗口」
            #    （见 `_run_async` 文档串）。若将来 Flute 要进度感知，先给它接进展时钟，
            #    再接进 `_run_async` —— 别只在这里加参数。
            #    守门：tests/test_adapter_lifecycle_contract.py::
            #    test_flute_inbound_keeps_wall_clock_timeout_semantics。
            _gw_timeout = _profile_config.get("runtime", {}).get("gateway_timeout", 300)
            results = _run_async(
                gateway.process(raw_flute),
                timeout=_gw_timeout,
                heartbeat_chat_id=f"flute:{inbound_msg.chat_id}",
                heartbeat_adapter=None,  # No heartbeat for flute yet
            )

            # Send response back to flute
            for r in results:
                if r.get("response"):
                    response_text = r["response"]
                    # v2.1: return-to-origin — a terminal A2A message (done/answer)
                    # whose origin is a human Feishu chat reports to the human via
                    # send_message, NOT back to the sub-agent (avoids 向人类汇报发到子 Agent).
                    # docs/contracts/a2a-contract.md §四之二: 回话判据收进一个函数（`_flute_reply_disposition`）——
                    # 「进上下文」与「回话」分开判，answer/chat 进上下文但不回话。
                    _fmsg = inbound_msg.raw_payload or {}
                    _ftype = _fmsg.get("type", _fmsg.get("msg_type", ""))
                    _forigin = _fmsg.get("origin", "")
                    _suppress, _why = _flute_reply_disposition(
                        _ftype, _forigin, bool(getattr(inbound_msg, "suppress_reply", False))
                    )
                    if _suppress:
                        if _why == "no-a2a-auto-return":
                            # v4.12 角度判据：对端是另一个智能体 ⇒ 没有人类在等回合末
                            # 文本，回投不适用（回执只由显式协议消息承担）。跳过 ≠ 静默：
                            # 本会话未发显式回复时会留在未闭合可见面上，由智能体自己补。
                            print(
                                f"[flute] suppress auto-return — A2A 角度回投不适用 "
                                f"(origin={_forigin or '-'}, type={_ftype}) · 对端是智能体，"
                                f"无人类在等回合末文本；回执只由显式协议消息承担",
                                flush=True,
                            )
                        elif _why == "return-to-origin":
                            print(
                                f"[flute] suppress reply-to-subagent (origin={_forigin}, type={_ftype})",
                                flush=True,
                            )
                        else:
                            print(
                                f"[flute] suppress reply-to-peer (origin={_forigin or '-'}, "
                                f"type={_ftype}, reason={_why}) · 已进上下文，不回话",
                                flush=True,
                            )
                        continue
                    # Send via flute adapter — await directly in the SSE event loop
                    # （同一投递层，仅适配器不同：kind 决定形态）
                    # 🔴 出站身份（docs/design/gateway.md §8.1）：**唤醒段在 process() 返回时
                    #    已结束**（身份随之复位），而这条回包是段**之后**才投的
                    #    —— 身份由成果显式带过来（``outbound_identity``），
                    #    不靠「寄存器里还剩着」（那是时序侥幸）。
                    results = await _deliver_out_async(
                        inbound_msg.chat_id, response_text,
                        kind=KIND_RESPONSE, adapter=flute_adapter,
                        sender=r.get("outbound_identity") or "",
                    )
                    # 🔴 被拒即失败（Flute-4 · 设计 §「被拒即失败（返回语义）」）：
                    #    投递结果**必须如实反映** —— 被对端拒（如 409 对话已终态）时
                    #    **不得**打印「已发送」。那是**假成功**：发送方据此以为送达，
                    #    于是**反复重试**（实测 2026-09-24：409 那一行的下一行就是
                    #    「Response sent … ✅」，两条自相矛盾的日志同时挂在现网上）。
                    _sent = [x for x in (results or []) if getattr(x, "success", False)]
                    if _sent:
                        print(f"[flute] Response sent to #{inbound_msg.chat_id}: {response_text[:80]}...", flush=True)
                    else:
                        _err = next(
                            (getattr(x, "error", "") for x in (results or [])
                             if getattr(x, "error", "")),
                            "",
                        )
                        print(
                            f"[flute] ⛔ Response REFUSED by #{inbound_msg.chat_id} "
                            f"(NOT delivered): {(_err or 'delivery failed')[:200]}",
                            flush=True,
                        )

            # ── 回合边界：收尾**单一写者**（投递归属 · 设计 §3.1/§3.2）────────
            # 位置在**所有结果处理之后**：本轮的产出要么已经作为**声明**登记，
            # 要么什么都没写 —— 这里把声明各投**一次**，无论成败都留下可见痕迹。
            await _finalize_flute_round(flute_adapter, inbound_msg)
        except Exception as e:
            print(f"[flute] Gateway error: {e}", flush=True)
            import traceback
            traceback.print_exc()
        finally:
            # 回合末清掉过程面归属：回合之外产生的状态行（心跳 / 收尾 / 别的通道）
            # 不该被当成这一路会话的 —— 与本函数的 `begin_round`／`finalize_round`
            # 同一生命周期（成对置位、成对清空）。清理本身失败不炸回合。
            clear_turn_origin(_turn_token)

    flute_adapter.on_message(_on_flute_message)
    # 牧笛就绪信号：服务端 `connected` 首帧（握手完成）—— 计入启动就绪播报。
    flute_adapter.on_connected(lambda _agent_id: _note_platform_ready("flute"))

    # 连接循环**归插件自己**（契约 I3 · `docs/contracts/adapter-contract.md`）：
    # 网关只把 ``run()`` 交给它自己的线程与事件循环 —— 不再直写 ``_running``、
    # 不再直跑 ``_ws_loop()``、也不再伸手去适配器模块 import 它的 WS 库。
    # 凭据登记 / 握手 / 重连退避 / 看门狗 / 断连处置全在适配器内部；
    # 线程语义（daemon、名字 ``flute-poll``）与接线前逐字一致。
    #
    # ⚠️ 停机（不在此处）：本网关的停机路径是**进程退出**（daemon 线程 + 上文的
    #    ``os._exit``），与接线前逐字一致；**不**在这里调 ``stop()`` —— 入站收据
    #    铁律要求「收到即留痕」，抢在收据路径之前置停止意图会让关停窗口内的入站帧
    #    无痕丢弃（见适配器 ``stop()`` 的说明）。
    # 会话义务状态写穿（GitHub #307）：写穿要显式 ``runtime.db`` ＋ ``profile_id``；
    # 回合边界（``note_open`` / ``finalize_round`` / ``mark_written``）与牧笛入站线程
    # （``clear_awaiting``）都没有回合绑定（ContextVar 是每线程一份）⇒ 进程级置位一次
    # （本进程只服务 ``PROFILE`` 这一个 profile）。位置在适配器线程启动**之前**：
    # 收到第一条入站帧时写穿目标已经就位。失败只留痕：写穿是旁路，绝不拦启动。
    try:
        flute_closure.configure_runtime(db_path=RUNTIME_DB_PATH, profile_id=PROFILE)
    except Exception as exc:  # noqa: BLE001
        print(
            f"[flute-closure] ⚠️ 会话状态写穿配置失败（会话状态读面不可用，"
            f"网关照常启动）: {type(exc).__name__}: {exc}",
            flush=True,
        )
    _flute_thread = run_adapter_in_thread(flute_adapter, name="flute-poll")
    # 启动补投（GitHub #306）：上一进程在回合边界前被 SIGTERM / 硬杀 ⇒ outbox 里
    # 还留着已声明没写出的收尾。独立线程 + 失败只留痕（旁路，绝不拦启动）。
    # 同一线程在补投之后做会话状态回灌（GitHub #307）。
    threading.Thread(
        target=_replay_pending_closures_on_startup,
        args=(flute_adapter,),
        daemon=True,
        name="flute-closure-replay",
    ).start()
    print(f"[flute] Started — endpoint: {_flute_endpoint}, channels: {_flute_channels}", flush=True)
    # Report startup status with Flute connectivity
    reporter.emit("gateway", reporter.locales.t("gateway.start",
        profile=PROFILE,
        platforms="飞书在线，牧笛在线" if _flute_enabled else "飞书在线",
        time=time.strftime("%Y-%m-%d %H:%M:%S")))

# ── Learning background task ──
# 复盘可**单独**关掉（约束「可开关 · 可摘除」）：profile.yaml 里写
#   deployment:
#     learning_review:
#       enabled: false
# 缺省 = 开（与既有行为逐字一致）；关掉只影响本段，不动其它任何流程。
# 另可**单独**关掉「阈值层」（同属「可开关 · 可摘除」）：
#       new_session_threshold: 3      # 有新会话 ≥ 3 条才复盘（缺省 3）
#                                     # <= 0 ⇒ 关掉阈值层，回到「有新会话就复盘」
# 非法值由 learning_task 兜底规范化（学习线程不会被配置错误打断）。
_learning_chat_id = _profile_config.get("deployment", {}).get("home_channel", {}).get("feishu_chat_id", "")
_learning_cfg = (
    (_profile_config.get("deployment", {}) or {}).get("learning_review") or {}
)
_learning_enabled = bool(_learning_cfg.get("enabled", True))
_learning_threshold = _learning_cfg.get("new_session_threshold", 3)
# 复盘结论回注的**写入侧**开关（同属「可开关 · 可摘除」）：
#   inject_insights: false ⇒ 复盘不再把结论写进收件箱（回到接线前，不写表）；
#   读取侧（入站回注）另有同名开关判断，两处一致时该层才真正生效。
# 条数上限 inject_top_n 由读取侧消费（写入侧只负责把结论有界地存下来）。
_learning_inject = bool(_learning_cfg.get("inject_insights", True))
if _learning_chat_id and _learning_enabled:
    from shepherd.gateway.learning_task import run_learning_loop
    _learning_thread = threading.Thread(
        target=lambda: asyncio.run(run_learning_loop(
            adapter=adapter,
            chat_id=_learning_chat_id,
            backend=backend,
            skills_dir=os.path.join(get_profile_dir(PROFILE), "skills"),  # L3 · agent 自创技能落 L3
            # 评估扫描**全层**（L3 → L2 共享 → L1 内置）：只扫 L3 时，L2/L1 的
            # 技能从不进复盘视野 —— 而复盘还据此给它们贴「闲置」标签。
            skill_scan_dirs=resolve_skill_dirs(PROFILE),
            profile_id=PROFILE,
            interval_hours=6,
            new_session_threshold=_learning_threshold,
            store_insights=_learning_inject,
        )),
        daemon=True,
        name="learning-loop",
    )
    _learning_thread.start()
    print(f"[learning] loop started — interval=6h "
          f"threshold={_learning_threshold} profile={PROFILE}", flush=True)
elif _learning_chat_id and not _learning_enabled:
    print(f"[learning] loop disabled by deployment.learning_review.enabled=false ({PROFILE})", flush=True)


# ── 分身回注消费：本体按锚点接续（docs/design/story-authority.md §八 ③）────────────────────
# 写方 = ``avatar_wake.deliver``（**任何**进程，三条结束路径都经它）；
# 读方 = 本体所在的**本进程**（跨进程以数据库为信号面 —— 与 cron 唤醒消费同款）。
#
# 🔴 「可触发」的含义：结论落库后**本体被主动触发**去接续原话题 ——
#    不需要人类先说话。定时触发的活尤其如此：人类视角里**根本没有触发者**
#    （卡片「风险与边界」2）⇒ 定时任务默认向人类汇报。
#
# 🔴 接续必须**按锚点**（story / conversation）：没有锚点的结论只能当新话题
#    ⇒ 接错话题（教训 story-a7ebb644）。锚点与四类处置写在注入文案里。

def _handoff_home_channel() -> str:
    """接续/汇报的人类落点 · Human landing spot for continuations.

    单一真源 = ``deployment.home_channel.feishu_chat_id``（与 /homechannel、
    系统通知、牧笛桥接同源）—— **不另辟配置入口**。
    """
    try:
        home = (_profile_config.get("deployment", {}) or {}).get("home_channel", {}) or {}
        return str(home.get("feishu_chat_id", "") or "")
    except Exception:
        return ""


def _handoff_human_user() -> str:
    """本 profile 的**人类门牌号**（``allowed_users`` 首个）· The human's open_id.

    为什么用**人类自己的** open_id 当合成入站的 ``user_id``：会话键 =
    ``(user_id, chat_id)`` ⇒ 只有这样，接续才落回**人类那条会话** ——
    这就是「本体回到原话题」在会话层面的含义（不是另开一条自说自话的会话）。

    ⚠️ ``allowed_users`` **未配** ⇒ 返回空串（**可发现的缺失**，别用假 id 冒充）。
    这时接续靠 :func:`_handoff_landing` 的**回落链**落地（docs/design/gateway.md §8.1 ②）。
    """
    users = sorted(u for u in _get_allowed_users() if u and u != "*")
    return users[0] if users else ""


#: 接续落点回落链开关（**默认值只写在** ``config_loader.DEFAULT_CONFIG``）
_HANDOFF_FALLBACK_FLAG = "flow.avatar.handoff_channel_fallback"


def _handoff_landing(home: str, human: str, target: dict) -> tuple[str, str]:
    """接续的**落点会话**与**会话键**（回落链）· Landing chat + session key.

    docs/design/gateway.md §8.2 ② 的裁定：``allowed_users`` **未配**时，接续此前 **100%
    失败** —— ``_handoff_human_user()`` 永远取不到人类门牌号 ⇒ 新功能在现网
    默认 profile 下「上线即失效」。那是**设计缺陷**，不是「让用户去配」。
    回落链（与既有「回落」判据同一纪律：**去向**必须有，且**不得静默**）：

      ① ``human`` 非空（``allowed_users`` 已配）⇒ **现状不变**：
         落 ``home or target``，会话键 = 人类 open_id（落回人类**那条**会话）；
      ② 未配 ⇒ **回落**到 ``home``（``deployment.home_channel.feishu_chat_id``
         = 「该智能体对人类说话的默认会话」）。接续目标是「**会话**」而不是
         「@某个 user」⇒ 会话键取**会话自己的 id**（``user_id = chat_id``）：
         人类在飞书那边**照样看得见**，且不伪造一个不存在的 open_id；
      ③ ``home`` 也没有 ⇒ 返回 ``("", "")`` ⇒ 调用方**告警**（不静默）。

    开关 ``flow.avatar.handoff_channel_fallback``（默认开）关掉 ⇒ 只认 ①
    （回到接线前的形态：未配即告警），**可单独摘除**。

    Returns:
        ``(chat_id, session_user_id)``；``("", "")`` = 无处可投（需告警）。
    """
    if human:
        return (str(home or (target or {}).get("target") or ""), human)
    if not home:
        return ("", "")
    try:
        from shepherd.config_loader import load_feature_flag

        if not bool(load_feature_flag(_HANDOFF_FALLBACK_FLAG, agent=PROFILE)):
            return ("", "")
    except Exception as exc:  # noqa: BLE001 - 开关坏掉按默认「开」（与既有开关同款）
        print(
            f"[handoff] ⚠️ 回落开关读取失败（{_HANDOFF_FALLBACK_FLAG}）⇒ 按默认「开」处理: {exc}",
            flush=True,
        )
    return (str(home), str(home))


def _synthetic_handoff_event(user_id: str, chat_id: str, text: str, record: dict) -> dict:
    """把回注结论包装成**飞书形态入站**（与真事件同构 ⇒ 同一条管线）.

    为什么复用飞书形态而不是另起一条注入通路：**接续就是一次正常入站** ——
    同一条管线才有 flow 识别 / 记忆闸门 / 会话焦点 / 投递分层 / 出站身份
    （另起一条 = 又一份平行实现，必漏）。

    🔴 **同时打出「唤醒本体」的框架标记**（docs/design/story-authority.md §6.2）：
    这一条入站的第一性身份 = **有结果要处理**（不是有活要干）⇒ 本体这一次处理
    处于**汇总模式**：只收敛 / 汇报 / 决策下一步，不下场执行。
    标记写在**载荷**里（``summary_mode.WAKE_KEY``，与 ``_flute_original`` 同层）：
    它是**框架产出这条消息时**写下的进程级事实，模型改不了 —— 判据因此不可伪造
    （写点唯一，就是这里）。
    """
    raw = {
        "event": {
            "message": {
                "message_id": f"handoff-{record.get('id') or 0}",
                "chat_id": chat_id,
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            "sender": {"sender_id": {"open_id": user_id}},
        }
    }
    try:
        from shepherd.flow import summary_mode as _summary

        # 🔴 总开关关掉 ⇒ **不标记**（回到接线前：载荷上不留这个键）。
        #    读侧另有开关判定（纵深防御），写侧这一处让「关」在载荷层面就成立。
        _enabled = _summary.enabled(PROFILE)
        if not _enabled:
            return raw

        # 锚点事实（优先级同 ``avatar_handoff.ANCHOR_FIELDS``：越靠前越精确）
        _anchor_kind = ""
        _anchor = ""
        for _field in ("story_id", "conversation_id", "message_id"):
            _value = str(record.get(_field) or "")
            if _value:
                _anchor_kind, _anchor = _field, _value
                break
        _summary.mark_wake(
            raw,
            wake_id=record.get("id"),
            by=str(record.get("by") or ""),
            anchor_kind=_anchor_kind,
            anchor=_anchor,
        )
    except Exception as exc:  # noqa: BLE001 - 标记层坏掉不得让接续投不出去
        # ⚠️ 标记失败 ⇒ 这一次就是**普通入站**（回到接线前）：能跑，但不收窄。
        print(f"[handoff] ⚠️ 汇总模式标记失败（本次按普通入站处理）: {exc}", flush=True)
    return raw


def _consume_handoff(record: dict) -> None:
    """宿主处理器：把一条回注结论**按锚点**交回本体管线（认领已由 poller 完成）."""
    from shepherd.flow import avatar_handoff as _handoff_mod

    hid = record.get("id")
    owner = str(record.get("owner") or "")
    # ── 归属判据：只消费**本 profile** 的结论（别人的功劳归别人的本体）──
    if owner and owner != PROFILE:
        print(
            f"[handoff] skip id={hid} owner={owner} ≠ {PROFILE}（跨 profile 由对方进程消费）",
            flush=True,
        )
        return

    home = _handoff_home_channel()
    target = _handoff_mod.continuation_target(record, home_channel=home)
    text = _handoff_mod.build_continuation(record, home_channel=home)
    user_id = _handoff_human_user()
    # ── 回落链（docs/design/gateway.md §8.2 ②）：allowed_users 未配 ⇒ 落 home_channel ──
    chat_id, session_user = _handoff_landing(home, user_id, target)
    print(
        f"[handoff] consume id={hid} owner={owner} by={record.get('by')} "
        f"waker={record.get('waker')} anchor={target['kind']}:{target['target'] or '-'} "
        f"({target['reason']})",
        flush=True,
    )
    print(
        f"[handoff] landing id={hid} chat={chat_id or '不可用'} "
        f"source={'allowed_users' if user_id else ('home_channel 回落' if chat_id else '无出口')} "
        f"session_key={'human_open_id' if user_id else ('chat_scoped' if chat_id else '-')}",
        flush=True,
    )
    if not chat_id or not session_user:
        # ⚠️ 无处可投 ⇒ **必须告警**（绝不静默）—— 与 docs/design/gateway.md §8.2 同一纪律：
        #    「哪条结论没交到本体眼前」必须可定位。
        print(
            f"[handoff] ⚠️ 无法接续 id={hid} owner={owner or '-'} "
            f"human={user_id or '未配 allowed_users'} "
            f"home_channel={home or '未配'} "
            f"target={target['kind']} · {target['reason']}",
            flush=True,
        )
        return

    # ── ①③ 呈现层（新增层 · 设计 §L2.9）: 排队 → 卡片 ────────────────────
    #    懒导入 ⇒ 呈现层坏掉 / 被摘除时，下面的接续**逐字照旧**（回到接线前）。
    #    ③ 排队：等人类那一轮跑完 ⇒ **不打断人类**；① 卡片：分身消息 ⇒ 卡片。
    _card_id = ""
    try:
        from shepherd.gateway import report_card as _report_card

        _card_id = _report_card.present_report(record, chat_id=chat_id) or ""
    except Exception as exc:  # noqa: BLE001 - 呈现层绝不拖垮接续（结论仍在收件箱）
        print(f"[handoff] ⚠️ 报表呈现层失败（按接线前继续接续）: {exc}", flush=True)

    try:
        _gw_timeout = _profile_config.get("runtime", {}).get("gateway_timeout", 300)
        results = _run_async(
            gateway.process(_synthetic_handoff_event(session_user, chat_id, text, record)),
            timeout=_gw_timeout,
        )
        answered = any(
            (r or {}).get("response") or (r or {}).get("error_notice_delivered")
            for r in (results or []) if isinstance(r, dict)
        )
        print(
            f"[handoff] 接续完成 id={hid} · 本体{'已' if answered else '未'}产出汇报"
            f"（目标 {chat_id}）",
            flush=True,
        )
        if not answered:
            # 接续跑了但没产出 ⇒ 人类看不到下文 —— 明确说出来（不静默）
            print(
                f"[handoff] ⚠️ id={hid} 本体未产出可见汇报（人类可能看不到下文）",
                flush=True,
            )
    except Exception as exc:  # noqa: BLE001 - 单条接续失败不拖垮消费循环
        print(f"[handoff] ⚠️ 接续失败 id={hid}: {exc}", flush=True)
    finally:
        # ── ② 本轮**结束** ⇒ 锚点必须清 ─────────────────────────────────
        #    不清的后果是**反向污染**：下一条人类消息的回复会被误挂进这张卡片
        #    的话题里 —— 「不污染主线」的对偶错误，同样得防。
        if _card_id:
            try:
                from shepherd.gateway import card_topic as _card_topic

                _card_topic.clear()
            except Exception as exc:  # noqa: BLE001 - 清理失败只记账（不抛出）
                print(f"[handoff] ⚠️ 话题锚点清理失败（id={hid}）: {exc}", flush=True)


def _start_handoff_consumer() -> None:
    """拉起回注消费循环（后台守护线程 · 由 ``avatar.handoff_poll_interval`` 控速）.

    🔴 **开关（硬约束）**：``flow.avatar.handoff_enabled=false`` ⇒ **不起线程**
    （连一丝后台活动都没有 —— 「关掉」必须是可验证的，不是「看不见就当他关了」）。
    """
    from shepherd.flow import avatar_handoff as _handoff_mod

    if not _handoff_mod.enabled(PROFILE):
        print(
            f"[handoff] 回注消费已关闭（{_handoff_mod.CONFIG_FLAG}=false）"
            f"—— 新增层整体回到接线前 profile={PROFILE}",
            flush=True,
        )
        return

    try:
        interval = float(
            ((_profile_config.get("deployment", {}) or {}).get("avatar", {}) or {})
            .get("handoff_poll_interval", 30)
        )
    except Exception:
        interval = 30.0

    poller = _handoff_mod.HandoffInboxPoller(
        PROFILE,
        _consume_handoff,
        interval=interval,
        claimer=f"gateway:{PROFILE}",
    )

    def _loop() -> None:
        try:
            asyncio.run(poller.run())
        except Exception:
            print("[handoff] consumer thread exited unexpectedly", flush=True)

    threading.Thread(target=_loop, daemon=True, name="handoff-inbox").start()
    print(
        f"[handoff] 回注消费已启动 — profile={PROFILE} interval={interval}s "
        f"未读={_handoff_mod.pending_count(PROFILE)}",
        flush=True,
    )


_start_handoff_consumer()


# ══════════════════════════════════════════════════════════════════════
# Knock consumer（门铃 · #243）— 目标**空闲**时唤醒本体
# ══════════════════════════════════════════════════════════════════════
# knock = 「留个话，再敲一下门」：话在统一 store（shared_memories ·
# predicate='knock'，见 shepherd.memory.knock），门由 gateway/knock_poller.py 敲。
# 语义（三种情形）与生命周期（退出 / 重连 / 租约）见该模块头；这里只做两件事：
#   ① 造一条**合成飞书形态入站** ⇒ 与真人消息同一条管线（同 flow / 记忆闸门 /
#      投递分层 / 出站身份）；通道 = 飞书（人类通道）⇒ ``_system_waker`` 返回空串
#      ⇒ 跑的是**本体**（无号 / 不占额度 / 不入分身队列）。
#   ② 用真实入站的串行队列（``_MSG_QUEUE``）投它 ⇒ 不并发打断人类那一轮。
# 间隔：profile.yaml 的 ``deployment.knock.poll_interval``（缺省 30s）。


def _synthetic_knock_event(user_id: str, chat_id: str, text: str, knock: dict) -> dict:
    """把 knock 唤醒包装成**飞书形态入站**（与真事件同构 ⇒ 同一条管线）.

    ⚠️ 与回注接续（:func:`_synthetic_handoff_event`）的区别：**不打汇总模式标记**
    —— knock 是「有事等你来做」，这一轮要下场接手，不是收敛汇报。也不打
    ``_flute_original`` 载荷（那是系统调度通道 = 分身唤醒）⇒ 判成人类通道 ⇒ 本体。
    """
    memory_id = str(knock.get("_memory_id") or "")
    return {
        "event": {
            "message": {
                "message_id": f"knock-{memory_id}",
                "chat_id": chat_id,
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            "sender": {"sender_id": {"open_id": user_id}},
        }
    }


def _consume_knock(knock: dict) -> bool:
    """宿主处理器：把一条 knock **交回本体管线**（认领已由 consumer 完成）.

    认领 / 消费由 ``gateway/knock_poller.py`` 负责（CAS + 租约）：这里抛出 ⇒ 它把
    该条 knock 放回 pending 下轮重试（不丢）；这里返回 ⇒ 它删行（不再投第二次）。
    """
    memory_id = str(knock.get("_memory_id") or "")
    home = _handoff_home_channel()
    chat_id, session_user = _handoff_landing(home, _handoff_human_user(), {"target": ""})
    if not chat_id or not session_user:
        # 无处可投 ⇒ **必须告警**（绝不静默），并让 consumer 放回该条 knock
        print(
            f"[knock] ⚠️ 无法唤醒 id={memory_id} event={knock.get('event')} — "
            f"无落点（allowed_users={_handoff_human_user() or '未配'} "
            f"home_channel={home or '未配'}）",
            flush=True,
        )
        raise RuntimeError("knock wake has no landing chat")

    text = _render_knock_message(knock)
    sender = {"sender_id": {"open_id": session_user}}
    raw = _synthetic_knock_event(session_user, chat_id, text, knock)
    # 走真实入站的**串行队列**（与真人消息同一个 worker）⇒ 不与人类那一轮并发
    _start_msg_worker()
    _MSG_QUEUE.put((raw, f"knock-{memory_id}", chat_id, sender))
    print(
        f"[knock] 🔔 唤醒本体 id={memory_id} event={knock.get('event')} "
        f"from={knock.get('from_agent') or '-'} → 落点会话已入队",
        flush=True,
    )
    return True


def _start_knock_consumer() -> None:
    """拉起 knock 消费循环（后台守护线程 · 随网关进程生灭）.

    关掉的方式：``deployment.knock.enabled=false`` ⇒ 不起线程（连一丝后台活动都没有）。
    """
    try:
        _knock_cfg = (_profile_config.get("deployment", {}) or {}).get("knock", {}) or {}
        if not bool(_knock_cfg.get("enabled", True)):
            print(
                f"[knock] 消费已关闭（deployment.knock.enabled=false）profile={PROFILE}",
                flush=True,
            )
            return
        interval = float(_knock_cfg.get("poll_interval", 30))
    except Exception:  # noqa: BLE001 - 配置读不到 ⇒ 用缺省间隔，不起线程才是真故障
        interval = 30.0

    def _loop() -> None:
        try:
            # 等模块初始化收尾（gateway / adapter 都在 import 期建）再开扫：
            # 首轮不该在 import 的半初始化态里醒人（手上有 pending knock 时会发生）
            time.sleep(min(5.0, max(0.0, interval)))
            asyncio.run(
                _run_knock_poller(
                    db_path=get_memory_db_path(),
                    agent_profile=PROFILE,
                    wake=_consume_knock,
                    is_busy=_human_turn_pending,
                    claimer=f"gateway:{PROFILE}",
                    interval=interval,
                )
            )
        except Exception:  # noqa: BLE001 - 线程体不得静默死掉（打印出来可定位）
            print("[knock] consumer thread exited unexpectedly", flush=True)

    threading.Thread(target=_loop, daemon=True, name="knock-consumer").start()
    print(
        f"[knock] 消费者已启动 — profile={PROFILE} interval={interval}s "
        f"（空闲时唤醒本体 · 广播不唤醒）",
        flush=True,
    )


_start_knock_consumer()


# ══════════════════════════════════════════════════════════════════════
# Wake subscription consumer（订阅唤醒 · 0.5.0 #317 4D）
# ══════════════════════════════════════════════════════════════════════
# 真源：docs/design/gateway.md §8.6（落点 = 订户本体，D6）。
# 消费本宿主 uid 的 mode=wake 订阅 ⇒ 命中事件**合并成一次**合成人类通道入站
# （knock 形态）进本体串行队列。不是分身：不打 ``WAKE_KEY``、不带
# ``_flute_original``、不调 ``avatar_wake``。id-only 内容；醒来后重读权威状态。
# 开关：profile.yaml 的 ``deployment.wake_subscriptions.enabled``（缺省 true）
#      —— 与 ``deployment.knock.enabled`` 无关（knock 关了不连带关订阅唤醒）。
# 间隔：``deployment.wake_subscriptions.poll_interval``（缺省 30s）。


def _synthetic_wake_subscription_event(
    user_id: str, chat_id: str, text: str, batch: dict
) -> dict:
    """把订阅唤醒包装成**飞书形态入站**（与真事件同构 ⇒ 同一条管线）.

    ⚠️ 与 knock 同纪律：**不打**汇总模式标记（这一轮要干活，不是收敛汇报）、
    **不带** ``_flute_original``（那是系统调度通道 = 分身唤醒）⇒ 判成人类通道
    ⇒ 唤醒的是**本体**。确定性 ``message_id`` = ``wake-sub:{订阅}:{末事件}``。
    """
    sid = str(batch.get("subscription_id") or "")
    last_event_id = str(batch.get("last_event_id") or "")
    return {
        "event": {
            "message": {
                "message_id": f"wake-sub:{sid}:{last_event_id}",
                "chat_id": chat_id,
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            "sender": {"sender_id": {"open_id": user_id}},
        }
    }


def _consume_wake_subscription(batch: dict) -> bool:
    """宿主处理器：把一次（合并后的）订阅唤醒交回本体管线.

    无落点 ⇒ **告警并抛出**（绝不静默降级成分身、绝不丢弃）：poller 据此保留游标
    下一轮重试。落点与 knock / 接续**同一去向**（home_channel / allowed_users 回落链）。
    """
    sid = str(batch.get("subscription_id") or "")
    event_ids = list(batch.get("event_ids") or [])
    key = str(
        batch.get("enqueue_key") or f"wake-sub:{sid}:{batch.get('last_event_id') or ''}"
    )
    home = _handoff_home_channel()
    chat_id, session_user = _handoff_landing(home, _handoff_human_user(), {"target": ""})
    if not chat_id or not session_user:
        print(
            f"[wake-sub] ⚠️ 无法唤醒 subscription={sid} events={event_ids} — "
            f"无落点（allowed_users={_handoff_human_user() or '未配'} "
            f"home_channel={home or '未配'}）⇒ 保留游标重试",
            flush=True,
        )
        raise RuntimeError("wake subscription has no landing chat")

    text = _render_wake_message(batch)
    sender = {"sender_id": {"open_id": session_user}}
    raw = _synthetic_wake_subscription_event(session_user, chat_id, text, batch)
    # 走真实入站的**串行队列**（与真人消息同一个 worker）⇒ 不与人类那一轮并发
    _start_msg_worker()
    _MSG_QUEUE.put((raw, key, chat_id, sender))
    print(
        f"[wake-sub] 🔔 唤醒本体 subscription={sid} events={event_ids} "
        f"→ 落点会话已入队 key={key}",
        flush=True,
    )
    return True


def _start_wake_subscription_consumer() -> None:
    """拉起 wake 订阅消费循环（后台守护线程 · 随网关进程生灭）.

    关掉的方式：``deployment.wake_subscriptions.enabled=false`` ⇒ 不起线程。
    宿主 uid 解析不到（``identity.authz_uid`` 为空）⇒ 告警并**不启动**（fail closed）。
    """
    try:
        _wake_cfg = (
            (_profile_config.get("deployment", {}) or {}).get("wake_subscriptions", {}) or {}
        )
        if not bool(_wake_cfg.get("enabled", True)):
            print(
                f"[wake-sub] 消费已关闭（deployment.wake_subscriptions.enabled=false）"
                f"profile={PROFILE}",
                flush=True,
            )
            return
        interval = float(_wake_cfg.get("poll_interval", 30))
        cooldown = float(_wake_cfg.get("cooldown", 60))
        max_batch = int(_wake_cfg.get("max_batch", 20))
    except Exception:  # noqa: BLE001 - 配置读不到 ⇒ 用缺省值（不起线程才是真故障）
        interval, cooldown, max_batch = 30.0, 60.0, 20

    self_uid = _resolve_wake_host_uid(PROFILE)
    if not self_uid:
        print(
            f"[wake-sub] ⚠️ 本宿主没有可用的订户 uid（fail closed）profile={PROFILE}"
            " ⇒ 不启动 wake 订阅消费",
            flush=True,
        )
        return

    flow_db_path = get_flow_db_path()
    wake_db_path = _default_wake_db_path(flow_db_path)

    def _loop() -> None:
        try:
            # 等模块初始化收尾（gateway / adapter 都在 import 期建）再开扫
            time.sleep(min(5.0, max(0.0, interval)))
            asyncio.run(
                _run_wake_subscription_poller(
                    profile=PROFILE,
                    subscriber_uid=self_uid,
                    flow_db_path=flow_db_path,
                    wake_db_path=wake_db_path,
                    wake=_consume_wake_subscription,
                    is_busy=_human_turn_pending,
                    interval=interval,
                    cooldown=cooldown,
                    max_batch=max_batch,
                )
            )
        except Exception:  # noqa: BLE001 - 线程体不得静默死掉（打印出来可定位）
            print("[wake-sub] consumer thread exited unexpectedly", flush=True)

    threading.Thread(target=_loop, daemon=True, name="wake-sub-consumer").start()
    print(
        f"[wake-sub] 消费者已启动 — profile={PROFILE} interval={interval}s "
        f"cooldown={cooldown}s max_batch={max_batch} flow_db={flow_db_path} "
        f"wake_db={wake_db_path}",
        flush=True,
    )


_start_wake_subscription_consumer()

# ── Cron scheduler（进程内调度，多实例租约排他）──
# 开关：profile.yaml 的 deployment.cron_enabled（默认 true，来自 config_loader 内置默认）。
# 未显式关闭即启动；显式设 false 则不启动、不查询、不执行。
from shepherd.cron.scheduler import start_cron_scheduler as _start_cron_scheduler

_start_cron_scheduler(PROFILE, _profile_config)

# ── 事件自动化 runner（进程内消费，单活 DB 租约排他 · 0.7.0 · #432 M2）──
# 开关：profile.yaml 的 deployment.automation.enabled（默认 true）+ mode（embedded /
# standalone）。embedded ⇒ 起守护线程；standalone ⇒ 网关不起（由
# `shepherd automation run` 常驻进程消费）。两个入口共用同一 lease 名，单活仍由
# flow.db 的 automation_runner_lease 保证。
from shepherd.flow.automation_runner import start_automation_runner as _start_automation_runner

_start_automation_runner(PROFILE, _profile_config)

# ── Subagent worker（进程内后台 worker · #231-b）──
# 开关：profile.yaml 的 deployment.subagent_worker.enabled（默认 true）。
# 与 cron scheduler 同一生命周期语义：daemon 线程随网关进程生灭；gateway 重启时
# 旧 attempt 的 lease（90s）过期后由新 worker 的 claim 走 reclaim 接管。
from shepherd.gateway.subagent_worker import start_subagent_worker as _start_subagent_worker

_start_subagent_worker(PROFILE, _profile_config)

client.start()
