"""CLI entry point — read config, read stdin, run agent loop, print response.

Usage:
    echo "msg" | python -m shepherd.cli
    echo "msg" | python -m shepherd.cli --session mychat
    python -m shepherd.cli --list-sessions
    python -m shepherd.cli --listen-feishu
    python -m shepherd.cli curator run --user <id>
    python -m shepherd.cli project create <name> --key KEY --path /abs/path [--path ...] [--primary N]
    python -m shepherd.cli project create <name> --key KEY --workspace-mode none  # 管理型项目
    python -m shepherd.cli project list | show <name> | add-path <name> <path> [--primary]
    python -m shepherd.cli project owner claim <name> --to <active human uid> --reason <text>
"""

from __future__ import annotations

import argparse, asyncio, getpass, json, os, sys, uuid
from pathlib import Path
from typing import Any

import yaml

from .profile_cli import handle_command as profile_handle, register_subparser as profile_register
from .context.builder import ContextBuilder, AgentContext
from .context.injection_config import resolve_injection_limits
from .context.window import compression_policy, declared_config_paths, resolve_context_window
from .memory_backend import ImprintBackend
from .core.loop import agent_loop
from .feishu import FeishuError, send_message
from .paths import get_memory_db_path
from .sessions import SessionStore
from .skills.loader import SkillLoader
from .tools.registry import ToolRegistry
from .tools import read_file, send_message, terminal, web_search, write_file


async def _build_context(
    profile: str | None,
    user_id: str | None,
    soul_md: str,
    tool_defs: list[dict],
    history: list[dict] | None,
    skills_dir: str,
) -> AgentContext | None:
    """Build AgentContext via ContextBuilder with memory injection.

    Returns None if ContextBuilder fails (graceful fallback to legacy path).
    """
    try:
        backend = ImprintBackend(db_path=get_memory_db_path())
        # 窗口与压缩策略走唯一算子（不在这里写死任何窗口数字）。
        # 带 origin 载入：intent 冲突（enabled:false + 调参键）要看「人写了哪些键」。
        from .config_loader import load_profile_config_with_origin

        config, origins = load_profile_config_with_origin(
            profile or "default", "~/.shepherd"
        )
        window = resolve_context_window(config)
        builder = ContextBuilder(
            backend=backend,
            db_path=get_memory_db_path(),
            skills_dir=skills_dir,
            compression=compression_policy(
                config, window=window, declared_paths=declared_config_paths(origins)
            ),
            injection_limits=resolve_injection_limits(config),
        )
        ctx = await builder.build(
            soul_md=soul_md,
            tool_defs=tool_defs,
            history=history,
            user_id=user_id,
            agent_profile=profile or "default",
        )
        return ctx
    except Exception:
        # Graceful fallback: ContextBuilder unavailable → legacy path
        return None


def _read_config(profile: str | None = None) -> dict:
    from .config_loader import load_profile_config
    return load_profile_config(profile or "default", "~/.shepherd")


class _RejectNameFlag(argparse.Action):
    """``project rename --name``：**解析期**就拒（稳定键 ``name`` 不可改）。

    为什么不用 argparse 的默认行为（未知参数 ⇒ ``unrecognized arguments``）：
    它的报错打的是**顶层** usage，看不到 ``--display-name``，用户只知道自己写错了、
    不知道该怎么写。这里用 ``parser.error`` 让 argparse 打出 **rename 子命令** 的
    usage（其中就有 ``--display-name``），并明确说「未知参数：--name」+「改显示名
    请用 --display-name」—— 既保留了「未知参数」这个事实，也给了下一步。

    ``help=argparse.SUPPRESS`` ⇒ 不出现在 ``--help`` 与 usage 里（它不是可用参数）。
    """

    def __call__(self, parser, namespace, values, option_string=None):  # noqa: D102
        parser.error(
            "unrecognized arguments: --name（`name` 是稳定引用键，永不改 · "
            "the stable key is immutable；改项目叫法请用 --display-name）"
        )


def _parse_args():
    p = argparse.ArgumentParser(description="Shepherd — AI Agent framework")
    # Agent loop flags
    p.add_argument("--feishu", action="store_true", help="Send response to Feishu")
    p.add_argument("--listen-feishu", action="store_true", help="Start Feishu listener")
    p.add_argument("--profile", default=None, help="Profile name")
    p.add_argument("--session", default=None, help="Session name for persistent memory")
    p.add_argument("--user-id", default=None, help="User ID for memory injection (e.g. ou_xxx)")
    p.add_argument("--list-sessions", action="store_true", help="List sessions and exit")

    # Subcommands
    subparsers = p.add_subparsers(dest="command")
    profile_register(subparsers)

    # worker subcommand
    worker_parser = subparsers.add_parser("worker", help="Kanban worker — execute a task")
    worker_parser.add_argument("--task-id", required=True, help="Task ID to execute")

    # cron subcommand
    cron_parser = subparsers.add_parser("cron", help="Cron job management")
    cron_sub = cron_parser.add_subparsers(dest="cron_action")

    cron_sub.add_parser("list", help="List cron jobs")

    cron_show = cron_sub.add_parser("show", help="Show one cron job")
    cron_show.add_argument("job_id", help="Job ID")

    cron_create = cron_sub.add_parser("create", help="Create a cron job")
    cron_create.add_argument("--name", required=True, help="Job name")
    cron_create.add_argument("--schedule", required=True, help="Cron expression (5 or 6 fields)")
    cron_create.add_argument(
        "--type", dest="job_type", default="script",
        help="Executor: script | hybrid | curator | backup | cleanup | agent (default: script)",
    )
    cron_create.add_argument("--id", dest="job_id", default=None, help="Job ID (default: generated)")
    cron_create.add_argument(
        "--owner", default=None,
        help="归属智能体 · Owning agent profile (mandatory for every job; "
             "defaults to $SHEPHERD_PROFILE)",
    )
    cron_create.add_argument(
        "--created-by", dest="created_by", default=None,
        help="创建者 · Creator identity: agent:<profile> | cli:<user> | system",
    )
    cron_create.add_argument(
        "--participation", default=None,
        help="参与程度 · Participation: script | hybrid | agent (default inferred from --type)",
    )
    cron_create.add_argument(
        "--agent-segment", dest="agent_segment", default=None,
        help="智能体接管环节 · Segment the agent takes over (mandatory when participation≠script)",
    )
    cron_create.add_argument(
        "--handoff-format", dest="handoff_format", default=None,
        help="交接物格式 · Handoff artifact format: json | text (hybrid jobs)",
    )
    cron_create.add_argument(
        "--delivery-target", dest="delivery_target", default="home",
        help="结果投递目标 · home (default) | origin | feishu:<chat_id> | flute:<agent>",
    )
    cron_create.add_argument(
        "--origin", default=None,
        help="创建时所在会话 · Origin session for --delivery-target origin",
    )
    cron_create.add_argument(
        "--reaction", default="on_failure",
        help="反应策略 · Reaction: always | on_failure (default) | never",
    )
    cron_create.add_argument(
        "--wake-budget", dest="wake_budget", type=int, default=None,
        help="唤醒频率上限（次/小时）· Wake budget per hour (default: 6)",
    )
    cron_create.add_argument("--command", dest="script_command", default=None,
                             help="Shell command (script part of a script/hybrid job)")
    cron_create.add_argument("--prompt", default=None, help="Prompt text (agent jobs)")
    cron_create.add_argument("--skills", default=None, help="Comma-separated skills")
    cron_create.add_argument(
        "--flow", default=None,
        help="Flow 模板 · Flow template (hybrid/agent only; enables the Story carrier)",
    )
    cron_create.add_argument(
        "--story-binding", dest="story_binding", default=None,
        help="Story 绑定模式 · Story binding: singleton (default with --flow) | "
             "per_run | window | none",
    )
    cron_create.add_argument(
        "--story-window", dest="story_window", default=None,
        help="窗口期粒度 · Story window grain (binding=window): day | week | month",
    )
    cron_create.add_argument(
        "--steps", default=None,
        help='静态编排步骤 · Static orchestration steps (JSON array or @file.json): '
             '[{"title": "...", "assignee": "...", "body": "..."}]',
    )
    cron_create.add_argument("--max-runs", type=int, default=None, help="Max executions (then disabled)")
    cron_create.add_argument("--timeout", type=int, default=600, help="Per-run timeout seconds")
    cron_create.add_argument(
        "--until", default=None,
        help=(
            "时间上限 · Time bound (YYYY-MM-DD ⇒ 23:59:59, or YYYY-MM-DD HH:MM[:SS]; "
            "local naive time, inclusive; no timezone offset / relative words)"
        ),
    )
    cron_create.add_argument("--reason", default=None,
                             help="变更原因 · Reason recorded in the change audit trail")
    # 041（#123）：调度策略 —— misfire / 重叠 / 抖动 / 命名资源锁
    cron_create.add_argument(
        "--misfire-policy", dest="misfire_policy", default=None,
        choices=("catch_up_once", "skip"),
        help="误点策略 · Misfire policy (default catch_up_once): catch_up_once | skip",
    )
    cron_create.add_argument(
        "--max-lateness-seconds", dest="max_lateness_seconds", type=int, default=None,
        help="最大迟到窗口秒数 · Max lateness seconds (0 = unlimited; 1..2592000)",
    )
    cron_create.add_argument(
        "--overlap-policy", dest="overlap_policy", default=None,
        choices=("queue", "skip"),
        help="重叠策略 · Overlap policy (default queue): queue | skip",
    )
    cron_create.add_argument(
        "--max-jitter-seconds", dest="max_jitter_seconds", type=int, default=None,
        help="抖动上限秒数 · Max jitter seconds (0..300; default 0)",
    )
    cron_create.add_argument(
        "--resource-locks", dest="resource_locks", default=None,
        help="命名资源锁 · Named resource locks (comma-separated or JSON array; ≤8 names)",
    )

    # update —— 任务定义变更（留痕：谁改的 / 何时 / 改了什么 / 为什么）
    cron_update = cron_sub.add_parser("update", help="Update a cron job definition (audited)")
    cron_update.add_argument("job_id", help="Job ID")
    cron_update.add_argument("--name", default=None)
    cron_update.add_argument("--schedule", default=None)
    cron_update.add_argument("--command", dest="script_command", default=None)
    cron_update.add_argument("--prompt", default=None)
    cron_update.add_argument("--skills", default=None)
    cron_update.add_argument(
        "--flow", default=None,
        help="Flow 模板 · Flow template (hybrid/agent only; enables the Story carrier)",
    )
    cron_update.add_argument(
        "--story-binding", dest="story_binding", default=None,
        help="Story 绑定模式 · Story binding: singleton | per_run | window | none",
    )
    cron_update.add_argument(
        "--story-window", dest="story_window", default=None,
        help="窗口期粒度 · Story window grain (binding=window): day | week | month",
    )
    cron_update.add_argument(
        "--steps", default=None,
        help='静态编排步骤 · Static orchestration steps (JSON array or @file.json)',
    )
    cron_update.add_argument("--max-runs", dest="max_runs", type=int, default=None)
    cron_update.add_argument("--timeout", dest="timeout", type=int, default=None)
    cron_update.add_argument(
        "--until", default=None,
        help=(
            "时间上限 · Time bound (YYYY-MM-DD ⇒ 23:59:59, or YYYY-MM-DD HH:MM[:SS]; "
            "local naive time, inclusive; humans may move it later or clear it)"
        ),
    )
    cron_update.add_argument(
        "--clear-until", dest="clear_until", action="store_true",
        help="清除时间上限（与 --until 二选一）· Clear the time bound",
    )
    cron_update.add_argument("--participation", default=None)
    cron_update.add_argument("--agent-segment", dest="agent_segment", default=None)
    cron_update.add_argument("--handoff-format", dest="handoff_format", default=None)
    cron_update.add_argument("--delivery-target", dest="delivery_target", default=None)
    cron_update.add_argument("--origin", default=None)
    cron_update.add_argument("--reaction", default=None)
    cron_update.add_argument("--wake-budget", dest="wake_budget", type=int, default=None)
    cron_update.add_argument("--by", dest="changed_by", default=None,
                             help="变更者 · Who changed it (default: $SHEPHERD_PROFILE / cli)")
    cron_update.add_argument("--reason", required=True,
                             help="变更原因 · Why (mandatory — the audit trail needs a reason)")
    # 041（#123）：调度策略
    cron_update.add_argument(
        "--misfire-policy", dest="misfire_policy", default=None,
        choices=("catch_up_once", "skip"),
        help="误点策略 · Misfire policy: catch_up_once | skip",
    )
    cron_update.add_argument(
        "--max-lateness-seconds", dest="max_lateness_seconds", type=int, default=None,
        help="最大迟到窗口秒数 · Max lateness seconds (0 = unlimited; 1..2592000)",
    )
    cron_update.add_argument(
        "--overlap-policy", dest="overlap_policy", default=None,
        choices=("queue", "skip"),
        help="重叠策略 · Overlap policy: queue | skip",
    )
    cron_update.add_argument(
        "--max-jitter-seconds", dest="max_jitter_seconds", type=int, default=None,
        help="抖动上限秒数 · Max jitter seconds (0..300)",
    )
    cron_update.add_argument(
        "--resource-locks", dest="resource_locks", default=None,
        help="命名资源锁 · Named resource locks (comma-separated / JSON array; empty string ⇒ clear)",
    )

    # audit —— 任务定义变更审计
    cron_audit = cron_sub.add_parser("audit", help="Show the job-definition change audit trail")
    cron_audit.add_argument("job_id", nargs="?", default=None, help="Job ID (omit for all)")
    cron_audit.add_argument("--limit", type=int, default=100)

    # wakes —— 唤醒收件箱（结果投递给归属智能体）
    cron_wakes = cron_sub.add_parser("wakes", help="Show the owner wake inbox (results)")
    cron_wakes.add_argument("--owner", default=None, help="Filter by owning agent profile")
    cron_wakes.add_argument("--limit", type=int, default=20)
    cron_wakes.add_argument("--pending", action="store_true",
                            help="Only un-consumed wakes")

    # stories —— Story 绑定索引（定时任务 → Story 实例，§2.3）
    cron_stories = cron_sub.add_parser(
        "stories", help="Show the Story bindings (job → story instance)"
    )
    cron_stories.add_argument("job_id", nargs="?", default=None, help="Job ID (omit for all)")
    cron_stories.add_argument("--limit", type=int, default=50)

    # runs —— 运行轮次只读投影（含 run_id / run 状态 / attempt 状态；0.3.1 S3-d）
    cron_runs = cron_sub.add_parser(
        "runs", help="Show cron run log rounds (run_id / run status / attempt)"
    )
    cron_runs.add_argument("job_id", nargs="?", default=None, help="Job ID (omit for all)")
    cron_runs.add_argument("--trigger-kind", dest="trigger_kind", default=None,
                           help="Filter by trigger kind (scheduled | manual)")
    cron_runs.add_argument("--owner", default=None,
                           help="Owner-scoped history (omit = local full view)")
    cron_runs.add_argument("--before-id", dest="before_id", type=int, default=None,
                           help="Cursor pagination: only rows with id < N (needs --owner)")
    cron_runs.add_argument("--limit", type=int, default=20)

    # delivery-retry / delivery-reconcile —— 只重试交付 / 对账（#122）
    cron_retry = cron_sub.add_parser(
        "delivery-retry", help="Resend delivery for a run (does NOT re-run the job)"
    )
    cron_retry.add_argument("run_id", help="Run ID (run_id column of cron_run_log)")
    cron_retry.add_argument("--target", default="",
                            help="Delivery target override (default: resolved target)")
    cron_reconcile = cron_sub.add_parser(
        "delivery-reconcile", help="Reconcile an unknown delivery attempt"
    )
    cron_reconcile.add_argument("attempt_id", type=int, help="Delivery attempt id")
    cron_reconcile.add_argument("--outcome", required=True,
                                choices=["delivered", "not_delivered", "unknown"],
                                help="Observed outcome")
    cron_reconcile.add_argument("--note", default="", help="Free-form note")
    cron_reconcile.add_argument("--by", default=None, help="操作者 · Who reconciled (default: cli)")

    for _action, _help in (("enable", "Enable a cron job"),
                           ("disable", "Disable a cron job"),
                           ("remove", "Remove a cron job"),
                           ("run-once", "Execute a cron job immediately, once")):
        _p = cron_sub.add_parser(_action, help=_help)
        _p.add_argument("job_id", help="Job ID")
        if _action != "run-once":
            _p.add_argument("--by", dest="changed_by", default=None,
                            help="操作者 · Who did it (default: $SHEPHERD_PROFILE / cli)")
    for _p in (cron_sub.choices["disable"], cron_sub.choices["enable"],
               cron_sub.choices["remove"]):
        _p.add_argument("--reason", default=None, help="变更原因 · Reason for the audit trail")

    # renew / revoke / grants —— 执行额度续期（#120 · 人用入口；人即批准人）
    cron_renew = cron_sub.add_parser(
        "renew", help="Renew a job's run allowance (recorded as a human-approved grant)"
    )
    cron_renew.add_argument("job_id", help="Job ID")
    cron_renew.add_argument(
        "--kind", choices=("extend", "persistent", "until"), default="extend",
        help="续期种类：extend 追加执行次数 / persistent 持久排班（无上限，带复核日期）"
             " / until 推后时间上限（需 --until）",
    )
    cron_renew.add_argument(
        "--add-runs", dest="add_runs", type=int, default=None,
        help="追加执行次数（kind=extend 必填，正整数）",
    )
    cron_renew.add_argument(
        "--until", default=None,
        help=(
            "新的时间上限（kind=until 必填；绝对值，必须严格晚于当前 until；"
            "YYYY-MM-DD ⇒ 当天 23:59:59，或 YYYY-MM-DD HH:MM[:SS]，本地朴素时间）"
        ),
    )
    cron_renew.add_argument(
        "--review-days", dest="review_days", type=int, default=None,
        help=f"复核日期（N 天后；默认 {30}，<= 365）",
    )
    cron_renew.add_argument(
        "--request-id", dest="request_id", default="",
        help="幂等键 · Idempotency key: same id applies at most one extension",
    )
    cron_renew.add_argument("--reason", default="", help="理由 · Reason (recorded)")
    cron_renew.add_argument("--by", dest="approved_by", default=None,
                            help="批准人 · Approver (default: cli:<OS user>)")
    cron_renew.add_argument("--by-name", dest="approved_by_name", default=None,
                            help="批准人显示名 · Approver display name")

    cron_revoke = cron_sub.add_parser("revoke", help="Revoke an active renewal grant")
    cron_revoke.add_argument("grant_id", help="Grant ID (see `shepherd cron grants`)")
    cron_revoke.add_argument("--reason", required=True, help="撤销原因 · Reason (recorded)")
    cron_revoke.add_argument("--by", dest="revoked_by", default=None,
                             help="操作者 · Who did it (default: cli:<OS user>)")

    cron_grants = cron_sub.add_parser("grants", help="Show the renewal approval trail")
    cron_grants.add_argument("job_id", nargs="?", default=None, help="Job ID (omit for all)")
    cron_grants.add_argument("--limit", type=int, default=100)

    # template —— 可移植 cron 模板：导出 / 预览 / 接管 / 分发 / 提案（#124 · 人类 CLI 专用）
    cron_template = cron_sub.add_parser(
        "template",
        help="Portable cron templates: export / preview / adopt / distribute / proposals",
    )
    tpl_sub = cron_template.add_subparsers(dest="template_action")

    tpl_export = tpl_sub.add_parser(
        "export", help="Export a job as a versioned template bundle (read-only)"
    )
    tpl_export.add_argument("job_id", help="Job ID")
    tpl_export.add_argument(
        "--template-id", dest="template_id", default=None,
        help="模板 id · Template id (default: the job's existing template id, else job-<job_id>)",
    )
    tpl_export.add_argument(
        "--out", default=None, help="写入路径 · Write bundle JSON here (default: stdout)"
    )

    def _add_template_source(sp) -> None:
        sp.add_argument("--file", dest="file", default=None, help="模板文件 · Bundle JSON file")
        sp.add_argument("--proposal", dest="proposal", type=int, default=None,
                        help="提案编号 · Proposal id (see `cron template proposals`)")
        sp.add_argument("--template-id", dest="template_id", default=None,
                        help="模板 id · Template id (required for multi-template bundles)")

    tpl_preview = tpl_sub.add_parser(
        "preview", help="Read-only preview: resolve owner / skills / flow / steps / target"
    )
    _add_template_source(tpl_preview)
    tpl_preview.add_argument("--owner", required=True,
                             help="本地归属 · Local owner profile to adopt as (never inherited)")
    tpl_preview.add_argument(
        "--delivery-target", dest="delivery_target", default=None,
        help="投递目标（必填，不默认 home）· Explicit delivery target (mandatory)",
    )
    tpl_preview.add_argument(
        "--map-assignee", dest="map_assignee", action="append", default=[], metavar="OLD=NEW",
        help="承接者映射 · Map a template step assignee to a local profile (repeatable)",
    )

    tpl_adopt = tpl_sub.add_parser(
        "adopt", help="Adopt a template locally (human CLI only — agents are blocked by SelfGuard)"
    )
    _add_template_source(tpl_adopt)
    tpl_adopt.add_argument("--owner", required=True,
                           help="本地归属 · Local owner profile to adopt as (never inherited)")
    tpl_adopt.add_argument(
        "--delivery-target", dest="delivery_target", default=None,
        help="投递目标（必填，不默认 home）· Explicit delivery target (mandatory)",
    )
    tpl_adopt.add_argument(
        "--map-assignee", dest="map_assignee", action="append", default=[], metavar="OLD=NEW",
        help="承接者映射 · Map a template step assignee to a local profile (repeatable)",
    )
    tpl_adopt.add_argument(
        "--recreate", action="store_true",
        help="接管记录存在但任务已不存在时，用同一修订重建 · Recreate an orphaned application",
    )
    tpl_adopt.add_argument("--by", dest="applied_by", default=None,
                           help="操作者 · Who adopted it (default: cli:<OS user>)")

    tpl_distribute = tpl_sub.add_parser(
        "distribute", help="Write proposals for recipients (creates no jobs, triggers no schedule)"
    )
    tpl_distribute.add_argument("bundle", help="模板文件 · Bundle JSON file")
    tpl_distribute.add_argument("--to", dest="recipients", required=True,
                                help="接收归属 · Comma-separated recipient owner names")
    tpl_distribute.add_argument("--batch-id", dest="batch_id", default=None,
                                help="批次号 · Batch id (default: batch-<sha256(templates)[:12]>)")
    tpl_distribute.add_argument("--note", default=None, help="随提案附言 · Free-form note")
    tpl_distribute.add_argument("--template-id", dest="template_id", default=None,
                                help="只分发指定模板（默认分发全部） · Only this template id "
                                     "(default: every template in the bundle)")
    tpl_distribute.add_argument("--by", dest="proposed_by", default=None,
                                help="分发人 · Who proposed it (default: cli:<OS user>)")

    tpl_proposals = tpl_sub.add_parser(
        "proposals", help="List template proposals for an owner (read-only)"
    )
    tpl_proposals.add_argument("--owner", required=True, help="接收归属 · Recipient owner")
    tpl_proposals.add_argument("--status", default=None, help="Filter by status (proposed | adopted)")
    tpl_proposals.add_argument("--limit", type=int, default=50)

    # project subcommand — 「项目路径」的人用入口（§13.5 缺口）
    # 智能体侧的对应入口是 tools/project_tool.py（project_create 需人类授权）；
    # 这里给**人**用：人建项目**不需要**再走审批（他自己就是授权方）。
    project_parser = subparsers.add_parser(
        "project", help="Project paths — create / list / show / add-path"
    )
    project_sub = project_parser.add_subparsers(dest="project_action")

    prj_create = project_sub.add_parser("create", help="Create a project with its paths")
    prj_create.add_argument("name", help="项目名（全局唯一，Story 按名引用）· Project name")
    prj_create.add_argument(
        "--key", dest="project_key", required=True, metavar="KEY",
        help="Issue 编号前缀（**必填**，2–6 位大写字母/数字，创建后不可改）· "
             "Project key / issue prefix (mandatory, immutable)",
    )
    prj_create.add_argument(
        "--path", dest="paths", action="append", default=[], metavar="P",
        help="项目路径（**绝对路径**，可重复；`--workspace-mode none` 时**不接受**）"
             "· Absolute path (repeatable)",
    )
    prj_create.add_argument(
        "--workspace-mode", dest="workspace_mode", default="integrated",
        choices=["integrated", "none"],
        help="工作区模式：integrated 有工程路径（默认，必须给 --path）/ "
             "none 管理型项目无工程（**不接受** --path）· Workspace mode",
    )
    prj_create.add_argument("--description", default="", help="项目描述 · Description")
    prj_create.add_argument(
        "--primary", default=None, metavar="N",
        help="哪条路径是 primary：--path 里的**序号**（从 0 起）或**路径本身**"
             "（默认第 0 条）· Which path is primary: index or the path itself",
    )
    prj_create.add_argument(
        "--created-by", dest="created_by", default=None,
        help="创建者标识（审计用）· Creator identity for audit (default: cli:<OS user>)",
    )
    prj_create.add_argument(
        "--owner", default=None, metavar="UID",
        help="项目 owner 的内核 uid（必须在身份账本里且 active）· "
             "Kernel uid of the project owner (must be active in the identity ledger)",
    )
    prj_create.add_argument(
        "--agent", default=None, metavar="UID",
        help="代建的 AI uid（可选，落 maintainer）· Optional AI uid to grant maintainer",
    )

    project_sub.add_parser("list", help="List projects")

    prj_show = project_sub.add_parser("show", help="Show one project")
    prj_show.add_argument("name", help="项目名或 id · Project name or id")

    # 改显示名（042）：name 是**稳定引用键**（Story 按名引用），这里改的是 display_name。
    # 🔴 刻意**不提供** ``--name``：argparse 见到它会报未知参数（usage 里带着
    #    --display-name），而不是让「改引用键」在 CLI 上变成一条看似可用的路。
    prj_rename = project_sub.add_parser(
        "rename", help="Set a project's display name (the stable key `name` is immutable)"
    )
    prj_rename.add_argument("name", help="项目名或 id · Project name or id")
    prj_rename.add_argument(
        "--display-name", dest="display_name", default=None, metavar="TEXT",
        help="新的显示名（**必填**，≤80 字符；**空串 = 清除**，显示回落 name）· New "
             "display name (required; empty string clears it)",
    )
    # 稳定键 name **不可改**：``--name`` 不是「未知的拼写错误」，而是「这条入口不存在」。
    # 用自定义 action 在解析期就拒，并让 argparse 打出带 --display-name 的 usage。
    prj_rename.add_argument(
        "--name", dest="_rejected_name", nargs="?", action=_RejectNameFlag,
        help=argparse.SUPPRESS,
    )
    prj_rename.add_argument(
        "--reason", default="", help="变更原因（进审计事件）· Reason for the audit trail",
    )
    prj_rename.add_argument(
        "--as", dest="actor", default=None, metavar="UID",
        help="操作者 uid（默认：项目里恰好只有一个 owner 时取它）· Acting uid "
             "(default: the project's sole owner)",
    )

    # 052（0.4.0 · #246/#283）：一次性 seed/backfill —— 显式设置项目 Task 序列的下一条号。
    # 存量手工编号项目（如已有 92 条 T-00-001..092）传 --next-value 93；现有行 task_key 保持 NULL。
    prj_seed = project_sub.add_parser(
        "seed-task-seq",
        help="One-off seed: set a project's Task sequence next_value (existing rows keep NULL task_key)",
    )
    prj_seed.add_argument("name", help="项目名或 id · Project name or id")
    prj_seed.add_argument(
        "--next-value", dest="next_value", type=int, required=True, metavar="N",
        help="下一条 Task 将发出的序号（如已有 92 条手工编号 ⇒ 93）· Next Task number to issue",
    )

    # 0.6.1 · #312：批量回填存量 Task 的 task_key（NULL → 值）。复用 #326 的受审计
    # 改号通道（task:reassign = maintainer 档）；整批单事务 + 可 --dry-run。
    prj_backfill = project_sub.add_parser(
        "backfill-task-keys",
        help="Backfill NULL task_key on a project's Tasks (audited re-key; dry-run supported)",
    )
    prj_backfill.add_argument("name", help="项目名或 id · Project name or id")
    prj_backfill.add_argument(
        "--from", dest="from_number", type=int, required=True, metavar="N",
        help="起始序号（>= 1；按创建顺序依次分配）· First Task number to assign",
    )
    prj_backfill.add_argument(
        "--dry-run", dest="dry_run", action="store_true",
        help="只打印将分配的 task → task_key 映射，不写库 · Print the mapping without writing",
    )
    prj_backfill.add_argument(
        "--as", dest="actor", default=None, metavar="UID",
        help="操作者 uid（默认：项目里恰好只有一个 owner 时取它）· Acting uid "
             "(default: the project's sole owner)",
    )

    prj_add = project_sub.add_parser("add-path", help="Add a path to a project")
    prj_add.add_argument("name", help="项目名或 id · Project name or id")
    prj_add.add_argument("path", help="绝对路径 · Absolute path")
    prj_add.add_argument(
        "--primary", action="store_true",
        help="设为 primary（默认 secondary；`workspace_mode=none` 的项目第一次必须 primary）"
             "· Make it the primary path",
    )
    prj_add.add_argument(
        "--alias", default="", help="路径别名（项目内唯一）· Path alias (unique per project)",
    )

    # 成员与首个 owner —— 授权初始化的人用入口（此前只有库函数，新部署无法自举）
    member_p = project_sub.add_parser(
        "member", help="Project members — list / add / remove / propose / approve"
    )
    member_sub = member_p.add_subparsers(dest="member_action")
    m_list = member_sub.add_parser("list", help="List active members")
    m_list.add_argument("name", help="项目名或 id · Project name or id")
    m_add = member_sub.add_parser(
        "add",
        help="Grant a role to a member (owner needs propose + approve)",
        description=(
            "Grant a role to a member. 角色 → 所需 self grant scopes 表见 "
            "docs/design/agent-ownership.md §四；scope 是全局授权（作用于所有项目），"
            "角色提升只提示缺项，绝不自动授予。"
        ),
    )
    m_add.add_argument("name", help="项目名或 id")
    m_add.add_argument("--uid", required=True, help="成员的内核 uid")
    m_add.add_argument("--role", default="developer",
                       choices=["reporter", "developer", "maintainer"],
                       help="角色（owner 不能直接 add：请用 member propose + approve）")
    m_add.add_argument("--by", default="", help="授予者 uid（默认：项目唯一的 owner）")
    m_rm = member_sub.add_parser("remove", help="Revoke a membership")
    m_rm.add_argument("name", help="项目名或 id")
    m_rm.add_argument("--uid", required=True, help="成员的内核 uid")
    m_rm.add_argument("--by", default="", help="操作者 uid（默认：项目唯一的 owner）")
    m_propose = member_sub.add_parser(
        "propose", help="Propose a grant (owner still requires human approve)"
    )
    m_propose.add_argument("name", help="项目名或 id")
    m_propose.add_argument("--uid", required=True, help="成员的内核 uid")
    m_propose.add_argument(
        "--role", default="developer",
        choices=["reporter", "developer", "maintainer", "owner"], help="角色",
    )
    m_propose.add_argument("--by", default="", help="提议者 uid（默认：项目唯一的 owner）")
    m_propose.add_argument("--reason", default="", help="提议原因 · Reason")
    m_approve = member_sub.add_parser(
        "approve", help="Approve a pending grant (human approver required)"
    )
    m_approve.add_argument("grant_id", help="pending grant id（propose 输出）")
    m_approve.add_argument(
        "--by", required=True, help="批准人 uid（必须是身份账本中的 active human）"
    )

    owner_p = project_sub.add_parser(
        "owner", help="First owner bootstrap — init / repair / claim (break-glass)"
    )
    owner_sub = owner_p.add_subparsers(dest="owner_action")
    o_init = owner_sub.add_parser("init", help="Set the first owner (empty project only)")
    o_init.add_argument("name", help="项目名或 id")
    o_init.add_argument("--uid", required=True, help="首任 owner 的内核 uid")
    o_init.add_argument("--by", default="", help="操作者标识（审计用，默认 cli:<OS user>）")
    o_repair = owner_sub.add_parser(
        "repair", help="Replace a stale/unrecognizable owner (e.g. cli:<OS user>)"
    )
    o_repair.add_argument("name", help="项目名或 id")
    o_repair.add_argument(
        "--from", dest="from_uid", required=True,
        help="当前不可认证的 active owner uid（cli:* / 非 active 账号）",
    )
    o_repair.add_argument(
        "--to", dest="to_uid", required=True,
        help="新 owner uid（身份账本中的 active 账号）",
    )
    o_repair.add_argument(
        "--by", required=True,
        help="操作人 uid（身份账本中的 active human）",
    )
    # break-glass owner claim（#130）：**只在没有活跃人类 owner 时**可用，且操作者
    # 必须由进程内证明（profile.yaml role: platform-admin + cgroup/unit）。刻意
    # **不提供 --by**：身份只来自 resolve_operator，argparse 见到 --by 即拒绝。
    o_claim = owner_sub.add_parser(
        "claim",
        help="Break-glass owner claim — only when the project has no active human owner",
        description=(
            "Assign an active human account as project owner when the project has no "
            "active human owner. 操作者必须是已被证明的 platform-admin（profile.yaml "
            "role: platform-admin + cgroup/unit 证明）；--reason 必填，写进专用审计事件 "
            "owner.breakglass_claimed。项目一旦有活跃人类 owner，本入口即拒绝。"
        ),
    )
    o_claim.add_argument("name", help="项目名或 id · Project name or id")
    o_claim.add_argument(
        "--to", dest="to_uid", required=True, metavar="UID",
        help="目标 owner：身份账本中的 active human uid · Target active human uid",
    )
    o_claim.add_argument(
        "--reason", required=True,
        help="break-glass 理由（必填，进审计事件）· Reason (required)",
    )

    # 邮箱预置 · Email invitations（#18 MVP）—— 人用入口：导入 / 列 / 撤销 / 补偿
    # 设计：docs/design/email-invitations.md。**不发邮件**：CLI 拿到 CSV 就落 pending 邀请，
    # 本人首次用企业 IAM 登录时由嵌入令牌的 email/email_verified claim 自动认领。
    invite_p = project_sub.add_parser(
        "invite", help="Email invitations — import / list / revoke / reconcile"
    )
    invite_sub = invite_p.add_subparsers(dest="invite_action")

    inv_import = invite_sub.add_parser(
        "import", help="按邮箱批量预置人员（CSV）· Import people by email from a CSV"
    )
    inv_import.add_argument("--tenant", required=True, help="租户名（工作台）· Tenant")
    inv_import.add_argument(
        "--project", default="",
        help="默认项目（名或 id）；CSV 的 project 列可按行覆盖 · Default project",
    )
    inv_import.add_argument(
        "--role", default="developer",
        choices=["reporter", "developer", "maintainer", "owner"],
        help="默认角色；owner 一律拒绝（走 propose_grant + 人类批准）· Default role",
    )
    inv_import.add_argument("--by", default="", help="邀请人 uid（必须是项目有效成员）· Inviter uid")
    inv_import.add_argument(
        "--expires", default="",
        help="默认有效期（YYYY-MM-DD / YYYY-MM-DD HH:MM:SS / Nd；默认 7 天）· Expiry",
    )
    inv_import.add_argument("--file", required=True, help="人员 CSV（必填列 email）· CSV path")
    inv_import.add_argument(
        "--dry-run", action="store_true", help="只校验不落库 · Validate without writing"
    )
    inv_import.add_argument("--json", action="store_true", help="以 JSON 输出报告 · JSON report")

    inv_list = invite_sub.add_parser("list", help="列邀请 · List invitations")
    inv_list.add_argument("--tenant", required=True, help="租户名 · Tenant")
    inv_list.add_argument("--project", default="", help="只看一个项目 · Filter by project")
    inv_list.add_argument(
        "--state", default="", choices=["", "pending", "claimed", "revoked", "expired"],
        help="只看某状态 · Filter by state",
    )
    inv_list.add_argument("--json", action="store_true", help="以 JSON 输出 · JSON output")

    inv_revoke = invite_sub.add_parser("revoke", help="撤销一条 pending 邀请 · Revoke")
    inv_revoke.add_argument("invitation_id", help="邀请 id · Invitation id")
    inv_revoke.add_argument("--by", default="", help="操作人 uid · Actor")
    inv_revoke.add_argument("--reason", default="", help="撤销原因 · Reason")

    inv_rec = invite_sub.add_parser(
        "reconcile", help="补偿：重试未落地的成员授予 · Retry pending grants"
    )
    inv_rec.add_argument("--limit", type=int, default=100, help="本次最多重试几条（默认 100）")
    inv_rec.add_argument("--json", action="store_true", help="以 JSON 输出 · JSON output")

    # gate subcommand — 发布门禁开关（**人用**；写 gate_policy + domain_events 留痕）
    # 设计：docs/design/release-gate.md；接入指南 §10。口径只在 gate.py 一处：
    # 这里只负责解析参数与上屏，不另写 SQL、不另判「开没开闸」。
    gate_parser = subparsers.add_parser(
        "gate", help="Release gate switch — status / enable / disable（门禁开关）"
    )
    gate_sub = gate_parser.add_subparsers(dest="gate_action")

    gate_status = gate_sub.add_parser("status", help="门禁状态（按项目）· Show gate state")
    gate_status.add_argument(
        "--project", default=None,
        help="只看一个项目（id 或 name；global/(全局)/* = 全局行）· Filter to one project",
    )
    gate_status.add_argument(
        "--db", default=None,
        help="flow.db 路径（默认 SHEPHERD_FLOW_DB_PATH / $SHEPHERD_HOME/data/flow.db）",
    )

    for _action, _action_help in (
        ("enable", "开闸：写 gate_policy(project_id, enforce=1)（幂等）· Turn the gate on"),
        ("disable", "关闸：本项目行 enforce=0（幂等）· Turn the gate off"),
    ):
        _gate_p = gate_sub.add_parser(_action, help=_action_help)
        _gate_p.add_argument(
            "--project", required=True,
            help="项目 id 或 name；global / (全局) / * = 全局行（作用于所有项目）",
        )
        if _action == "enable":
            _gate_p.add_argument(
                "--enforce", action="store_true",
                help="显式声明开闸即阻断（与默认行为一致；脚本里写上以自证意图）",
            )
        _gate_p.add_argument(
            "--by", default=None, help="变更人 · Who (default: cli:<OS user>)",
        )
        _gate_p.add_argument(
            "--db", default=None,
            help="flow.db 路径（默认 SHEPHERD_FLOW_DB_PATH / $SHEPHERD_HOME/data/flow.db）",
        )

    # inventory subcommand — framework-inventory.md 生成器（代码的派生物）
    inv_parser = subparsers.add_parser(
        "inventory", help="Inventory — regenerate framework-inventory.md"
    )
    inv_parser.add_argument(
        "--refresh", action="store_true",
        help="重新生成 framework-inventory.md（生成器 AST 扫描，非人写文档）",
    )
    inv_parser.add_argument(
        "--output", default=None,
        help="输出路径（默认 <仓库根>/framework-inventory.md）",
    )
    inv_parser.add_argument(
        "--compact", action="store_true",
        help="打印代码地图 compact 摘要（模块名 → 一行职责，不写文件）",
    )

    # ownership subcommand — 归属绑定的运维入口（P1c；P2 门户之前的**过渡**入口）
    # 口径只在 identity_ownership（状态机 / 错误码 / 授权清单）：这里只解析参数、
    # 调领域层、把结果上屏 —— 不写 SQL、不自己判「能不能确认 / 能不能撤销」。
    own_parser = subparsers.add_parser(
        "ownership",
        help="Agent ownership binding — request / confirm / revoke / grants / show / list / reconcile",
    )
    own_sub = own_parser.add_subparsers(dest="ownership_action")

    own_request = own_sub.add_parser(
        "request", help="发起归属请求（返回一次性 claim token）· Ask to be owned"
    )
    own_request.add_argument("--agent", required=True, help="智能体 uid · Agent uid")
    own_request.add_argument("--owner", required=True, help="目标 owner（人类 uid）· Target owner uid")
    own_request.add_argument(
        "--ttl", type=int, default=900, help="请求有效期秒数（默认 900）· TTL seconds"
    )
    own_request.add_argument(
        "--idempotency-key", dest="idempotency_key", default=None,
        help="幂等键：同键重放返回同一 request_id（默认按本次调用生成）",
    )

    own_confirm = own_sub.add_parser(
        "confirm", help="目标 owner 本人确认绑定 · The target owner confirms"
    )
    own_confirm.add_argument("--request", dest="request_id", required=True, help="请求 id · Request id")
    own_confirm.add_argument(
        "--actor", required=True, help="操作人 uid（必须是请求里的目标 owner）· Actor uid"
    )
    own_confirm.add_argument(
        "--grant", dest="grants", action="append", default=None,
        help="确认时一并授予的作用域（可重复）· Extra scopes to grant",
    )

    own_revoke = own_sub.add_parser("revoke", help="撤销绑定（owner 本人或管理员）· Revoke")
    own_revoke.add_argument("--agent", required=True, help="智能体 uid · Agent uid")
    own_revoke.add_argument("--actor", required=True, help="操作人 uid · Actor uid")
    own_revoke.add_argument(
        "--admin", action="store_true", help="以管理员身份撤销（actor_kind='admin'）"
    )
    own_revoke.add_argument("--reason", default="", help="撤销原因（写进审计）· Reason")

    # #51 P5b · owner 自管授权：完整替换（带版本号防空写覆盖）。
    # 🔴 CLI 同样过 owner 天花板（与 HTTP 共用 ``flow/grant_ceiling``）—— 运维入口
    # 不是绕过口：一个人自己都没资格授的作用域，命令行也不该写得进去。
    own_grants = own_sub.add_parser(
        "grants", help="替换授权集合（owner 本人；owner 天花板）· Replace grants"
    )
    grants_sub = own_grants.add_subparsers(dest="grants_action")
    grants_set = grants_sub.add_parser(
        "set",
        help="**完整替换**某 agent 的授权集合 · Replace the whole grant set",
        description=(
            "Replace the whole self/owner grant set for an agent. 角色 → 所需 self "
            "scopes 表见 docs/design/agent-ownership.md §四；scope 是全局授权，"
            "完整替换必须带上要保留的全部 --grant。"
        ),
    )
    grants_set.add_argument("--agent", required=True, help="智能体 uid · Agent uid")
    grants_set.add_argument(
        "--actor", required=True, help="操作人 uid（必须是当前 owner）· Actor uid"
    )
    grants_set.add_argument(
        "--grant", dest="grants", action="append", default=None,
        help="要授予的作用域（可重复；完整替换的**全部**内容）· Scope to grant",
    )
    grants_set.add_argument(
        "--clear", action="store_true",
        help="清空授权集合（空集合合法；不给 --grant 时必须显式给这个 flag）",
    )
    grants_set.add_argument(
        "--revision", type=int, default=None,
        help="期望的当前 revision（给了就做丢失更新防护）· Expected revision",
    )
    grants_set.add_argument("--reason", default="", help="说明（写进审计）· Reason")

    own_show = own_sub.add_parser("show", help="查看某 agent 的归属与授权（只读）· Show one")
    own_show.add_argument("--agent", required=True, help="智能体 uid · Agent uid")

    own_list = own_sub.add_parser("list", help="列出某个 owner 名下的 agent（只读）· List")
    own_list.add_argument("--owner", required=True, help="人类 uid · Owner uid")
    own_list.add_argument(
        "--include-revoked", dest="include_revoked", action="store_true",
        help="连已撤销的绑定一起列 · Include revoked",
    )

    own_reconcile = own_sub.add_parser(
        "reconcile", help="只读盘点：存量凭据缺 revision / owner 的智能体 · Read-only reconcile"
    )
    own_reconcile.add_argument(
        "--dry-run", dest="dry_run", action="store_true",
        help="只报告不改库（**默认行为**；保留该 flag 仅为兼容既有脚本）",
    )
    own_reconcile.add_argument(
        "--db", default=None,
        help="flow.db 路径（默认 SHEPHERD_FLOW_DB_PATH / $SHEPHERD_HOME/data/flow.db）",
    )

    # #51 P5a · 默认授权回填（幂等）。**缺省只报告**：写库必须显式 `--apply`——
    # 「查一下」与「改一批人的权限」是两种动作，不能共用一个默认值。
    own_backfill = own_sub.add_parser(
        "backfill-grants",
        help="回填：给「有 active 绑定、零授权」的智能体补默认 self 七项（幂等）· Backfill",
    )
    own_backfill.add_argument(
        "--apply", action="store_true",
        help="真的写库（缺省只报告要补谁）· Write for real (default: dry run)",
    )
    own_backfill.add_argument(
        "--actor", default="", help="记进审计的操作人 uid（缺省记 system）· Actor uid",
    )

    # 0.1.4 · 身份卫生：存量 agent profiles → 身份账本（幂等，显式命令）。
    own_import_agents = own_sub.add_parser(
        "import-agents",
        help="导入存量 agent profiles 身份到身份账本（幂等）· Import existing agent profiles",
    )
    own_import_agents.add_argument(
        "--profiles-dir", dest="profiles_dir", default=None,
        help="profiles 目录（缺省 SHEPHERD_PROFILES_DIR / $SHEPHERD_HOME/profiles）",
    )

    # 0.1.4 · 身份卫生：``project_members`` 旧 profile 名别名迁移。
    # **缺省只报告**，写库必须显式 ``--apply``；`--by` 必填，apply 时必须是 active human。
    own_migrate_aliases = own_sub.add_parser(
        "migrate-member-aliases",
        help="迁移 project_members 里的旧 profile 名别名（缺省只报告）· Migrate member aliases",
    )
    own_migrate_aliases.add_argument(
        "--apply", action="store_true",
        help="真的写库（缺省只报告计划）· Write for real (default: dry run)",
    )
    own_migrate_aliases.add_argument(
        "--by", required=True,
        help="操作人 uid（apply 时必须是身份账本里的 active human）· Acting human uid",
    )
    own_migrate_aliases.add_argument(
        "--flow-db", dest="flow_db", default=None,
        help="flow.db 路径（默认 SHEPHERD_FLOW_DB_PATH / $SHEPHERD_HOME/data/flow.db）",
    )
    own_migrate_aliases.add_argument(
        "--identity-db", dest="identity_db", default=None,
        help="identity.db 路径（默认 SHEPHERD_IDENTITY_DB / $SHEPHERD_HOME/data/identity.db）",
    )

    # 0.7.1 · #442 M6 · identity 全局属性 / 集成 scope（进程内管理员入口）
    idn_parser = subparsers.add_parser(
        "identity",
        help="Identity attributes / app scopes — 身份全局属性与集成 scope（管理员入口）",
    )
    idn_sub = idn_parser.add_subparsers(dest="identity_action")

    idn_attr = idn_sub.add_parser(
        "attribute", help="identity 全局属性 · Identity attributes"
    )
    idn_attr_sub = idn_attr.add_subparsers(dest="identity_attribute_action")
    idn_attr_set = idn_attr_sub.add_parser(
        "set",
        help="管理员 override 写 / 清除一个 identity 属性（进程内，恒 override=true）· Set",
    )
    idn_attr_set.add_argument("uid", help="目标身份 uid · Target uid")
    idn_attr_set.add_argument("--key", dest="field_key", required=True, help="字段 key · Field key")
    idn_attr_set.add_argument(
        "--value", default=None, help="JSON 值（字符串要带引号）· JSON value"
    )
    idn_attr_set.add_argument(
        "--clear", action="store_true", help="清除该字段值（与 --value 二选一）· Clear"
    )
    idn_attr_set.add_argument(
        "--expected-revision", dest="expected_revision", type=int, default=None,
        help="期望当前 revision（给了就做丢失更新防护）· Expected revision",
    )
    idn_attr_set.add_argument(
        "--reason", required=True, help="必填：为什么 override（写进审计事件，≤500）· Reason"
    )

    idn_scope = idn_sub.add_parser(
        "app-scope", help="app 集成 scope 运营入口 · App integration scopes"
    )
    idn_scope_sub = idn_scope.add_subparsers(dest="identity_app_scope_action")
    idn_scope_set = idn_scope_sub.add_parser(
        "set",
        help="完整替换某 app 的 identity 属性 scope（--scopes '' = 收回）· Replace scopes",
    )
    idn_scope_set.add_argument("uid", help="app uid · App uid")
    idn_scope_set.add_argument(
        "--scopes", required=True,
        help="逗号分隔 scope（身份属性闭集：identity:attributes:write / identity:attributes:sync；空串 = 收回）",
    )

    # 0.8.0 · #405 M3 · 显式身份链接（alias → canonical）—— 唯一入口 proven platform-admin。
    # 默认 dry-run（只读预览）；--apply 才落库。刻意**没有** --by：操作者只来自
    # profile_cli.operator.resolve_operator 的进程内证明（§4.3）。
    idn_link = idn_sub.add_parser(
        "link",
        help="显式身份链接 alias → canonical（默认 dry-run；--apply 才写）· Link alias to canonical",
        description=(
            "把聊天侧 / 弱侧 uid（alias）显式链接到 IdP 登录侧规范 uid（canonical）。"
            "默认 dry-run（只读预览，跑完全部前置校验并列出双方绑定与受影响归属计数）；"
            "--apply 需要进程内已证明的 platform-admin（无 --by），写 identity_links 行 + "
            "domain_events（identity.link_created）。"
        ),
    )
    idn_link.add_argument("alias_uid", help="被指向方（聊天侧 / 弱侧 uid）· Alias uid")
    idn_link.add_argument(
        "--to", dest="canonical_uid", required=True, metavar="UID",
        help="规范 uid（IdP 登录侧，须持 active 登录侧绑定）· Canonical uid",
    )
    idn_link.add_argument(
        "--reason", required=True, help="必填：为什么链接（写进审计事件）· Reason (required)"
    )
    idn_link.add_argument(
        "--apply", action="store_true", help="真的落库（默认 dry-run）· Apply the write"
    )
    idn_link.add_argument("--json", action="store_true", help="输出 JSON · Print JSON")

    idn_links = idn_sub.add_parser(
        "links", help="列出显式身份链接（只读）· List identity links (read-only)"
    )
    idn_links.add_argument(
        "--all", dest="include_revoked", action="store_true",
        help="包含已撤销（revoked）行 · Include revoked links",
    )
    idn_links.add_argument("--json", action="store_true", help="输出 JSON · Print JSON")

    idn_unlink = idn_sub.add_parser(
        "unlink",
        help="撤销显式身份链接（默认 dry-run；--apply 才写）· Revoke an identity link",
    )
    idn_unlink.add_argument("alias_uid", help="alias uid · Alias uid")
    idn_unlink.add_argument(
        "--reason", required=True, help="必填：为什么撤销（写进审计事件）· Reason (required)"
    )
    idn_unlink.add_argument(
        "--apply", action="store_true", help="真的落库（默认 dry-run）· Apply the write"
    )
    idn_unlink.add_argument("--json", action="store_true", help="输出 JSON · Print JSON")

    # 0.8.0 · #405 M4 · 旧审批归属清点与修复（默认 dry-run；--apply 需证明的 platform-admin）。
    idn_repair = idn_sub.add_parser(
        "repair-approval-ownership",
        help="旧审批归属清点与修复（默认 dry-run；--apply 才写）· Repair approval-minted ownership",
        description=(
            "只清点 / 修复旧审批误铸的归属：active link alias A → canonical B + "
            "projects.created_by=A + A 的 active owner 行 + 无 pending_grants 指向 A。"
            "默认 dry-run（只读、零写入）；--apply 需要进程内已证明的 platform-admin + "
            "--reason，先强制备份再单事务写入 + 审计事件。"
        ),
    )
    idn_repair.add_argument(
        "--alias", dest="alias_uid", default="",
        help="只处理该 alias uid · Limit to one alias uid",
    )
    idn_repair.add_argument(
        "--reason", default="",
        help="--apply 必填：修复理由（写进审计事件）· Reason required with --apply",
    )
    idn_repair.add_argument(
        "--apply", action="store_true",
        help="真的落库（先备份，单事务写入）· Apply the repair",
    )
    idn_repair.add_argument("--json", action="store_true", help="输出 JSON · Print JSON")

    # soul subcommand — 框架内置 SOUL 的**只读**查看入口
    # 「人能看，改不了」：写保护在 security/self_guard.py（souls/*.md = 铁底线），
    # 本入口只有 list / show —— 没有任何写入形态。
    soul_parser = subparsers.add_parser(
        "soul", help="Framework SOUL viewer (read-only) — 框架内置 SOUL 只读查看"
    )
    soul_sub = soul_parser.add_subparsers(dest="soul_action")
    soul_sub.add_parser("list", help="列出框架内置 SOUL · List framework SOULs")
    soul_show = soul_sub.add_parser("show", help="打印一份框架 SOUL · Print one SOUL")
    soul_show.add_argument("name", help="SOUL 名（不含扩展名）· SOUL name without extension")
    soul_show.add_argument(
        "--lang", default="zh", choices=["zh", "en"],
        help="语言：zh（默认）或 en（英文镜像缺失时回落中文）",
    )

    # workspace — 工作区落点与临时区生命周期（人 / 运维入口）
    # 与工具 ``workspace`` 同一套库（workspace/lifecycle.py），只是按「区」分组。
    ws_parser = subparsers.add_parser(
        "workspace",
        help="工作区落点与临时区生命周期 · Workspace landing zones / scratch lifecycle",
    )
    ws_parser.add_argument(
        "--base", dest="workspace_base", default=None,
        help="工作区根覆盖（默认 SHEPHERD_WORKSPACE / workspace.mode 解析）· Workspace root",
    )
    ws_sub = ws_parser.add_subparsers(dest="workspace_action")

    ws_scratch = ws_sub.add_parser("scratch", help="临时区 · Scratch area")
    scratch_sub = ws_scratch.add_subparsers(dest="scratch_action")

    sc_check = scratch_sub.add_parser(
        "check", help="检查未处置文件（非零退出 = 有未处置）· Check for unsettled files"
    )
    sc_check.add_argument("--task-id", default="", help="任务 id · Task id")
    sc_check.add_argument("--story-id", default="", help="需求单 id · Story id")
    sc_check.add_argument("--agent", default="", help="profile（缺省 SHEPHERD_PROFILE）· Agent")
    sc_check.add_argument("--json", action="store_true", help="输出 JSON · Print JSON")

    sc_sweep = scratch_sub.add_parser(
        "sweep", help="按 TTL 清扫（默认只报告，--apply 才动手）· Sweep (dry-run by default)"
    )
    sc_sweep.add_argument("--apply", action="store_true", help="真的执行 · Apply the sweep")
    sc_sweep.add_argument("--json", action="store_true", help="输出 JSON · Print JSON")

    ws_knowledge = ws_sub.add_parser("knowledge", help="知识库 · Knowledge base")
    knowledge_sub = ws_knowledge.add_subparsers(dest="knowledge_action")

    kb_promote = knowledge_sub.add_parser(
        "promote", help="把 scratch / handoff 文件**移动**进知识库 · Promote (move) into the KB"
    )
    kb_promote.add_argument("source", help="源文件（相对工作区根）· Source path")
    kb_promote.add_argument(
        "--to", default="", help="知识库内目标目录（缺省 inbox）· Target dir inside the KB"
    )
    kb_promote.add_argument(
        "--project", default="", help="项目 id（进 projects/<id>/knowledge）· Project id"
    )
    kb_promote.add_argument("--task-id", default="", help="记进账本的任务 id · Task id")
    kb_promote.add_argument("--agent", default="", help="记进账本的调用者 · Agent")

    kb_discard = knowledge_sub.add_parser(
        "discard", help="把 scratch 文件丢进隔离区（不是删除）· Discard into quarantine"
    )
    kb_discard.add_argument("source", help="源文件（相对工作区根）· Source path")
    kb_discard.add_argument("--reason", default="", help="理由 · Reason")
    kb_discard.add_argument("--agent", default="", help="记进账本的调用者 · Agent")

    kb_defer = knowledge_sub.add_parser(
        "defer", help="延后处置（必须给到期时间与理由）· Defer with expiry + reason"
    )
    kb_defer.add_argument("source", help="源文件（相对工作区根）· Source path")
    kb_defer.add_argument(
        "--expires-at", required=True, help="到期时间（ISO）· Expiry (ISO)"
    )
    kb_defer.add_argument("--reason", required=True, help="理由 · Reason")
    kb_defer.add_argument("--agent", default="", help="记进账本的调用者 · Agent")

    kb_dupes = knowledge_sub.add_parser(
        "duplicates", help="找知识库已有的副本 · Find duplicates of KB files"
    )
    kb_dupes.add_argument(
        "--clean", action="store_true", help="把副本移进隔离区 · Quarantine the copies"
    )
    kb_dupes.add_argument(
        "--project", default="", help="项目 id（对比项目知识库）· Project id"
    )

    # automation subcommand —— 事件自动化（0.7.0 · #432 M2）：规则配置 CLI + runner 入口。
    # 配置面（list/show/create/update/enable/disable/delete）与执行面（dry-run / run /
    # run-once / status）**共用同一个 `shepherd automation` 入口**，不另起第二套语法。
    auto_parser = subparsers.add_parser(
        "automation",
        help="事件自动化：规则配置 + runner（list/show/create/update/enable/disable/"
             "delete/dry-run/run/run-once/status）",
    )
    auto_sub = auto_parser.add_subparsers(dest="automation_action")

    a_list = auto_sub.add_parser("list", help="列出项目里的自动化规则 · List rules")
    a_list.add_argument("project", help="项目名或 id · Project name or id")
    a_list.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")
    a_list.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")

    a_show = auto_sub.add_parser("show", help="单条规则详情 · Show one rule")
    a_show.add_argument("project", help="项目名或 id · Project name or id")
    a_show.add_argument("rule_id", help="规则 id（rule_...）")
    a_show.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")
    a_show.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")

    a_create = auto_sub.add_parser("create", help="新建规则 · Create a rule")
    a_create.add_argument("project", help="项目名或 id · Project name or id")
    a_create.add_argument("--name", required=True, help="规则名（<=120）")
    a_create.add_argument("--description", default="", help="规则说明（<=500）")
    a_create.add_argument(
        "--trigger", required=True,
        help='触发：JSON 或 @file，如 \'{"events":["story.created"]}\'',
    )
    a_create.add_argument(
        "--condition", default="{}", help='条件：JSON 或 @file（"{}" = 恒真）'
    )
    a_create.add_argument(
        "--actions", required=True,
        help='动作数组：JSON 或 @file，如 \'[{"type":"assign","assignee_uid":"u1"}]\'',
    )
    a_create.add_argument(
        "--disabled", action="store_true", help="建出来就是停用状态（enabled=false）"
    )
    a_create.add_argument(
        "--as", dest="actor", default=None,
        help="操作者 uid（默认：项目里恰好只有一个 owner 时取它）· Acting uid",
    )
    a_create.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    a_create.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    a_update = auto_sub.add_parser("update", help="修改规则（整体重新校验）· Update a rule")
    a_update.add_argument("project", help="项目名或 id · Project name or id")
    a_update.add_argument("rule_id", help="规则 id（rule_...）")
    a_update.add_argument("--name", default=None, help="新规则名")
    a_update.add_argument("--description", default=None, help="新说明")
    a_update.add_argument("--trigger", default=None, help="新触发（JSON 或 @file）")
    a_update.add_argument("--condition", default=None, help="新条件（JSON 或 @file）")
    a_update.add_argument("--actions", default=None, help="新动作数组（JSON 或 @file）")
    a_update.add_argument(
        "--if-match", dest="if_match", type=int, default=None, metavar="N",
        help="当前 revision（不给则先读当前值再改，读一版改一版）",
    )
    a_update.add_argument(
        "--as", dest="actor", default=None,
        help="操作者 uid（默认：项目里恰好只有一个 owner 时取它）· Acting uid",
    )
    a_update.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    a_update.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    for _verb, _help in (
        ("enable", "启用规则（0→1：清失败计数并刷新激活边界）· Enable"),
        ("disable", "停用规则（1→0：不动激活边界）· Disable"),
        ("delete", "软删除规则（不碰 run 历史）· Soft delete"),
    ):
        _p = auto_sub.add_parser(_verb, help=_help)
        _p.add_argument("project", help="项目名或 id · Project name or id")
        _p.add_argument("rule_id", help="规则 id（rule_...）")
        _p.add_argument(
            "--as", dest="actor", default=None,
            help="操作者 uid（默认：项目里恰好只有一个 owner 时取它）· Acting uid",
        )
        _p.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
        _p.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    a_dry = auto_sub.add_parser(
        "dry-run", help="只读预览：这条规则会对哪些事件命中、会执行什么动作"
    )
    a_dry.add_argument("project", help="项目名或 id · Project name or id")
    a_dry.add_argument("rule_id", help="规则 id（rule_...）")
    a_dry.add_argument(
        "--event-id", dest="event_id", type=int, default=None,
        help="只看指定事件（不给：最近 N 条该项目事件）",
    )
    a_dry.add_argument(
        "--limit", type=int, default=20, help="最近 N 条事件（默认 20，上限 100）"
    )
    a_dry.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    a_dry.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    a_run = auto_sub.add_parser(
        "run", help="standalone runner：常驻消费事件（与网关内嵌 runner 共用同一租约）"
    )
    a_run.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    a_run.add_argument(
        "--poll-interval", dest="poll_interval", type=float, default=None,
        help="轮询间隔秒（默认 2.0）",
    )

    a_once = auto_sub.add_parser(
        "run-once", help="跑一轮（最多一个 batch）后退出 —— 适合 cron / 脚本"
    )
    a_once.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    a_once.add_argument(
        "--max-events", dest="max_events", type=int, default=None,
        help="本轮最多处理多少条事件（默认 batch_size=100）",
    )
    a_once.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    a_status = auto_sub.add_parser(
        "status",
        help=(
            "runner 可观测：游标 / 最近 tick / 租约持有者 / run 计数"
            " + 规则计数 / 游标落后 / 运行模式 / 体检（与 doctor F6 同一份只读盘点）"
        ),
    )
    a_status.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    a_status.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    # workflow subcommand —— 工作流配置（0.8.2 · #511 M1）：``policy clone``。
    # 设计 · Design: docs/design/workflow-policy-clone-rebind.md §3.7
    workflow_parser = subparsers.add_parser(
        "workflow",
        help="工作流配置（policy clone）· Workflow config",
    )
    workflow_sub = workflow_parser.add_subparsers(dest="workflow_action")

    wf_policy = workflow_sub.add_parser(
        "policy", help="全局迁移策略（clone）· Workflow policies"
    )
    wf_policy_sub = wf_policy.add_subparsers(dest="policy_action")

    wf_clone = wf_policy_sub.add_parser(
        "clone", help="克隆一份策略成新策略（源含内置 default）· Clone a policy"
    )
    wf_clone.add_argument("source_key", help="源策略 key（含 default）· Source policy key")
    wf_clone.add_argument("--key", dest="policy_key", required=True, help="新策略 key")
    wf_clone.add_argument("--name", required=True, help="新策略名称 · New policy name")
    wf_clone.add_argument("--reason", required=True, help="理由 · Reason")
    wf_clone.add_argument(
        "--as", dest="actor", default=None, help="操作者 uid（必填）· Acting uid"
    )
    wf_clone.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    wf_clone.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    wf_rebind = wf_policy_sub.add_parser(
        "rebind-issues",
        help="把存量 Issue 重绑到目标策略（可 dry-run）· Rebind existing issues",
    )
    wf_rebind.add_argument("target_key", help="目标策略 key · Target policy key")
    wf_rebind.add_argument("--reason", required=True, help="理由 · Reason")
    wf_rebind.add_argument(
        "--project",
        dest="project_ref",
        default=None,
        help="项目 id 或项目名（过滤模式必填）· Project ref (filter mode)",
    )
    wf_rebind.add_argument(
        "--from-policy",
        dest="from_policy_key",
        default=None,
        help="源策略 key：只重绑当前停在它上面的 Issue（过滤模式必填）",
    )
    wf_rebind.add_argument(
        "--issue-id",
        dest="issue_ids",
        action="append",
        default=None,
        metavar="ISSUE_ID",
        help="显式 Issue id（可重复；与 --project 二选一）",
    )
    wf_rebind.add_argument(
        "--status",
        dest="statuses",
        default=None,
        help="状态过滤（逗号分隔，仅过滤模式）· Status filter",
    )
    wf_rebind.add_argument(
        "--issue-type",
        dest="issue_type",
        default=None,
        help="Issue 类型过滤 story|bug（仅过滤模式）· Issue type filter",
    )
    wf_rebind.add_argument(
        "--business-line",
        dest="business_line_key",
        default=None,
        help="业务线过滤（仅过滤模式）· Business line filter",
    )
    wf_rebind.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="只打印计划，不写库 · Plan only, no writes",
    )
    wf_rebind.add_argument(
        "--if-match",
        dest="if_match",
        default=None,
        help="目标策略 revision（省略则读当前值）· Target policy revision",
    )
    wf_rebind.add_argument(
        "--as", dest="actor", default=None, help="操作者 uid（必填）· Acting uid"
    )
    wf_rebind.add_argument("--db", default=None, help="flow.db 路径（默认按部署解析）")
    wf_rebind.add_argument("--json", dest="as_json", action="store_true", help="打印 JSON")

    # approval subcommand —— 审批作用域 grant 运维入口（0.8.0 · #213 · M4）。
    # 设计 · Design: docs/design/approval-scope.md §7.2 / §7.4。
    # 只有 always 落库（flow.db::approval_grants）；session 在网关进程内存里（CLI 撤不了）。
    # 无 HTTP 端点、无 agent 工具 —— 本组命令是**人**的本地入口。
    approval_parser = subparsers.add_parser(
        "approval",
        help="审批作用域授权运维（grants list|revoke|prune|stats）· Approval scope grants",
    )
    approval_sub = approval_parser.add_subparsers(dest="approval_action")

    approval_grants = approval_sub.add_parser(
        "grants", help="审批作用域授权（always）· Approval scope grants"
    )
    ag_sub = approval_grants.add_subparsers(dest="grants_action")

    ag_list = ag_sub.add_parser(
        "list", help="当前有效的 always 授权（未撤销、未过期）· List active grants"
    )
    ag_list.add_argument("--profile", default=None, help="只看某个 profile · Filter by profile")
    ag_list.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出读面 · JSON output"
    )

    ag_revoke = ag_sub.add_parser(
        "revoke",
        help="撤销一条 always 授权（写 revoked_at/revoked_by/reason，不删行）· Revoke a grant",
    )
    ag_revoke.add_argument("grant_id", help="授权 id（agr-…）· Grant id")
    ag_revoke.add_argument("--reason", default="", help="撤销原因（写库并写进审计）· Reason")

    ag_prune = ag_sub.add_parser(
        "prune", help="显式清理：删 expires_at 早于阈值的行 · Prune long-expired rows"
    )
    ag_prune.add_argument(
        "--older-than", dest="older_than", default="90d",
        help="阈值，如 90d（默认 90d）· Older-than threshold, e.g. 90d",
    )

    ag_stats = ag_sub.add_parser(
        "stats", help="§7.4 可观测读面（作用域计数 / 每条授权收益）· Usage read surface"
    )
    ag_stats.add_argument(
        "--days", type=int, default=7, help="作用域计数窗口天数（默认 7）· Window in days"
    )
    ag_stats.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出读面 · JSON output"
    )

    # audit subcommand —— 拒绝审计的本地运维入口（0.8.2 · #541）。
    # 设计 · Design: docs/design/issue-assigned-and-request-audit.md §2.5 / §10。
    # 只读写 ``api_audit.db``（**不碰 flow.db、不碰 HTTP**）：``list`` 是本机维护者
    # 的直查面（等价剪枝掉权限校验的读接口；权限只由能登本机的运维身份隐含），
    # ``prune`` 是显式清理（进程内也会每 200 次写自动 prune 一次）。
    audit_parser = subparsers.add_parser(
        "audit", help="拒绝审计运维（rejections list|prune）· Rejection audit"
    )
    audit_sub = audit_parser.add_subparsers(dest="audit_action")
    audit_rej = audit_sub.add_parser(
        "rejections", help="业务 4xx 拒绝记录（api_rejections）· Business-4xx rejections"
    )
    rej_sub = audit_rej.add_subparsers(dest="rejections_action")
    rej_list = rej_sub.add_parser("list", help="按项目 / 时间 / 拒绝码查询")
    rej_list.add_argument("--project", default="", help="项目 id（缺省全项目）· Project id")
    rej_list.add_argument(
        "--since", default="", help="起始：epoch ms 或 7d / 12h（缺省 7d）· Since"
    )
    rej_list.add_argument("--until", default="", help="结束：epoch ms（缺省不限）· Until")
    rej_list.add_argument("--code", default="", help="拒绝码精确过滤 · Rejection code")
    rej_list.add_argument(
        "--request-id", dest="request_id", default="", help="请求号精确过滤 · Request id"
    )
    rej_list.add_argument("--cursor", default="", help="续页游标 · Cursor")
    rej_list.add_argument("--limit", type=int, default=50, help="最多条数（1–200）· Limit")
    rej_list.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出 · JSON"
    )
    rej_prune = rej_sub.add_parser("prune", help="清理过期 / 超上限的行")
    rej_prune.add_argument(
        "--days", type=int, default=None, help="TTL 天数（1–90，缺省 14 / env）· TTL days"
    )
    rej_prune.add_argument(
        "--max-rows", dest="max_rows", type=int, default=None, help="行数上限（缺省 100000）"
    )
    rej_prune.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出 · JSON"
    )

    # learning subcommand —— 证据化学习提案的本地运维入口（0.8.0 · #134 · M5）。
    # 设计 · Design: docs/design/learning-review-evidence.md §9.4。
    # 只有本地库（memory.db）读写，**不碰 HTTP**、不写任何记忆 / 技能 / KB：
    # ``decide`` 只记决定，落盘仍由既有通道完成，之后用 ``mark-applied`` 记录。
    learning_parser = subparsers.add_parser(
        "learning",
        help="学习提案运维（proposals list|show|decide|mark-applied|outcome|recheck）· Learning proposals",
    )
    learning_sub = learning_parser.add_subparsers(dest="learning_action")

    learning_proposals = learning_sub.add_parser(
        "proposals", help="证据化学习提案 · Evidence-based learning proposals"
    )
    lp_sub = learning_proposals.add_subparsers(dest="proposals_action")

    lp_list = lp_sub.add_parser("list", help="列出本档案的提案 · List proposals")
    lp_list.add_argument("--profile", default=None, help="档案（缺省读档案环境变量）· Profile")
    lp_list.add_argument("--status", default="", help="按状态过滤 · Filter by status")
    lp_list.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出 · JSON output"
    )

    lp_show = lp_sub.add_parser("show", help="查看一条提案与事件 · Show one proposal")
    lp_show.add_argument("proposal_id", type=int, help="提案 id · Proposal id")
    lp_show.add_argument("--profile", default=None, help="档案 · Profile")
    lp_show.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出 · JSON output"
    )

    lp_decide = lp_sub.add_parser(
        "decide", help="记录决定（只记决定，不改任何资产）· Record a decision"
    )
    lp_decide.add_argument("proposal_id", type=int, help="提案 id · Proposal id")
    lp_decide.add_argument("--profile", default=None, help="档案 · Profile")
    dec_group = lp_decide.add_mutually_exclusive_group(required=True)
    dec_group.add_argument(
        "--accept", dest="decision", action="store_const", const="accept",
        help="接受 · Accept",
    )
    dec_group.add_argument(
        "--edit", dest="decision", action="store_const", const="edit",
        help="编辑后接受（用 --note 写编辑后的摘要）· Edited",
    )
    dec_group.add_argument(
        "--reject", dest="decision", action="store_const", const="reject",
        help="拒绝 · Reject",
    )
    dec_group.add_argument(
        "--defer", dest="decision", action="store_const", const="defer",
        help="暂缓 · Defer",
    )
    lp_decide.add_argument("--note", default="", help="说明 · Note")

    lp_applied = lp_sub.add_parser(
        "mark-applied", help="记录建议已被既有通道落盘 · Mark applied"
    )
    lp_applied.add_argument("proposal_id", type=int, help="提案 id · Proposal id")
    lp_applied.add_argument("--profile", default=None, help="档案 · Profile")
    lp_applied.add_argument("--note", default="", help="说明 · Note")

    lp_outcome = lp_sub.add_parser(
        "outcome", help="记录后续同类任务的结果 · Record an outcome"
    )
    lp_outcome.add_argument("proposal_id", type=int, help="提案 id · Proposal id")
    lp_outcome.add_argument("--profile", default=None, help="档案 · Profile")
    out_group = lp_outcome.add_mutually_exclusive_group(required=True)
    out_group.add_argument(
        "--recurred", dest="recurred", action="store_const", const=True,
        help="同类问题再次出现 · Recurred",
    )
    out_group.add_argument(
        "--not-recurred", dest="recurred", action="store_const", const=False,
        help="同类问题未再出现 · Not recurred",
    )
    lp_outcome.add_argument("--note", default="", help="说明 · Note")

    lp_recheck = lp_sub.add_parser(
        "recheck", help="按复查条件判定到期 / 重验 · Recheck one proposal"
    )
    lp_recheck.add_argument("proposal_id", type=int, help="提案 id · Proposal id")
    lp_recheck.add_argument("--profile", default=None, help="档案 · Profile")

    flute_parser = subparsers.add_parser(
        "flute",
        help="牧笛会话状态（只读）· Flute conversation surface (read-only)",
    )
    flute_sub = flute_parser.add_subparsers(dest="flute_action")
    flute_status = flute_sub.add_parser(
        "status",
        help="列出会话义务状态：当前谁欠下一步 · List conversation obligations",
    )
    flute_status.add_argument(
        "--profile", default=None,
        help="Profile 名（缺省 SHEPHERD_PROFILE / default）· Profile name",
    )
    flute_status.add_argument(
        "--json", action="store_true", dest="as_json",
        help="JSON 输出 · JSON output",
    )

    return p.parse_args()


def _load_json_arg(raw: str | None) -> Any:
    """解析命令行 JSON 参数：``@file.json`` 从文件读，否则按字面 JSON 解析。"""
    if raw is None:
        return None
    text = raw.strip()
    if text.startswith("@"):
        from pathlib import Path

        path = Path(text[1:]).expanduser()
        if not path.is_file():
            raise ValueError(f"文件不存在 · file not found: {path}")
        text = path.read_text(encoding="utf-8")
    return json.loads(text)


def _parse_assignee_map(raw: list[str] | None) -> tuple[dict[str, str], list[str]]:
    """解析 ``--map-assignee OLD=NEW`` 列表 → ``({old: new}, bad[])``（非法项不静默）。"""
    mapping: dict[str, str] = {}
    bad: list[str] = []
    for item in raw or []:
        text = str(item or "")
        if "=" not in text:
            bad.append(text)
            continue
        old, new = (part.strip() for part in text.split("=", 1))
        if not old or not new:
            bad.append(text)
            continue
        mapping[old] = new
    return mapping, bad


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _handle_cron_template(args) -> int:
    """``cron template`` 子命令 —— 可移植 cron 模板（导出 / 预览 / 接管 / 分发 / 提案）。

    只给人用：接管（adopt）必须由本机人类 CLI 显式执行（agent 侧由 SelfGuard 拦
    ``shepherd cron template adopt``）；只读的 export / preview / proposals 不拦。

    退出码 · Exit codes:
      0 成功（含 already_adopted）/ 1 未找到（任务 / 提案 / 文件）/ 2 非法、校验未过或被拒
    """
    from .cron import scheduler as cron_mod
    from .cron import templates as tpl
    from .locales import LocaleManager

    lm = LocaleManager()
    action = getattr(args, "template_action", None)
    if action is None:
        print(f"Error: {lm.t('cron.template_action_missing')}", file=sys.stderr)
        return 2

    def _read_bundle(path: str) -> tuple[dict | None, int, list[dict[str, Any]]]:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return None, 1, [
                {"code": "bundle_not_found", "field": "file", "message": f"文件不存在 · no such file: {path}"}
            ]
        except (OSError, ValueError) as exc:
            return None, 2, [
                {"code": "bundle_invalid", "field": "file", "message": f"模板文件无法解析 · invalid bundle JSON: {exc}"}
            ]
        return data, 0, []

    def _source(
        want_file: str | None, want_proposal: int | None
    ) -> tuple[dict | None, dict[str, Any] | None, int, list[dict[str, Any]]]:
        """解析（--file | --proposal）二选一来源 → ``(bundle, proposal_row, exit, errors)``。"""
        if bool(want_file) == (want_proposal is not None):
            return None, None, 2, [
                {
                    "code": "source_required",
                    "field": "--file",
                    "message": "必须且只能给 --file 或 --proposal 之一 · pass exactly one of --file / --proposal",
                }
            ]
        if want_file:
            data, exit_code, errs = _read_bundle(want_file)
            return data, None, exit_code, errs
        if want_proposal is None:  # 上面已排他判定；仅为类型收窄
            return None, None, 2, []
        row = tpl.get_proposal(int(want_proposal))
        if row is None:
            return None, None, 1, [
                {"code": "proposal_not_found", "field": "proposal", "message": f"提案不存在：{want_proposal}"}
            ]
        return tpl._proposal_bundle(row), row, 0, []

    if action == "export":
        job = cron_mod.get_job(args.job_id)
        if job is None:
            print(f"Error: cron job not found: {args.job_id}", file=sys.stderr)
            return 1
        template_id = args.template_id
        if template_id is None:
            row = tpl._application_by_job(str(job["id"]))
            template_id = (row or {}).get("template_id") or None
        try:
            bundle = tpl.build_bundle_from_job(
                job, template_id=template_id, exported_by=_operator_identity()
            )
        except tpl.TemplateError as exc:
            _print_json({"ok": False, "errors": exc.errors})
            return 2
        text = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(text)
            tpl_info = bundle["templates"][0]
            _print_json(
                {
                    "ok": True,
                    "out": args.out,
                    "public_export": True,
                    "message": lm.t(
                        "cron.template_public_export",
                        template_id=tpl_info["template_id"],
                        revision=tpl_info["revision"],
                    ),
                    "templates": [
                        {"template_id": t["template_id"], "revision": t["revision"]}
                        for t in bundle["templates"]
                    ],
                }
            )
        else:
            print(text, end="")
        return 0

    if action == "preview":
        mapping, bad = _parse_assignee_map(getattr(args, "map_assignee", None))
        if bad:
            _print_json(
                {
                    "ok": False,
                    "errors": [
                        {
                            "code": "assignee_map_invalid",
                            "field": "--map-assignee",
                            "message": "映射写法非法（需 OLD=NEW）：" + ", ".join(repr(b) for b in bad),
                        }
                    ],
                }
            )
            return 2
        bundle, _row, code, errors = _source(getattr(args, "file", None), getattr(args, "proposal", None))
        if bundle is None:
            _print_json({"ok": False, "errors": errors})
            return code
        result = tpl.preview_bundle(
            bundle,
            owner=args.owner,
            delivery_target=getattr(args, "delivery_target", None) or "",
            map_assignee=mapping,
            template_id=getattr(args, "template_id", None),
        )
        _print_json(
            {
                "ok": result["ok"],
                "template_id": result["template_id"],
                "revision": result["revision"],
                "errors": result["errors"],
                "warnings": result["warnings"],
                "resolved": result["resolved"],
            }
        )
        return 0 if result["ok"] else 2

    if action == "adopt":
        mapping, bad = _parse_assignee_map(getattr(args, "map_assignee", None))
        if bad:
            _print_json(
                {
                    "ok": False,
                    "status": "rejected",
                    "errors": [
                        {
                            "code": "assignee_map_invalid",
                            "field": "--map-assignee",
                            "message": "映射写法非法（需 OLD=NEW）：" + ", ".join(repr(b) for b in bad),
                        }
                    ],
                }
            )
            return 2
        bundle, row, code, errors = _source(getattr(args, "file", None), getattr(args, "proposal", None))
        if bundle is None:
            _print_json({"ok": False, "status": "rejected", "errors": errors})
            return code
        applied_by = getattr(args, "applied_by", None) or _operator_identity()
        target = getattr(args, "delivery_target", None) or ""
        if row is not None:
            result = tpl.adopt_proposal(
                int(args.proposal),
                owner=args.owner,
                delivery_target=target,
                map_assignee=mapping,
                recreate=bool(getattr(args, "recreate", False)),
                applied_by=applied_by,
            )
        else:
            result = tpl.adopt_bundle(
                bundle,
                owner=args.owner,
                delivery_target=target,
                map_assignee=mapping,
                recreate=bool(getattr(args, "recreate", False)),
                applied_by=applied_by,
                template_id=getattr(args, "template_id", None),
            )
        payload = {
            "ok": result.get("status") in ("adopted", "already_adopted"),
            "status": result.get("status"),
            "job_id": result.get("job_id") or "",
            "template_id": result.get("template_id") or "",
            "revision": result.get("revision") or "",
            "errors": result.get("errors") or [],
            "warnings": result.get("warnings") or [],
        }
        for extra in ("conflicting_revision", "conflicting_job_id"):
            if extra in result:
                payload[extra] = result[extra]
        _print_json(payload)
        return 0 if payload["ok"] else 2

    if action == "distribute":
        bundle, code, errors = _read_bundle(args.bundle)
        if bundle is None:
            _print_json({"ok": False, "errors": errors})
            return code
        recipients = [part.strip() for part in str(args.recipients or "").split(",")]
        try:
            result = tpl.distribute_bundle(
                bundle,
                [r for r in recipients if r],
                batch_id=getattr(args, "batch_id", None),
                note=getattr(args, "note", None),
                proposed_by=getattr(args, "proposed_by", None) or _operator_identity(),
                template_id=getattr(args, "template_id", None),
            )
        except tpl.TemplateError as exc:
            _print_json({"ok": False, "errors": exc.errors})
            return 2
        _print_json(result)
        return 0

    if action == "proposals":
        rows = tpl.list_proposals(args.owner, status=args.status, limit=args.limit)
        if not rows:
            print(lm.t("cron.template_no_proposals", owner=args.owner))
            return 0
        for row in rows:
            print(
                f"  #{row['id']:<4} batch={row['batch_id']} "
                f"template={row['template_id']}@{row['revision']} "
                f"status={row['status']} by={row['proposed_by']} at={row['proposed_at']} "
                f"job={row.get('resolved_job_id') or '-'}"
                + (f" note={row['note']}" if row.get("note") else "")
            )
        return 0

    print(f"Error: unknown cron template action: {action}", file=sys.stderr)
    return 2


def _handle_cron(args) -> int:
    """cron 子命令 —— 任务的创建、列出、修改、启用、停用、移除、立即执行一次、审计。

    退出码 · Exit codes:
      0 成功 / 1 未找到或执行失败 / 2 参数或表达式非法（**不入库**）
    """
    from .cron import limits
    from .cron import policy as policy_mod
    from .cron import scheduler as cron_mod

    action = getattr(args, "cron_action", None)
    if action is None:
        print(
            "Error: missing cron action "
            "(list|show|runs|create|update|enable|disable|remove|run-once|audit|wakes|"
            "stories|renew|revoke|grants|delivery-retry|delivery-reconcile|template)",
            file=sys.stderr,
        )
        return 2
    if action == "template":
        return _handle_cron_template(args)

    if action == "list":
        from .cron import read_view

        jobs = cron_mod.list_jobs()
        if not jobs:
            print("(no cron jobs)")
            return 0
        latest = {
            row["job_id"]: row
            for row in read_view.latest_run_view([job["id"] for job in jobs])
        }
        for job in jobs:
            running = " running" if job.get("running_since") else ""
            last_run_id = (latest.get(job["id"]) or {}).get("run_id") or "-"
            remaining = limits.runs_remaining(job)
            rem_txt = "unbounded" if remaining is None else f"{remaining}"
            eff = policy_mod.effective_policy(job)
            print(
                f"  {job['id']:22s} {job['name']:18s} {job['job_type']:8s} "
                f"{job['schedule']:15s} {job['status']:9s} "
                f"next={job['next_run_at'] or 'N/A':19s} "
                f"runs={job['run_count'] or 0} fails={job['fail_count'] or 0}{running} "
                f"remaining={rem_txt} stops={job.get('stop_reason') or '-'} "
                f"until={job.get('until') or '-'} "
                f"misfire={eff['misfire_policy']} overlap={eff['overlap_policy']} "
                f"lateness={eff['max_lateness_seconds'] if eff['max_lateness_seconds'] is not None else 'unlimited'} "
                f"jitter={eff['max_jitter_seconds']} "
                f"locks={','.join(eff['resource_locks']) or '-'} "
                f"run_id={last_run_id}"
            )
        return 0

    if action == "show":
        from .cron import read_view

        job = cron_mod.get_job(args.job_id)
        if job is None:
            print(f"Error: cron job not found: {args.job_id}", file=sys.stderr)
            return 1
        for key, value in job.items():
            print(f"  {key:16s} {value if value is not None else ''}")
        remaining = limits.runs_remaining(job)
        print(f"  {'runs_remaining':16s} {'unbounded' if remaining is None else remaining}")
        print(
            f"  {'est_exhaustion':16s} {limits.estimated_exhaustion_at(job) or ''}"
        )
        view = limits.limit_view(job)
        print(f"  {'estimated_stop_at':16s} {view['estimated_stop_at'] or ''}")
        print(f"  {'stop_basis':16s} {view['stop_basis'] or ''}")
        grants = limits.list_grants(job["id"])
        print(f"  {'grants':16s} {len(grants)}")
        for g in grants:
            review_due = " (review due)" if limits.review_due(job, g) else ""
            print(
                f"    {g['id']} {g['kind']:10s} {g['status']:8s} request={g['request_id']} "
                f"added={g.get('added_runs') if g.get('added_runs') is not None else '-'} "
                f"new_until={g.get('new_until') or '-'} "
                f"review_at={g.get('review_at') or '-'}{review_due} "
                f"by={g.get('approved_by_name') or g.get('approved_by') or '-'} "
                f"revoked={g.get('revoked_at') or '-'}"
            )
        # 041（#123）：生效策略 + 声明锁的当前持有者
        eff = policy_mod.effective_policy(job)
        print(f"  {'effective_policy':16s} "
              f"misfire={eff['misfire_policy']} overlap={eff['overlap_policy']} "
              f"lateness={eff['max_lateness_seconds'] if eff['max_lateness_seconds'] is not None else 'unlimited'} "
              f"jitter={eff['max_jitter_seconds']}")
        print(f"  {'next_run_jitter':16s} {eff.get('next_run_jitter_seconds') or 0}")
        print(f"  {'resource_locks':16s} {','.join(eff['resource_locks']) or '-'}")
        from .cron import resource_locks as locks_mod

        for row in locks_mod.active_for(eff["resource_locks"]) if eff["resource_locks"] else []:
            print(
                f"    lock={row['name']:24s} job={row.get('job_id') or '-':22s} "
                f"run={row.get('holder_run_id') or '-'} expires={row.get('expires_at') or '-'}"
            )
        # 最新一轮的只读投影（旧行 run_id 为空时原样留空；不报错、不伪造）
        latest = read_view.latest_run_view([job["id"]])
        if latest:
            rec = latest[0]
            print(f"  {'last_run_id':16s} {rec.get('run_id') or ''}")
            print(f"  {'last_run_status':16s} {rec.get('effective_status') or ''}")
            print(f"  {'last_run_attempt':16s} {rec.get('attempt_status') or ''}")
        return 0

    if action == "create":
        try:
            steps = _load_json_arg(args.steps)
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"Error: --steps 非法 · invalid steps JSON: {exc}", file=sys.stderr)
            return 2
        try:
            job = cron_mod.create_job(
                job_id=args.job_id,
                name=args.name,
                schedule=args.schedule,
                job_type=args.job_type,
                owner=args.owner,
                created_by=args.created_by,
                participation=args.participation,
                agent_segment=args.agent_segment,
                handoff_format=args.handoff_format,
                delivery_target=args.delivery_target,
                origin=args.origin,
                reaction=args.reaction,
                wake_budget_per_hour=args.wake_budget,
                command=args.script_command,
                prompt=args.prompt,
                skills=args.skills,
                flow=args.flow,
                story_binding=args.story_binding,
                story_window=args.story_window,
                steps=steps,
                max_runs=args.max_runs,
                timeout_seconds=args.timeout,
                until=args.until,
                reason=args.reason,
                # 041（#123）：调度策略（校验在 create_job 内；非法 ⇒ CronError ⇒ 退出码 2）
                # getattr 兜底：旧调用方 / SimpleNamespace 不带这些新参数 ⇒ 等价「未给 = 用默认」
                misfire_policy=getattr(args, "misfire_policy", None),
                max_lateness_seconds=getattr(args, "max_lateness_seconds", None),
                overlap_policy=getattr(args, "overlap_policy", None),
                max_jitter_seconds=getattr(args, "max_jitter_seconds", None),
                resource_locks=getattr(args, "resource_locks", None),
            )
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        story_note = ""
        if str(job.get("story_binding") or "none") != "none":
            story_note = (
                f", story={job['story_binding']}"
                + (f"/{job['story_window']}" if job.get("story_window") else "")
                + f", flow={job.get('flow')}"
            )
        print(
            f"Created cron job {job['id']} ({job['job_type']}/{job['participation']}, "
            f"owner={job['owner']}, {job['schedule']}{story_note}) — next run: {job['next_run_at']}"
        )
        return 0

    if action == "update":
        try:
            steps = _load_json_arg(args.steps)
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"Error: --steps 非法 · invalid steps JSON: {exc}", file=sys.stderr)
            return 2
        changes = {
            "name": args.name,
            "schedule": args.schedule,
            "command": args.script_command,
            "prompt": args.prompt,
            "skills": args.skills,
            "flow": args.flow,
            "story_binding": args.story_binding,
            "story_window": args.story_window,
            "steps": steps,
            "max_runs": args.max_runs,
            "timeout_seconds": args.timeout,
            "participation": args.participation,
            "agent_segment": args.agent_segment,
            "handoff_format": args.handoff_format,
            "delivery_target": args.delivery_target,
            "origin": args.origin,
            "reaction": args.reaction,
            "wake_budget_per_hour": args.wake_budget,
            "until": args.until,
            # 041（#123）：调度策略（未给 = 保持原值；0 / "" / "[]" 是清空信号，不能用真值判）
            # getattr 兜底：旧调用方 / SimpleNamespace 不带这些新参数 ⇒ 等价「未给 = 保持原值」
            "misfire_policy": getattr(args, "misfire_policy", None),
            "max_lateness_seconds": getattr(args, "max_lateness_seconds", None),
            "overlap_policy": getattr(args, "overlap_policy", None),
            "max_jitter_seconds": getattr(args, "max_jitter_seconds", None),
            "resource_locks": getattr(args, "resource_locks", None),
        }
        changes = {k: v for k, v in changes.items() if v is not None}
        if args.clear_until:
            # 清除时间上限（#521）：人可放宽 —— 与 --until 互斥
            if args.until is not None:
                print("Error: --until 与 --clear-until 必须二选一", file=sys.stderr)
                return 2
            changes["until"] = None
        if not changes:
            print("Error: 未提供任何变更 · no changes given", file=sys.stderr)
            return 2
        try:
            job = cron_mod.update_job(
                args.job_id, changes,
                changed_by=args.changed_by or cron_mod._normalize_created_by(None),
                reason=args.reason,
            )
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(f"Updated cron job {job['id']}: {', '.join(sorted(changes))} (audited)")
        return 0

    if action == "audit":
        rows = cron_mod.audit_trail(args.job_id, limit=args.limit)
        if not rows:
            print("(no audit records)")
            return 0
        for row in rows:
            print(
                f"  {row['changed_at']}  {row['job_id']:22s} {row['field']:18s} "
                f"by={row['changed_by']:20s} {row['old_value'] or '-'} → {row['new_value'] or '-'}"
                f"  reason={row['reason'] or '-'}"
            )
        return 0

    if action == "wakes":
        from .cron import delivery as delivery_mod

        rows = delivery_mod.list_wakes(
            owner=args.owner, limit=args.limit, include_consumed=not args.pending,
        )
        if not rows:
            print("(no wakes)")
            return 0
        for row in rows:
            consumed = row.get("consumed_at") or "pending"
            print(
                f"  #{row['id']:<4} {row['created_at']} job={row['job_id']:20s} "
                f"owner={row['owner']:14s} status={row['status']:9s} form={row['form'] or '-':8s} "
                f"consumed={consumed}"
            )
            if row.get("degrade_reason"):
                print(f"       降级原因 · degrade: {row['degrade_reason']}")
            if row.get("delivery_error"):
                print(f"       投递错误 · delivery error: {row['delivery_error']}")
        return 0

    if action == "stories":
        rows = cron_mod.list_story_bindings(args.job_id, limit=args.limit)
        if not rows:
            print("(no story bindings)")
            return 0
        for row in rows:
            print(
                f"  {row['job_id']:22s} mode={row['mode']:9s} "
                f"key={row['binding_key'] or '-':22s} story={row['story_id']:20s} "
                f"used={row['last_used_at'] or row['created_at']}"
            )
        return 0

    if action == "runs":
        from .cron import read_view

        owner_mode = bool(getattr(args, "owner", None))
        page: dict[str, Any] = {}
        try:
            if owner_mode:
                page = read_view.list_run_history(
                    args.owner,
                    job_id=args.job_id,
                    before_id=getattr(args, "before_id", None),
                    limit=args.limit,
                )
                rows = page["items"]
            else:
                rows = read_view.list_run_view(
                    args.job_id, trigger_kind=args.trigger_kind, limit=args.limit
                )
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if not rows:
            print("(no run records)")
            return 0
        for row in rows:
            print(
                f"  #{row['id']:<4} {row['started_at']} "
                f"job={row['job_id']:22s} "
                f"trigger={str(row.get('trigger_kind') or '-'):9s} "
                f"status={str(row.get('status') or row.get('effective_status') or '-'):11s} "
                f"run_id={row.get('run_id') or '-'} "
                f"run_state={row.get('run_state') or '-'} "
                f"run_status={row.get('run_status') or '-'} "
                f"attempt={row.get('attempt_status') or '-'}"
                + (f" owner={row.get('owner') or '-'}" if owner_mode else "")
                + f" artifact={row.get('artifact_status') or '-'} "
                f"delivery={row.get('delivery_status') or '-'}"
                + (" legacy" if row.get("legacy") else "")
                # 041（#123）：槽位账（普通轮 1/0；跳过轮带原因与原定槽位）
                + f" missed={row.get('missed_count', 0)} "
                f"skipped={row.get('skipped_count', 0)}"
                + (f" reason={row.get('skip_reason')}" if row.get("skip_reason") else "")
                + (f" scheduled_for={row.get('scheduled_for')}" if row.get("scheduled_for") else "")
            )
            if row.get("delivery_error_code"):
                print(
                    f"       delivery_error: {row['delivery_error_code']} "
                    f"{row.get('delivery_error_summary') or ''}".rstrip()
                )
            for att in row.get("delivery_attempts") or []:
                print(
                    f"       attempt#{att.get('attempt_no')} "
                    f"status={att.get('status')} target={att.get('target')} "
                    f"msg_id={att.get('provider_message_id') or '-'} "
                    f"code={att.get('error_code') or '-'} "
                    f"reconcile={att.get('reconcile_outcome') or '-'}"
                )
            if row.get("error"):
                print(f"       error: {str(row['error'])}")
        if owner_mode and page.get("has_more"):
            print(
                f"  … more rows: add --before-id {page.get('next_before_id')} "
                f"(has_more=true, limit={page.get('limit')})"
            )
        return 0

    if action == "delivery-retry":
        import asyncio as _asyncio

        from .cron import delivery as cron_delivery

        result = _asyncio.run(
            cron_delivery.retry_delivery(args.run_id, args.target or "")
        )
        print(
            f"  run_id={result.get('run_id') or '-'} "
            f"target={result.get('target') or '-'} "
            f"ok={result.get('ok')} "
            f"attempt_no={result.get('attempt_no') or '-'} "
            f"attempt_status={result.get('attempt_status') or '-'} "
            f"delivery_status={result.get('delivery_status') or '-'} "
            f"code={result.get('code') or '-'}"
        )
        if result.get("provider_message_id"):
            print(f"  provider_message_id={result['provider_message_id']}")
        if result.get("message"):
            print(f"  message: {result['message']}")
        return 0 if result.get("ok") else 1

    if action == "delivery-reconcile":
        from .cron import run_outcomes as outcomes

        try:
            attempt = outcomes.reconcile_attempt(
                args.attempt_id, outcome=args.outcome, note=args.note or "",
                actor=str(getattr(args, "by", "") or "cli"),
            )
        except outcomes.OutcomeError as exc:
            print(f"Error: {exc.code} — {exc.message}", file=sys.stderr)
            return 1
        print(
            f"  attempt#{attempt.get('attempt_no')} id={attempt.get('id')} "
            f"status={attempt.get('status')} "
            f"reconcile_outcome={attempt.get('reconcile_outcome')} "
            f"reconciled_by={attempt.get('reconciled_by')} "
            f"reconciled_at={attempt.get('reconciled_at')}"
        )
        return 0

    if action in ("enable", "disable"):
        status = "active" if action == "enable" else "disabled"
        try:
            ok = cron_mod.set_job_status(
                args.job_id, status,
                changed_by=getattr(args, "changed_by", None),
                reason=getattr(args, "reason", None),
            )
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if not ok:
            print(f"Error: cron job not found: {args.job_id}", file=sys.stderr)
            return 1
        print(f"{'Enabled' if action == 'enable' else 'Disabled'} cron job {args.job_id}")
        return 0

    if action == "renew":
        # 人类续期入口（#120 / #521）：人就是批准人 → 直接落地，并把批准记录写进 cron_grants
        job = cron_mod.get_job(args.job_id)
        if job is None:
            print(f"Error: cron job not found: {args.job_id}", file=sys.stderr)
            return 1
        kind = args.kind
        add_runs = getattr(args, "add_runs", None)
        until_raw = getattr(args, "until", None)
        new_until: str | None = None
        if kind == limits.GRANT_EXTEND:
            if add_runs is None or add_runs <= 0:
                print(
                    "Error: --add-runs must be a positive integer for --kind extend",
                    file=sys.stderr,
                )
                return 2
            if until_raw is not None:
                print("Error: --until only applies to --kind until", file=sys.stderr)
                return 2
        elif kind == limits.GRANT_UNTIL:
            if add_runs is not None:
                print("Error: --add-runs only applies to --kind extend", file=sys.stderr)
                return 2
            if until_raw is None or not str(until_raw).strip():
                print("Error: --until is required for --kind until", file=sys.stderr)
                return 2
            current_until = job.get("until")
            if not current_until:
                print(
                    f"Error: cron job {args.job_id} has no time bound to renew "
                    "(set one first with `shepherd cron update --until`)",
                    file=sys.stderr,
                )
                return 2
            from .cron import time_bounds

            try:
                new_until = time_bounds.normalize_until(until_raw)
                if new_until is None:
                    raise time_bounds.UntilError(
                        time_bounds.CODE_INVALID,
                        f"until 非法 · invalid until: {until_raw!r}",
                    )
                time_bounds.ensure_future(new_until)
            except time_bounds.UntilError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            if new_until <= str(current_until):
                print(
                    f"Error: --until must be strictly later than the current until "
                    f"({current_until})",
                    file=sys.stderr,
                )
                return 2
        elif until_raw is not None:
            print("Error: --until only applies to --kind until", file=sys.stderr)
            return 2
        review_days = args.review_days if args.review_days is not None else limits.REVIEW_DAYS_DEFAULT
        if review_days <= 0 or review_days > limits.REVIEW_DAYS_MAX:
            print(
                f"Error: --review-days must be in 1..{limits.REVIEW_DAYS_MAX}",
                file=sys.stderr,
            )
            return 2
        by = args.approved_by or _operator_identity()
        by_name = getattr(args, "approved_by_name", None) or ""
        rid = (getattr(args, "request_id", "") or "").strip() or f"rq-{uuid.uuid4().hex[:12]}"
        try:
            grant, created = limits.claim_request(
                job_id=args.job_id, request_id=rid, kind=kind, added_runs=add_runs,
                new_until=new_until,
                review_days=review_days, review_at=limits.review_date(review_days),
                requested_by=by, requested_reason=args.reason or "",
            )
            if not created:
                print(
                    f"Already recorded: request_id={rid} (status={grant['status']}, "
                    f"grant={grant['id']}) — no duplicate applied"
                )
                return 0
            applied = limits.apply_grant(
                grant["id"], approval_id="", approved_by=by, approved_by_name=by_name,
            )
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        fresh = (applied or {}).get("job") or {}
        grant = (applied or {}).get("grant") or grant
        if kind == limits.GRANT_UNTIL:
            print(
                f"Renewed cron job {args.job_id} (grant={grant['id']}, request_id={rid}, "
                f"kind=until): until={fresh.get('until')} "
                f"(was {grant.get('previous_until') or '-'}) "
                f"status={fresh.get('status')} review_at={grant.get('review_at')} "
                f"by={by}"
            )
        else:
            print(
                f"Renewed cron job {args.job_id} (grant={grant['id']}, request_id={rid}, "
                f"kind={grant['kind']}): max_runs={fresh.get('max_runs')} "
                f"status={fresh.get('status')} review_at={grant.get('review_at')} "
                f"by={by}"
            )
        if (applied or {}).get("reactivated"):
            print(f"  job reactivated · 已恢复调度: next run {fresh.get('next_run_at')}")
        elif str(fresh.get("status") or "") != "active":
            print(
                f"  job stays {fresh.get('status')} "
                f"(stop_reason={fresh.get('stop_reason') or '-'})"
            )
        return 0

    if action == "revoke":
        by = args.revoked_by or _operator_identity()
        try:
            out = limits.revoke_grant(args.grant_id, revoked_by=by, reason=args.reason)
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        job = out["job"]
        print(
            f"Revoked grant {args.grant_id} (job {job['id']}): max_runs={job.get('max_runs')} "
            f"until={job.get('until') or '-'} status={job.get('status')} "
            f"stop_reason={job.get('stop_reason') or '-'}"
        )
        if out.get("stopped"):
            stop_reason = job.get("stop_reason") or out.get("stop_reason") or "-"
            print(f"  job stopped: stop_reason={stop_reason}")
        return 0

    if action == "grants":
        rows = limits.list_grants(args.job_id, limit=args.limit)
        if not rows:
            print("(no cron grants)")
            return 0
        for g in rows:
            print(
                f"  {g['id']}  job={g['job_id']}  {g['kind']:10s} {g['status']:8s} "
                f"request={g['request_id']}  added={g.get('added_runs')} "
                f"prev={g.get('previous_max_runs')} new={g.get('new_max_runs')} "
                f"prev_until={g.get('previous_until') or '-'} "
                f"new_until={g.get('new_until') or '-'} "
                f"review_at={g.get('review_at')}  by={g.get('approved_by') or '-'} "
                f"at={g.get('approved_at') or '-'}  revoked={g.get('revoked_at') or '-'}"
            )
        return 0

    if action == "remove":
        if not cron_mod.remove_job(args.job_id, changed_by=getattr(args, "changed_by", None)):
            print(f"Error: cron job not found: {args.job_id}", file=sys.stderr)
            return 1
        print(f"Removed cron job {args.job_id}")
        return 0

    if action == "run-once":
        try:
            result = asyncio.run(cron_mod.CronScheduler().run_job_once(args.job_id))
        except cron_mod.CronError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(f"run-once {args.job_id}: {result.get('status')} — {result}")
        return 0 if result.get("status") == "ok" else 1

    print(f"Unknown cron action: {action}", file=sys.stderr)
    return 2


def _operator_identity() -> str:
    """人类操作者标识 · Human operator identity — ``cli:<OS user>``.

    与 cron 的创建者口径同一套（``agent:<profile>`` / ``cli:<user>`` / ``system``）：
    CLI 是**人**在用 ⇒ 归属就是这台机器上的那个 OS 用户（可核对，不是自述）。
    取不到 ⇒ ``cli:unknown``（**不编造**）。
    """
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if not user:
        try:
            user = getpass.getuser()
        except Exception:  # pragma: no cover - 无用户库/无 passwd 项
            user = ""
    return f"cli:{user or 'unknown'}"


def _resolve_primary_index(raw: Any, paths: list) -> int:
    """把 ``--primary`` 解析成 ``paths`` 的下标 · Resolve --primary to an index.

    接受两种写法（**说清楚哪一个**，不猜）：
    - 整数 = ``--path`` 里的**序号**（从 0 起）
    - 其他 = **路径本身**（必须与某条 ``--path`` 规范化后相同）
    """
    from .flow import projects as project_mod

    if raw is None:
        return 0
    text = str(raw).strip()
    if not text:
        return 0
    if text.lstrip("+-").isdigit():
        index = int(text)
        if index < 0 or index >= len(paths):
            raise ValueError(
                f"--primary 序号越界 · index out of range: {index}"
                f"（本请求共 {len(paths)} 条路径 · {len(paths)} path(s) given）"
            )
        return index
    target = project_mod.normalize_path(text)
    for index, path in enumerate(paths):
        if project_mod.normalize_path(path) == target:
            return index
    raise ValueError(
        f"--primary 给的路径不在 --path 里 · --primary path is not among --path: {text}"
    )


def _print_project(project, paths: list) -> None:
    """打印一个项目（含路径）· Print one project with its paths."""
    # 显示名优先（空 ⇒ 回落 name）；下面再单列稳定键，避免「改过的名字」看起来
    # 像是引用键也跟着变了
    print(f"  {'display':12s} {project.label}")
    print(f"  {'name':12s} {project.name}  (稳定键 · stable key, 不可改/永不改)")
    print(f"  {'project_key':12s} {project.project_key}")
    print(f"  {'id':12s} {project.id}")
    print(f"  {'description':12s} {project.description}")
    print(f"  {'created_by':12s} {project.created_by}")
    print(f"  {'created_at':12s} {project.created_at}")
    print(f"  {'workspace':12s} {project.workspace_mode}")
    if project.workspace_mode == "none":
        # 管理型项目：没有工作区是**设计**，不是缺数据
        print("    无工作区 · workspace: none")
        return
    print(f"  {'paths':12s} {len(paths)}")
    for path in paths:
        mark = "*" if path.is_primary else " "
        alias = f" @{path.name}" if path.name else ""
        print(f"    {mark} {path.role:9s} {path.path}{alias}")
    if not paths:
        print("    (no paths)")


def _handle_project_seed_task_seq(args) -> int:
    """``project seed-task-seq`` —— 一次性 seed：给项目序列设 ``next_value``（0.4.0 #246/#283）。

    退出码 · Exit codes:
      0 成功 / 1 项目不存在或执行失败（**未落库**）/ 2 参数非法（**未落库**）

    现有行的 ``task_key`` 保持 NULL（不追溯回填）；本命令只设「下一条将发出的号」。
    """
    from .flow import projects as project_mod
    from .flow import task_keys as task_key_store

    ref = (getattr(args, "name", "") or "").strip()
    if not ref:
        print("Error: 项目名或 id 必填 · project name or id is required", file=sys.stderr)
        return 2
    try:
        next_value = int(getattr(args, "next_value"))
    except (TypeError, ValueError):
        print("Error: --next-value 必须是 >= 1 的整数", file=sys.stderr)
        return 2
    if next_value < 1:
        print("Error: --next-value 必须 >= 1", file=sys.stderr)
        return 2
    project = project_mod.get_project_opt(ref)
    if project is None:
        print(f"Error: project not found: {ref}", file=sys.stderr)
        return 1
    try:
        info = task_key_store.seed_project_next_value(project.id, next_value)
    except Exception as exc:  # noqa: BLE001 - CLI 边界：失败如实上屏并回 1
        print(f"Error: seed failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"ok project={project.id} name={project.name} next_value={info['next_value']} "
        f"next_task_key={info['next_task_key']} mode={info['mode']} "
        f"existing_keys={info['existing_keys']} total_tasks={info['total_tasks']}"
    )
    return 0


def _handle_project_backfill_task_keys(args) -> int:
    """``project backfill-task-keys`` —— 批量给项目里 ``task_key IS NULL`` 的 Task 补号（0.6.1 · #312）。

    每项改号都走 #326 的受守卫通道（``task_key_rekey_guard`` + ``task.task_key_changed``
    审计事件，``reason=backfill-task-keys``），整批**单事务**：任何一项冲突 / 失败
    整笔回滚（不留半截状态、守卫表不留行）。``--dry-run`` 只打印 ``task -> task_key``
    映射，不写库、不动游标。

    退出码 · Exit codes:
      0 成功（含 0 条待补 / dry-run）/ 1 项目不存在、权限不足、撞号或执行失败
      （**未落库**）/ 2 参数非法（**未落库**）
    """
    from .flow import commands as flow_commands
    from .flow import projects as project_mod
    from .flow import subjects as flow_subjects

    ref = (getattr(args, "name", "") or "").strip()
    if not ref:
        print("Error: 项目名或 id 必填 · project name or id is required", file=sys.stderr)
        return 2
    try:
        from_number = int(args.from_number)
    except (TypeError, ValueError):
        print("Error: --from 必须是 >= 1 的整数", file=sys.stderr)
        return 2
    if from_number < 1:
        print("Error: --from 必须 >= 1", file=sys.stderr)
        return 2
    project = project_mod.get_project_opt(ref)
    if project is None:
        print(f"Error: project not found: {ref}", file=sys.stderr)
        return 1
    actor = (args.actor or "").strip() or _sole_owner_uid(project.id)
    if not actor:
        print(
            "Error: 需要 --as <uid>（项目里有多个或没有 owner 时无法自动判断操作者）"
            " · pass --as <uid>",
            file=sys.stderr,
        )
        return 2
    result = flow_commands.backfill_task_keys(
        flow_subjects.Credential(uid=actor),
        project_id=project.id,
        from_number=from_number,
        dry_run=bool(getattr(args, "dry_run", False)),
        account=flow_subjects.Account(uid=actor, kind="human", status="active", source="cli"),
    )
    if not result.ok:
        payload = result.data if isinstance(result.data, dict) else {}
        detail = str(payload.get("message") or payload.get("reason") or "")
        print(f"Error: [{result.code or 'unknown'}] {detail}", file=sys.stderr)
        return 2 if result.http_status in (400, 415, 422) else 1
    data = dict(result.data)
    head = "dry-run" if data.get("dry_run") else "ok"
    print(
        f"{head} project={data.get('project_id')} name={project.name} from={data.get('from')} "
        f"count={data.get('count')} next_value={data.get('next_value')} mode={data.get('mode')}"
    )
    for item in data.get("items") or []:
        print(f"  {item['task_id']} -> {item['task_key']}")
    return 0


def _handle_project_rename(args) -> int:
    """``project rename`` —— 改项目**显示名**（``display_name``），稳定键 ``name`` 不动。

    退出码 · Exit codes:
      0 成功（含同值幂等：``changed=false``，未写库、未写事件）
      1 未找到 / 权限不足 / 执行失败（**未变更**）
      2 参数非法（缺项目 / 缺操作者 / 形状不合；**未落库**）

    为什么走**命令层**而不是 ``flow.projects.update_project``：改显示名要
    鉴权（``project:update`` = maintainer）+ 幂等 + ``project.display_name_changed``
    审计事件 —— 那三件事只在 ``flow.commands.set_project_display_name`` 里；
    数据层没有判据，也不能有两个写口径。

    🔴 本入口**没有** ``--name``：稳定键不可改（argparse 见到 ``--name`` 直接报
    未知参数）。「改项目叫什么」一律走 ``--display-name``。
    """
    from .flow import commands as flow_commands
    from .flow import projects as project_mod
    from .flow import subjects as flow_subjects

    ref = (getattr(args, "name", "") or "").strip()
    if not ref:
        print("Error: 项目名或 id 必填 · project name or id is required", file=sys.stderr)
        return 2
    raw = getattr(args, "display_name", None)
    if raw is None:
        print(
            "Error: --display-name 必填（空串 = 清除显示名）· --display-name is required "
            "(`name` 是稳定键，不可改 · the stable key is immutable)",
            file=sys.stderr,
        )
        return 2
    project = project_mod.get_project_opt(ref)
    if project is None:
        print(f"Error: project not found: {ref}", file=sys.stderr)
        return 1
    # 操作者：显式 --as 优先；否则「项目里恰好只有一个 owner」时取它。
    # 既不猜多 owner 里的哪一个，也不拿 cli:<OS user> 冒充项目成员。
    actor = (getattr(args, "actor", "") or "").strip() or _sole_owner_uid(project.id)
    if not actor:
        print(
            "Error: 需要 --as <uid>（项目里有多个或没有 owner 时无法自动判断操作者）"
            " · pass --as <uid>",
            file=sys.stderr,
        )
        return 2
    result = flow_commands.set_project_display_name(
        flow_subjects.Credential(uid=actor),
        project_id=project.id,
        display_name=raw,
        reason=getattr(args, "reason", "") or "",
        # CLI 的操作者身份由**人**给出（不是模型自述）⇒ 账号事实可断言，免一次取数；
        # 「必须是项目 owner」这条判据仍在命令层第 3 级，不在这里重复实现。
        account=flow_subjects.Account(uid=actor, kind="human", status="active", source="cli"),
    )
    if not result.ok:
        payload = result.data if isinstance(result.data, dict) else {}
        detail = str(payload.get("message") or payload.get("reason") or "")
        print(f"Error: [{result.code or 'unknown'}] {detail}", file=sys.stderr)
        # 400/415/422 = 参数或语义不合法（库没动）⇒ 退出码 2；401/403/404/409 ⇒ 1
        return 2 if result.http_status in (400, 415, 422) else 1
    data = dict(result.data)
    before = project.display_name
    after = str(data.get("display_name") or "")
    shown_before = before or f"(none · 回落 name={project.name})"
    shown_after = after or f"(none · 回落 name={project.name})"
    print(f"ok display_name: {shown_before} -> {shown_after}")
    print(f"   name (稳定键 · stable key, 未改): {data.get('name') or project.name}")
    if not data.get("changed"):
        print("   changed=false（同值，未写库、未写事件 · idempotent no-op）")
    return 0


def _sole_owner_uid(project_id: str) -> str:
    """项目里**恰好一个** owner ⇒ 返回它；0 个或多个 ⇒ 空串（不猜谁在操作）。"""
    from .flow import authz as authz_mod

    owners = [m["uid"] for m in authz_mod.list_members(project_id) if m["role"] == "owner"]
    return owners[0] if len(owners) == 1 else ""


def _handle_project_invite(args) -> int:
    """``project invite`` —— 邮箱预置的**人用**入口（不发邮件，只落 pending 邀请）。

    退出码 · Exit codes:
      0 全部成功 / 1 有 invalid 或 conflict 行（也含执行失败）/ 2 参数非法（未落库）

    设计：``docs/design/email-invitations.md``（D1–D8）。这里**只做参数与上屏**，
    规则一律在 ``identity_invitations`` 里落地（CLI 不另写 SQL、不另判权限）。
    """
    from . import identity_invitations as invites
    from .flow import authz as authz_mod
    from .flow import projects as project_mod
    from .identity_store import IdentityStore

    action = getattr(args, "invite_action", None)
    if action is None:
        print("Error: missing invite action (import|list|revoke|reconcile)", file=sys.stderr)
        return 2

    def _resolve_project(ref: str) -> str | None:
        found = project_mod.get_project_opt(ref)
        return found.id if found is not None else None

    def _sole_owner(project_id: str) -> str:
        owners = [
            item["uid"]
            for item in authz_mod.list_members(project_id)
            if item["role"] == "owner"
        ]
        return owners[0] if len(owners) == 1 else ""

    # ── import ──
    if action == "import":
        try:
            rows, unknown = invites.read_people_csv(args.file)
        except invites.InvitationError as exc:
            print(f"Error: [{exc.code}] {exc.message}", file=sys.stderr)
            return 1

        by = (args.by or "").strip()
        if not by and (args.project or "").strip():
            resolved = _resolve_project(args.project)
            if resolved:
                by = _sole_owner(resolved)
        if not by:
            print(
                "Error: 需要 --by（邀请人 uid，必须是项目有效成员）· --by is required\n"
                "       查看成员：shepherd project member list <项目>",
                file=sys.stderr,
            )
            return 2

        with IdentityStore() as store:
            try:
                report = invites.import_invitations(
                    store,
                    tenant=args.tenant,
                    invited_by=by,
                    project_id=args.project,
                    role=args.role,
                    expires_at=args.expires,
                    rows=rows,
                    dry_run=bool(args.dry_run),
                    resolve_project=_resolve_project,
                    unknown_columns=unknown,
                )
            except invites.InvitationError as exc:
                print(f"Error: [{exc.code}] {exc.message}", file=sys.stderr)
                return 1

        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            if report["unknown_columns"]:
                print(
                    "  ! 忽略未知列 · unknown columns: "
                    + ", ".join(report["unknown_columns"]),
                    file=sys.stderr,
                )
            print(
                f"邀请导入 · invite import  tenant={report['tenant']} by={report['invited_by']}"
                + ("  [dry-run：未落库]" if report["dry_run"] else "")
            )
            for bucket, label in (
                ("created", "新建"),
                ("updated", "更新"),
                ("skipped_duplicate", "重复跳过"),
                ("invalid", "不合法"),
                ("conflict", "冲突"),
            ):
                for item in report[bucket]:
                    ident = item.get("invitation_id") or "—"
                    print(f"  {label:6s} {item['email']:28s} {ident:34s} {item['reason']}")
            print(
                f"  合计 · rows={report['rows']} created={len(report['created'])}"
                f" updated={len(report['updated'])}"
                f" skipped_duplicate={len(report['skipped_duplicate'])}"
                f" invalid={len(report['invalid'])} conflict={len(report['conflict'])}"
            )
        bad = len(report["invalid"]) + len(report["conflict"])
        if bad:
            print(
                f"Error: {bad} 行未导入（invalid/conflict）· {bad} row(s) rejected",
                file=sys.stderr,
            )
            return 1
        return 0

    # ── list ──
    if action == "list":
        project_id = _resolve_project(args.project) if (args.project or "").strip() else ""
        if (args.project or "").strip() and not project_id:
            print(f"Error: project not found: {args.project}", file=sys.stderr)
            return 1
        with IdentityStore() as store:
            items = invites.list_invitations(
                store, tenant=args.tenant, project_id=project_id or "", state=args.state
            )
        if args.json:
            print(
                json.dumps(
                    [
                        {
                            **{k: getattr(item, k) for k in (
                                "id", "tenant", "uid", "project_id", "role", "invited_by",
                                "state", "membership_state", "expires_at", "created_at",
                                "claimed_at", "claimed_sub", "revoked_at", "revoked_by",
                                "revoke_reason",
                            )},
                            "email": item.email_masked,
                        }
                        for item in items
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if not items:
            print("(no invitations)")
            return 0
        print(
            f"邀请 · invitations  tenant={args.tenant}  共 {len(items)} 条"
        )
        for item in items:
            print(
                f"  {item.email_masked:28s} {item.state:8s} {item.membership_state:14s}"
                f" role={item.role:10s} project={item.project_id or '—':20s}"
                f" uid={item.uid}  exp={item.expires_at or '—'}  id={item.id}"
            )
        return 0

    # ── revoke ──
    if action == "revoke":
        by = (args.by or "").strip() or _operator_identity()
        with IdentityStore() as store:
            try:
                item = invites.revoke(store, args.invitation_id, by=by, reason=args.reason)
            except invites.InvitationError as exc:
                print(f"Error: [{exc.code}] {exc.message}", file=sys.stderr)
                return 1
        print(
            f"ok revoked {item.id}  {item.email_masked}  state={item.state}"
            f"  by={by}  reason={item.revoke_reason or '—'}"
        )
        return 0

    # ── reconcile ──
    if action == "reconcile":
        with IdentityStore() as store:
            report = invites.reconcile(store, limit=args.limit)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        print(
            f"补偿重试 · reconcile  retried={report['retried']} applied={report['applied']}"
            f" needs_approval={report['needs_approval']} failed={report['failed']}"
        )
        for invitation_id in report["invitation_ids"]:
            print(f"  {invitation_id}")
        return 0

    print(f"Unknown invite action: {action}", file=sys.stderr)
    return 2


def _print_member_scope_hint(uid: str, role: str) -> None:
    """#147 · 角色提升后的 grant scope 提示（只读；绝不自动授予）。

    角色 → 所需 self scopes 表见 ``docs/design/agent-ownership.md`` §四。非智能体
    目标（human / app）不打印（避免误导）；现有授权读不到时明说不可判定而不是
    ``all held``。
    """
    from .flow import grant_policy

    try:
        hint = grant_policy.role_scope_hint(uid, role)
    except Exception:  # noqa: BLE001 - 提示是附加信息，读不到不影响已成功的成员写入
        return
    if not hint.applicable:
        return
    print(f"  required_scopes  {' '.join(hint.required_scopes)}")
    if hint.grants_status != grant_policy.GRANTS_STATUS_OK:
        print("  missing_scopes   (unavailable) 现有授权读取失败，不声称 all held")
        print(f"  next_step        shepherd ownership show --agent {uid}")
    elif hint.all_held:
        print(
            f"  missing_scopes   (all held) 所需 {len(hint.required_scopes)} 项 scope 均已持有"
        )
    else:
        print(f"  missing_scopes   {' '.join(hint.missing_scopes or ())}")
        print(f"  next_step        {hint.next_step}")
    print("  note             scope 是全局授权：其他项目同样生效（见 docs/design/agent-ownership.md）")


def _handle_project_owner_claim(args) -> int:
    """``project owner claim`` —— 无活跃人类 owner 时的 break-glass 任命（#130）。

    操作者身份**只**来自 :func:`shepherd.profile_cli.operator.resolve_operator`
    的进程内证明（``profile.yaml`` ``role: platform-admin`` + cgroup/unit 证明）——
    没有 ``--by``，用户无法自述身份。判定与落库都在
    :func:`shepherd.flow.owner_claim.claim_owner_breakglass`（单事务）。

    退出码 · Exit codes:
      0 成功 / 1 项目不存在或内部失败（未落库）/ 2 拒绝（未落库）；
      3 操作者身份证不出来（fail closed）
    """
    from .flow import db as flow_db
    from .flow import owner_claim as claim_mod
    from .flow import projects as project_mod
    from .paths import get_shepherd_home
    from .profile_cli.operator import resolve_operator

    ref = (getattr(args, "name", "") or "").strip()
    if not ref:
        print("Error: 项目名或 id 必填 · project name or id is required", file=sys.stderr)
        return claim_mod.EXIT_REFUSED
    project = project_mod.get_project_opt(ref)
    if project is None:
        print(
            f"Error: [{claim_mod.CODE_PROJECT_NOT_FOUND}] project not found: {ref}",
            file=sys.stderr,
        )
        return claim_mod.EXIT_FAILED

    operator = resolve_operator(get_shepherd_home())

    conn = flow_db._connect()
    try:
        result = claim_mod.claim_owner_breakglass(
            conn,
            project_id=project.id,
            target_uid=(getattr(args, "to_uid", "") or "").strip(),
            reason=(getattr(args, "reason", "") or "").strip(),
            operator=operator,
        )
    except claim_mod.OwnerClaimError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return exc.exit_code
    finally:
        from .flow import _sqlite_guard as guard

        guard.close_quietly(conn)
    print(
        f"ok project={result.project_id} owner={result.target_uid}"
        f" previous_role={result.previous_role or 'none'}"
        f" by_profile={result.operator_profile} operator_uid={result.operator_uid}"
        f" unit={result.operator_unit} event_id={result.event_id}"
    )
    return claim_mod.EXIT_OK


def _handle_project(args) -> int:
    """project 子命令 —— 建 / 列 / 看 / 加路径（**人用**，复用 ``flow/projects.py``）。

    退出码 · Exit codes:
      0 成功 / 1 未找到或执行失败（含重名 / 路径冲突，**未落库或未变更**）
      / 2 参数非法（**未落库**）

    ⚠️ 本入口**不再走审批** —— §13 裁定 2 管的是「**智能体**建项目需人类授权」；
    人自己敲 CLI 就是他本人的授权：``created_by`` 记 ``cli:<OS user>`` 作审计归属，
    真正的 owner 必须由 ``--owner`` 给一个身份账本里的 active uid。
    """
    from .flow import projects as project_mod

    action = getattr(args, "project_action", None)
    if action is None:
        print(
            "Error: missing project action (create|list|show|rename|add-path)",
            file=sys.stderr,
        )
        return 2

    if action == "owner" and getattr(args, "owner_action", None) == "claim":
        return _handle_project_owner_claim(args)

    if action == "seed-task-seq":
        return _handle_project_seed_task_seq(args)

    if action == "backfill-task-keys":
        return _handle_project_backfill_task_keys(args)

    if action == "invite":
        return _handle_project_invite(args)

    if action in ("member", "owner"):
        from .flow import authz as authz_mod

        member_action = getattr(args, "member_action", None)
        # ``member approve`` 只需要 grant_id + --by（grant_id 全局唯一，不需要项目名）
        if action == "member" and member_action == "approve":
            by = (args.by or "").strip()
            if not by:
                print("Error: member approve 需要 --by <人类 uid>", file=sys.stderr)
                return 2
            try:
                authz_mod.approve_grant(args.grant_id.strip(), approved_by=by)
            except authz_mod.AuthzError as exc:
                print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
                return 1
            print(f"ok approved grant_id={args.grant_id.strip()} by={by}")
            return 0

        project = project_mod.get_project_opt(args.name)
        if project is None:
            print(f"Error: project not found: {args.name}", file=sys.stderr)
            return 1

        def _sole_owner() -> str:
            # ``cli:<OS user>`` 不是可认证主体：不能当默认操作人，更不能当人类审批人
            owners = [
                m["uid"]
                for m in authz_mod.list_members(project.id)
                if m["role"] == "owner" and not str(m["uid"]).startswith("cli:")
            ]
            return owners[0] if len(owners) == 1 else ""

        if action == "owner":
            owner_action = getattr(args, "owner_action", None)
            if owner_action == "repair":
                stale = (args.from_uid or "").strip()
                target = (args.to_uid or "").strip()
                by = (args.by or "").strip()
                if not stale or not target or not by:
                    print(
                        "Error: owner repair 需要显式 --from / --to / --by",
                        file=sys.stderr,
                    )
                    return 2
                try:
                    authz_mod.repair_owner(
                        project.id, stale, target, repaired_by=by
                    )
                except authz_mod.AuthzError as exc:
                    print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
                    return 1
                print(
                    f"ok repaired owner from={stale} to={target}"
                    f" project={project.id} by={by}"
                )
                return 0
            if owner_action != "init":
                print("Error: missing owner action (init|repair|claim)", file=sys.stderr)
                return 2
            by = (args.by or "").strip() or _operator_identity()
            try:
                authz_mod.bootstrap_owner(project.id, args.uid.strip(), granted_by=by)
            except authz_mod.AuthzError as exc:
                print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
                return 1
            print(f"ok owner={args.uid.strip()} project={project.id} by={by}")
            return 0

        if member_action == "list":
            members = authz_mod.list_members(project.id)
            if not members:
                print("(no members)")
                return 0
            for item in members:
                print(f"  {item['uid']:24s} {item['role']:10s} granted_by={item['granted_by']}")
            return 0

        by = (args.by or "").strip() or _sole_owner()
        if not by:
            print(
                "Error: 需要 --by（授予者），或项目里恰好只有一个可认证 owner 时自动取它",
                file=sys.stderr,
            )
            return 2
        try:
            if member_action == "add":
                uid_text = args.uid.strip()
                authz_mod.grant(project.id, uid_text, args.role, granted_by=by)
                print(f"ok {uid_text} role={args.role} project={project.id}")
                _print_member_scope_hint(uid_text, args.role)
            elif member_action == "remove":
                if not authz_mod.revoke_member(project.id, args.uid.strip(), revoked_by=by):
                    print(f"Error: {args.uid.strip()} 不是该项目有效成员", file=sys.stderr)
                    return 1
                print(f"ok revoked {args.uid.strip()} project={project.id}")
            elif member_action == "propose":
                if str(by).startswith("cli:"):
                    print(
                        "Error: 提议者不能是 cli: 身份；请用 --by <可认证成员 uid>",
                        file=sys.stderr,
                    )
                    return 2
                grant_id = authz_mod.propose_grant(
                    project.id,
                    args.uid.strip(),
                    args.role,
                    proposed_by=by,
                    reason=getattr(args, "reason", "") or "",
                )
                print(
                    f"ok proposed grant_id={grant_id} uid={args.uid.strip()}"
                    f" role={args.role} project={project.id} by={by}"
                )
            else:
                print(
                    "Error: missing member action (list|add|remove|propose|approve)",
                    file=sys.stderr,
                )
                return 2
        except authz_mod.AuthzError as exc:
            print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
            return 1
        return 0

    # ── list ──
    if action == "list":
        projects = project_mod.list_projects()
        if not projects:
            print("(no projects)")
            return 0
        for project in projects:
            paths = project_mod.list_paths(project.id)
            # 显示名优先；为空回落 name（稳定键）。两者的区别在下面那行注明，
            # 免得「改了显示名」看起来像「编号前缀换了个项目」
            label = project.label
            if project.workspace_mode == project_mod.WORKSPACE_MODE_NONE:
                # 管理型项目：**没有工作区不是异常**，如实说清楚
                print(
                    f"  {label:20s} {project.id:20s} "
                    f"无工作区 · workspace: none"
                )
            else:
                primary = next((p.path for p in paths if p.is_primary), "")
                print(
                    f"  {label:20s} {project.id:20s} paths={len(paths):<3d} "
                    f"workspace={project.workspace_mode} primary={primary or '—'}"
                )
            if project.display_name:
                print(f"    name (稳定键 · stable key): {project.name}")
            if project.description:
                print(f"    {project.description}")
        return 0

    # ── show ──
    if action == "show":
        project = project_mod.get_project_opt(args.name)
        if project is None:
            print(f"Error: project not found: {args.name}", file=sys.stderr)
            return 1
        _print_project(project, project_mod.list_paths(project.id))
        return 0

    # ── rename（改显示名；**不**改稳定键 name）──
    if action == "rename":
        return _handle_project_rename(args)

    # ── create ──
    if action == "create":
        name = (args.name or "").strip()
        if not name:
            print("Error: 项目名不能为空 · project name is required", file=sys.stderr)
            return 2
        try:
            workspace_mode = project_mod.normalize_workspace_mode(
                getattr(args, "workspace_mode", project_mod.DEFAULT_WORKSPACE_MODE)
            )
        except project_mod.ProjectError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        raw_paths = [p for p in (args.paths or []) if p and p.strip()]
        # 两个方向都**明确报错**，不静默忽略、也不自动转模式：
        #   ① integrated（默认）必须给路径 —— 既有铁律「不建空项目」
        #   ② none 给了路径 ⇒ 意图自相矛盾（要工作区就该用 integrated）
        if workspace_mode == project_mod.WORKSPACE_MODE_NONE:
            if raw_paths:
                print(
                    "Error: --workspace-mode none 不接受 --path —— 管理型项目没有工作区；"
                    "要挂路径请用 --workspace-mode integrated"
                    " · a workspace-less project takes no --path",
                    file=sys.stderr,
                )
                return 2
        elif not raw_paths:
            print(
                "Error: 至少给一条 --path（绝对路径）· at least one --path is required"
                " —— 不建空项目 · an empty project is not created"
                "（没有工程的项目请显式用 --workspace-mode none · "
                "use --workspace-mode none for a management-only project）",
                file=sys.stderr,
            )
            return 2
        try:
            paths = [project_mod.normalize_path(p) for p in raw_paths]
        except project_mod.ProjectError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if len(set(paths)) != len(paths):
            print(
                f"Error: --path 里有重复路径 · duplicate path: {paths}",
                file=sys.stderr,
            )
            return 2
        try:
            primary_index = _resolve_primary_index(args.primary, paths)
        except (ValueError, project_mod.ProjectError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        created_by = (args.created_by or "").strip() or _operator_identity()
        owner = (getattr(args, "owner", None) or "").strip()
        if not owner:
            print(
                "Error: project create 需要 --owner <uid>（身份账本里的 active 人类）"
                " · --owner is required and must be an active ledger identity; "
                "cli:<OS user> 不能当 owner",
                file=sys.stderr,
            )
            return 2
        agent = (getattr(args, "agent", None) or "").strip()
        try:
            project = project_mod.create_project(
                name=name,
                description=args.description or "",
                created_by=created_by,
                project_key=args.project_key,
                workspace_mode=workspace_mode,
                owner_uid=owner,
                agent_uid=agent,
                require_owner=True,
            )
        except project_mod.ProjectOwnerUnknown as exc:
            print(f"Error: [project_owner_unknown] {exc}", file=sys.stderr)
            return 1
        except project_mod.ProjectError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        added, failed = [], []
        for index, path in enumerate(paths):
            role = (
                project_mod.ROLE_PRIMARY if index == primary_index
                else project_mod.ROLE_SECONDARY
            )
            try:
                added.append(project_mod.add_path(project.id, path, role=role))
            except project_mod.ProjectError as exc:
                failed.append((path, str(exc)))

        print(
            f"created project {project.name} ({project.id}) key={project.project_key}"
            f" workspace={project.workspace_mode} by {project.created_by}"
        )
        if project.workspace_mode == project_mod.WORKSPACE_MODE_NONE:
            print("  无工作区 · workspace: none（管理型项目，不挂路径）")
        for row in added:
            mark = "*" if row.is_primary else " "
            print(f"  {mark} {row.role:9s} {row.path}")
        for path, reason in failed:
            # 项目已建、路径没挂上 ⇒ **如实说**（不静默吞），退出码 1
            print(f"  ! {path}: {reason}", file=sys.stderr)
        if failed:
            print(
                f"Error: {len(failed)} 条路径未挂上（项目已创建）· "
                f"{len(failed)} path(s) failed (project exists)",
                file=sys.stderr,
            )
            return 1
        return 0

    # ── add-path ──
    if action == "add-path":
        try:
            row = project_mod.add_path(
                args.name,
                args.path,
                name=args.alias or "",
                role=project_mod.ROLE_PRIMARY if args.primary else project_mod.ROLE_SECONDARY,
            )
        except project_mod.ProjectNotFound as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except project_mod.ProjectError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(f"added path to {args.name}: {row.role} {row.path}")
        return 0

    print(f"Unknown project action: {action}", file=sys.stderr)
    return 2


def _fmt_ms(ms: Any) -> str:
    """epoch 毫秒 ⇒ 本地可读时间；``0``/坏值 ⇒ ``—``（不编造时间）。"""
    try:
        value = int(ms or 0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    try:
        from datetime import datetime

        return datetime.fromtimestamp(value / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return str(value)


def _pad(text: Any, width: int) -> str:
    """按**显示宽度**补空格（CJK 算 2 列）—— 中英混排的表头才对齐。"""
    import unicodedata

    raw = str(text)
    shown = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in raw)
    return raw + " " * max(0, width - shown)


_GATE_STATE_TEXT = {
    "absent": "库不存在（还没有数据）",
    "not_installed": "未装门禁层（gate_policy 表不存在）",
    "closed": "已装门禁层 · 未开闸",
    "enforced": "已装门禁层 · 已开闸",
    "unreadable": "读不出（取不到，不猜）",
}


def _handle_gate(args) -> int:
    """gate 子命令 —— 门禁开关的**唯一**人手入口（status / enable / disable）。

    退出码 · Exit codes:
      0 成功（含幂等命中：什么都没变）/ 1 项目查不到、库或表不可写、未变更
      / 2 参数非法

    纪律：开关是**数据行**（``gate_policy``），改它就是改生产行为 —— 所以
    - 写之前先解析项目（id/name 都认），查不到 ⇒ 拒绝（防手抖 typo 开一个死闸）；
    - 重复 enable 幂等（不插行、不写事件）；
    - 真变更与 ``domain_events`` 同一事务（可追溯谁在什么时候开的）。
    """
    from .flow import gate as gate_mod

    action = getattr(args, "gate_action", None)
    if action is None:
        print("Error: missing gate action (status|enable|disable)", file=sys.stderr)
        return 2

    db = ((getattr(args, "db", None) or "").strip()) or None
    project_ref = (getattr(args, "project", None) or "").strip()

    # ── status ──
    if action == "status":
        view = gate_mod.policy_view(path=db)
        state = str(view.get("state") or "unknown")
        projects = list(view.get("projects") or [])
        orphans = list(view.get("orphan_policies") or [])
        global_row = view.get("global") or {}

        if project_ref:
            pid = gate_mod.normalize_project_id(project_ref)
            if pid:
                projects = [
                    item for item in projects
                    if item.get("project_id") == pid or item.get("name") == project_ref
                ]
                orphans = [item for item in orphans if item.get("project_id") == pid]
                if not projects and not orphans:
                    print(
                        f"Error: 项目不存在或没有策略行 · project not found: {project_ref}",
                        file=sys.stderr,
                    )
                    return 1
            else:
                # 只问全局行
                projects, orphans = [], []

        print("门禁状态 · gate status")
        print(f"  库 · db            {view.get('path') or '(未解析出路径)'}")
        print(f"  门禁层 · layer     {_GATE_STATE_TEXT.get(state, state)}")
        enforced = view.get("enforced_projects") or []
        print(f"  开闸 · enforced    {len(enforced)} 个项目行生效" + (f"：{', '.join(enforced)}" if enforced else ""))

        if projects:
            print()
            print(
                "  " + _pad("项目 · project", 38) + _pad("开闸", 6) + _pad("来源", 8)
                + _pad("enforce", 9) + _pad("最近变更人", 16) + "时间"
            )
            for item in projects:
                label = f"{item.get('name') or '?'} ({item.get('project_id')})"
                scope = {"project": "本项目", "global": "全局", "none": "—"}.get(
                    str(item.get("scope")), str(item.get("scope"))
                )
                enforce = item.get("enforce")
                enforce_text = "—" if enforce is None else ("1" if enforce else "0")
                print(
                    "  " + _pad(label, 38)
                    + _pad("yes" if item.get("enabled") else "no", 6)
                    + _pad(scope, 8)
                    + _pad(enforce_text, 9)
                    + _pad(item.get("updated_by") or "—", 16)
                    + _fmt_ms(item.get("updated_at_ms"))
                )
        for item in orphans:
            print(
                f"  {item.get('label') or '?'}  [不在 projects 表里]  "
                f"enforce={'1' if item.get('enforce') else '0'}  "
                f"{item.get('updated_by') or '—'}  {_fmt_ms(item.get('updated_at_ms'))}"
            )

        if not project_ref:
            if global_row:
                print()
                print(
                    f"  全局行 · global     enforce={'1' if global_row.get('enforce') else '0'}  "
                    f"{global_row.get('updated_by') or '—'}  "
                    f"{_fmt_ms(global_row.get('updated_at_ms'))}"
                )
            else:
                print()
                print("  全局行 · global     （无策略行）")

        print()
        if not enforced:
            print("  ⇒ 门禁未启用：完成/归档不会被拦（行为与未装门禁层一致）")
        else:
            print("  ⇒ 已开闸：任一检查求值失败即以 check_error 拦下（判不了 = 不放行）")
            print("     关闸：shepherd gate disable --project <项目>")
        return 0

    # ── enable / disable ──
    want = action == "enable"
    pid = gate_mod.normalize_project_id(project_ref)
    if not project_ref:
        print("Error: --project 不能为空（全局行写 global）", file=sys.stderr)
        return 2
    if pid:
        resolved = gate_mod.resolve_project_id(pid, path=db)
        if resolved is None:
            print(
                f"Error: 项目不存在（按 id/name 查 projects 表都没命中）：{project_ref}\n"
                f"       先建项目：shepherd project create <name> --path <abs>；"
                f"确要全局开闸：--project global",
                file=sys.stderr,
            )
            return 1
        pid = resolved

    who = ((getattr(args, "by", None) or "").strip()) or _operator_identity()
    try:
        change = gate_mod.set_policy(pid, enforce=want, updated_by=who, path=db)
    except gate_mod.GatePolicyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    label = gate_mod.project_label(pid)
    verb = "开闸" if want else "关闸"
    if not change.changed:
        print(
            f"未变更 · unchanged: {label} 的 enforce 已经是 "
            f"{'1' if want else '0'}（幂等：未写库、未写事件）"
        )
    else:
        print(
            f"{verb} · {'enabled' if want else 'disabled'}: {label}  enforce={'1' if want else '0'}"
            f"  变更人={change.updated_by}  时间={_fmt_ms(change.updated_at_ms)}"
            f"  事件=#{change.event_id if change.event_id is not None else '（未留痕）'}"
            + ("  （--enforce 显式声明）" if want and bool(getattr(args, "enforce", False)) else "")
        )
        if change.event_id is None:
            print(
                "  ⚠️ domain_events 表不存在（批次 023 未装）⇒ 本次变更查不到谁改的："
                "先跑 ensure_schema 补表",
                file=sys.stderr,
            )
    # 关闸后仍可能被**全局行**拦着（``policy_enabled`` 是 ``IN (项目, '')``）——
    # 变更与否都要喊，否则人会以为已经关掉了。
    if not want:
        global_row = gate_mod.policy_view(path=db).get("global") or {}
        if global_row.get("enforce"):
            print(
                "  ⚠️ 全局行 enforce=1 仍生效：本项目**仍然会被拦**（全局行优先于项目行）\n"
                "     要关全局：shepherd gate disable --project global",
                file=sys.stderr,
            )
    return 0


def _ownership_request(args) -> int:
    """``ownership request`` —— 发起绑定请求。"""
    from . import identity_ownership as own

    key = (args.idempotency_key or "").strip() or f"cli-{uuid.uuid4().hex[:12]}"
    with own.OwnershipStore() as store:
        request_id, token = store.request_binding(
            args.agent, args.owner, idempotency_key=key, ttl_seconds=args.ttl
        )
        request = store.get_request(request_id)
    print(f"归属请求已创建 · request created: {request_id}")
    print(f"  agent            {args.agent}")
    print(f"  owner            {args.owner}")
    print(f"  expires_at       {(request.expires_at if request else '') or '—'}")
    print(f"  idempotency_key  {key}")
    if token:
        print(f"  claim_token      {token}")
        print("  ⇒ token 只在这里出现一次（库里只有 sha256）：现在交给目标 owner，之后取不回来")
    else:
        print("  claim_token      （幂等重放：token 不再回显，用原 request_id 继续 confirm）")
    print()
    print(f"  下一步 · next: shepherd ownership confirm --request {request_id} --actor {args.owner}")
    return 0


def _print_grants(grants: list, indent: str = "  ") -> None:
    """授权集合上屏（与 ``confirm`` / ``show`` 共用一种形态）。"""
    for grant in grants:
        print(f"{indent}  - {_pad(grant.scope, 24)}acting_as={grant.acting_as}")


def _ownership_confirm(args) -> int:
    """``ownership confirm`` —— 目标 owner 本人确认绑定（领域层判人，本层不判）。"""
    from . import identity_ownership as own
    from .flow import grant_ceiling

    with own.OwnershipStore() as store:
        if args.grants:
            # #51 P5b：``--grant`` 越出默认基线的部分要过 owner 天花板 —— 命令行不是
            # 绕过口。顺序与 HTTP 侧一致：**先**归一化（未知作用域 / 永不授予 ⇒
            # ``unknown_scope`` / ``scope_not_grantable``），**再**判天花板；且只在
            # 「请求确实 pending、调用方就是目标 owner」时提前判 —— 其余情形
            # （不存在 / 终态 / 过期 / 换个人）交给领域层，它的判据更具体。
            normalized = own.normalize_grants(args.grants)
            request = store.get_request(args.request_id)
            if (
                request is not None
                and request.status == "pending"
                and request.target_owner_uid == args.actor
            ):
                grant_ceiling.enforce_owner_ceiling(
                    args.actor, request.agent_uid, [scope for scope, _ in normalized]
                )
        binding = store.confirm(args.request_id, args.actor, initial_grants=args.grants)
        grants = store.list_grants(binding.agent_uid)
    print("绑定已确认 · binding confirmed")
    print(f"  agent     {binding.agent_uid}")
    print(f"  owner     {binding.owner_uid}")
    print(f"  status    {binding.status}")
    print(f"  revision  {binding.revision}")
    print(f"  授权        {len(grants)} 项 · grants")
    _print_grants(grants)
    print()
    print(
        "  下一步 · next: 按绑定的 owner / revision 重新铸凭据"
        "（revision=0 的存量 key 下次请求即 authz_stale）"
    )
    return 0


def _ownership_revoke(args) -> int:
    """``ownership revoke`` —— owner 本人或管理员撤销绑定。"""
    from . import identity_ownership as own
    from .flow import _sqlite_guard as guard
    from .flow import credentials as credential_store

    kind = "admin" if args.admin else "human"
    with own.OwnershipStore() as store:
        before = store.get_binding(args.agent)
        binding = store.revoke(args.agent, args.actor, kind, reason=args.reason)
    # #93b · 撤销回收：吊销该 uid 名下未过期的 enrollment bootstrap 凭据（管理员
    # CLI 路径同样覆盖；API 路径见 ``ApiApp._revoke_ownership``）。
    revoked_bootstrap = 0
    conn = credential_store.connect_for_write()
    if conn is not None:
        try:
            revoked_bootstrap = credential_store.revoke_enrollment_keys(
                conn, binding.agent_uid
            )
            conn.commit()
        finally:
            guard.close_quietly(conn)
    already = before is not None and before.status == "revoked"
    if already:
        print("绑定已是撤销状态（幂等：未写第二遍事件、未再加 revision）")
    else:
        print("绑定已撤销 · binding revoked")
    print(f"  agent      {binding.agent_uid}")
    print(f"  owner      {binding.owner_uid}")
    print(f"  status     {binding.status}")
    print(f"  revision   {binding.revision}")
    print(f"  revoked_at {binding.revoked_at or '—'}")
    print(f"  actor_kind {kind}")
    if revoked_bootstrap:
        print(f"  bootstrap  {revoked_bootstrap} 把 enrollment 凭据已吊销 · revoked")
    print()
    print("  ⇒ 授权行保留但绑定已失效（生效 = 绑定有效 ∧ 有授权 ∧ 项目 ACL 允许）")
    print(f"  ⇒ 旧 revision 的凭据下一次请求即 authz_stale；重新绑定："
          f"shepherd ownership request --agent {binding.agent_uid} --owner <owner_uid>")
    return 0


def _ownership_grants(args) -> int:
    """``ownership grants`` —— owner 自管授权的 CLI 入口（#51 P5b，目前只有 ``set``）。

    与 HTTP 的 ``PUT /v1/agents/{agentUid}/ownership/grants`` 是同一件事、同一套判据：
    解析参数 → 归一化清单 → owner 天花板 → 领域层完整替换 → 上屏。
    """
    action = getattr(args, "grants_action", None)
    if action != "set":
        print("Error: missing grants action (set)", file=sys.stderr)
        return 2
    return _ownership_grants_set(args)


def _ownership_grants_set(args) -> int:
    """``ownership grants set`` —— **完整替换**某 agent 的授权集合。

    三条纪律：

    - **完整替换**：``--grant`` 给的就是全部内容；清空要显式 ``--clear``
      （「什么也没给」与「刻意清空」在命令行上不能长得一样）；
    - **owner 天花板**：与 HTTP 共用 ``flow/grant_ceiling``，越权 ⇒ 退出码 2 +
      ``[grant_exceeds_owner]``（CLI 不是绕过口）；
    - **不写 SQL**：唯一写入口仍是 ``OwnershipStore.set_grants``。
    """
    from . import identity_ownership as own
    from .flow import grant_ceiling

    grants = list(args.grants or [])
    if not grants and not args.clear:
        print(
            "Error: [grants_required] 完整替换必须显式给出 --grant <scope> ..."
            "（清空请用 --clear）",
            file=sys.stderr,
        )
        return 2
    normalized = own.normalize_grants(grants)  # 形状 / 清单错 ⇒ 稳定码（与 HTTP 同一套）
    grant_ceiling.enforce_owner_ceiling(
        args.actor, args.agent, [scope for scope, _ in normalized]
    )

    with own.OwnershipStore() as store:
        binding = store.set_grants(
            args.agent,
            args.actor,
            grants,
            expected_revision=args.revision,
            reason=args.reason,
        )
        rows = store.list_grants(binding.agent_uid)
    print("授权已替换 · grants replaced")
    print(f"  agent     {binding.agent_uid}")
    print(f"  owner     {binding.owner_uid}")
    print(f"  revision  {binding.revision}")
    print(f"  授权        {len(rows)} 项 · grants")
    _print_grants(rows)
    print()
    print(
        "  ⇒ 改动会抬 revision：旧 revision 的凭据下一次请求即 authz_stale"
        "（按新 revision 重铸即可）"
    )
    return 0


def _ownership_show(args) -> int:
    """``ownership show`` —— 只读：不建库、不写行（账本不存在 ⇒ ``agent_not_bound``）。"""
    from . import identity_ownership as own

    binding = own.binding_of(args.agent)
    if binding is None:
        print(
            f"Error: [{own.CODE_AGENT_NOT_BOUND}] 智能体 {args.agent} 没有归属绑定"
            "（账本不存在也算没有：不建库、不猜）",
            file=sys.stderr,
        )
        return 1
    grants = own.grants_of(args.agent)
    print("归属 · ownership")
    print(f"  agent         {binding.agent_uid}")
    print(f"  owner         {binding.owner_uid}")
    print(f"  status        {binding.status}")
    print(f"  revision      {binding.revision}")
    print(f"  created_at    {binding.created_at or '—'}")
    print(f"  confirmed_at  {binding.confirmed_at or '—'}")
    print(f"  revoked_at    {binding.revoked_at or '—'}")
    print(f"  授权            {len(grants)} 项 · grants")
    _print_grants(grants)
    if not binding.active:
        print()
        print("  ⚠️ 绑定不是 active：需重新 request + confirm（revision 继续递增，不原地换绑）")
    elif not grants:
        print()
        print("  ⚠️ 没有任何授权：生效 = 绑定有效 ∧ 有授权 ∧ 项目 ACL 允许")
    return 0


def _ownership_list(args) -> int:
    """``ownership list`` —— 只读：列出某个 owner 名下的智能体。"""
    from . import identity_ownership as own

    items = own.agents_of(args.owner, include_revoked=args.include_revoked)
    scope = "绑定（含已撤销）" if args.include_revoked else "active 绑定"
    if not items:
        print(f"（{args.owner} 名下没有{scope} · no bindings）")
        return 0
    print(f"{args.owner} 名下的智能体 · agents owned（{len(items)}）")
    print(
        "  " + _pad("agent", 28) + _pad("status", 10) + _pad("rev", 6)
        + _pad("created_at", 22) + "confirmed_at"
    )
    for item in items:
        print(
            "  " + _pad(item.agent_uid, 28) + _pad(item.status, 10)
            + _pad(item.revision, 6) + _pad(item.created_at or "—", 22)
            + (item.confirmed_at or "—")
        )
    return 0


def _reconcile_findings(db: str | None) -> list[dict[str, Any]] | None:
    """只读盘点 ``agent_keys``：**不改库**，返回待处理的 uid 与建议（``None`` = 库不可读）。"""
    from . import identity_ownership as own
    from .flow import _sqlite_guard as guard

    conn = guard.connect_existing(db)
    if conn is None:
        return None
    try:
        if not guard.has_table(conn, "agent_keys"):
            return []
        columns = guard.table_columns(conn, "agent_keys")
        # 老库可能还没补这两列 —— 缺列即「这一维全是空值」，不是查询失败。
        rev = "authz_revision" if "authz_revision" in columns else "0"
        owner_col = "owner_uid" if "owner_uid" in columns else "''"
        rows = conn.execute(
            "SELECT uid, COUNT(*) AS key_count,"
            f" SUM(CASE WHEN {rev} = 0 THEN 1 ELSE 0 END) AS zero_rev,"
            f" SUM(CASE WHEN COALESCE({owner_col}, '') = '' THEN 1 ELSE 0 END) AS missing_owner,"
            f" GROUP_CONCAT(DISTINCT NULLIF({owner_col}, '')) AS owners,"
            f" MAX({rev}) AS max_rev"
            " FROM agent_keys WHERE status = 'active' GROUP BY uid ORDER BY uid"
        ).fetchall()
    finally:
        guard.close_quietly(conn)

    findings: list[dict[str, Any]] = []
    for row in rows:
        if not int(row["zero_rev"] or 0) and not int(row["missing_owner"] or 0):
            continue
        uid = str(row["uid"] or "")
        kind, _status = own.subject_facts(uid)
        if kind and kind != "agent":
            continue  # 明确不是智能体（人类 / app 主体）——不在本盘点范围
        binding = own.binding_of(uid)
        findings.append(
            {
                "uid": uid,
                "key_count": int(row["key_count"] or 0),
                "zero_rev": int(row["zero_rev"] or 0),
                "missing_owner": int(row["missing_owner"] or 0),
                "owners": str(row["owners"] or ""),
                "kind_unknown": not kind,
                "binding": binding,
            }
        )
    return findings


def _ownership_reconcile(args) -> int:
    """``ownership reconcile`` —— **只读**盘点（不写库、不铸 key）。

    判据（设计 §八「存量数据的 reconcile」）：active 智能体 key 里 ``authz_revision=0``
    （本列存在之前铸的）或 ``owner_uid=''``（未登记责任主体）。这两类一旦主体有了
    active 绑定就必然 ``authz_stale`` ⇒ 只报告「先建绑定 + 再重铸」，绝不自动动手。
    """
    from .flow import _sqlite_guard as guard

    db = (getattr(args, "db", None) or "").strip() or None
    findings = _reconcile_findings(db)
    if findings is None:
        print(
            f"Error: flow 数据库不存在或打不开（本命令不建库）：{db or guard.flow_db_path() or '?'}",
            file=sys.stderr,
        )
        return 1

    print("归属盘点 · ownership reconcile（只读 · read-only：不改库、不铸 key、不自动 reconcile）")
    print(f"  库 · db  {db or guard.flow_db_path() or '(未解析出路径)'}")
    if not findings:
        print("  ⇒ 没有需要盘点的凭据：每个 active 智能体 key 都带 revision 与 owner")
        return 0

    print(f"  ⇒ 待处理 {len(findings)} 个 uid（按 uid 聚合）")
    print()
    for item in findings:
        binding = item["binding"]
        if binding is None:
            state = "无绑定"
        else:
            state = f"{binding.status} revision={binding.revision} owner={binding.owner_uid}"
        print(
            "  " + _pad(f"agent {item['uid']}", 36)
            + _pad(f"keys={item['key_count']}", 9)
            + _pad(f"rev0={item['zero_rev']}", 9)
            + _pad(f"no_owner={item['missing_owner']}", 12)
            + f"binding={state}"
        )
        if item["kind_unknown"]:
            print("      · 身份账本查不到这个 uid（kind 未知）：先确认它确实是智能体")
        if binding is not None and binding.status == "active":
            print(
                f"      ⇒ 绑定已存在（revision={binding.revision}）：只需重铸凭据"
                "（revision=0 的旧 key 下次请求即 authz_stale）"
            )
            print("      ⇒ 重铸走 flow.credentials.mint_key()（当前无 CLI 入口；P2 门户会给端点）")
        else:
            owner_hint = item["owners"] or "<目标 owner uid>"
            if binding is not None:
                print(f"      · 绑定已撤销（revision={binding.revision}）：不能原地复活，须重新申请")
            print(
                f"      ⇒ shepherd ownership request --agent {item['uid']} --owner {owner_hint}"
            )
            print(
                f"      ⇒ shepherd ownership confirm --request <request_id> --actor {owner_hint}"
            )
            print("      ⇒ 再重铸凭据（旧 key 下次请求即 authz_stale）")
        print()
    return 0


def _ownership_backfill(args) -> int:
    """``ownership backfill-grants`` —— 给「有 active 绑定、零授权」的智能体补默认七项。

    为什么要这一步（#51 P5a）：授权在这一阶段变成**运行时**判据，绑定有效但一条授权都
    没有的智能体会在下一次受保护调用上 ``grant_missing``。这批形态是 P5a 之前
    「不经 confirm 直接写表」留下的（部署脚本 / 离线修复 / 夹具），不回填就会在升级
    当天把在跑的智能体按在地上。

    纪律（与 ``reconcile`` 同源，但这条**可以**写）：

    - **缺省只报告**：写库必须显式 ``--apply``（两种动作不共用一个默认值）；
    - **只补默认 self 七项**，不推断 owner 组授权（那是 owner 的显式决定）；
    - **只碰 active 绑定**、只碰零授权的 → 幂等，重复跑不新增不重复写事件；
    - **不动 revision**：抬版本会让所有在跑的凭据立刻 ``authz_stale``；
    - 账本不存在 ⇒ 退出码 1，**不建库**（一次回填不该顺手造出一个空账本）。
    """
    from . import identity_ownership as own
    from .flow import _sqlite_guard as guard

    probe = own.open_identity_db()
    if probe is None:
        print(
            "Error: 身份账本不存在（本命令不建库）：先用 `shepherd ownership request/confirm`"
            " 建立第一条绑定",
            file=sys.stderr,
        )
        return 1
    guard.close_quietly(probe)

    actor = str(getattr(args, "actor", "") or "").strip()
    apply_ = bool(getattr(args, "apply", False))
    with own.OwnershipStore() as store:
        report = store.backfill_default_grants(actor_uid=actor, dry_run=not apply_)

    mode = "写入 · apply" if apply_ else "只报告 · dry run（加 --apply 才写库）"
    print(f"默认授权回填 · ownership backfill-grants（{mode}）")
    print(f"  扫描 · scanned   {report['scanned']} 个 active 绑定")
    print(f"  待补 · backfill  {len(report['backfilled'])}")
    print(f"  跳过 · skipped   {len(report['skipped'])}（已有授权，不覆盖人的决定）")
    print(f"  作用域 · scopes  {', '.join(report['scopes'])}")
    for uid in report["backfilled"]:
        print(f"    · agent {uid}")
    if not report["backfilled"]:
        print("  ⇒ 没有需要回填的智能体（每个 active 绑定都至少有一行授权）")
        return 0
    if not apply_:
        print()
        print("  下一步 · next: shepherd ownership backfill-grants --apply")
    return 0


def _ownership_import_agents(args) -> int:
    """``ownership import-agents`` —— 导入存量 ``profiles/*/agent.json``（幂等）。

    显式写命令（不需要 ``--apply``）：调 :func:`identity_store.import_agent_profiles`，
    打印 profiles / identities / aliases / skipped 及跳过原因。只碰身份账本，
    不动 flow.db。
    """
    from . import identity_store

    try:
        report = identity_store.import_agent_profiles(getattr(args, "profiles_dir", None))
    except identity_store.IdentityStoreError as exc:
        print(f"Error: [identity_import_failed] {exc}", file=sys.stderr)
        return 1

    skipped = list(report.get("skipped") or [])
    print("存量身份导入 · ownership import-agents（幂等 · idempotent）")
    print(f"  profiles    {report.get('profiles', 0)}")
    print(f"  identities  {report.get('identities', 0)}")
    print(f"  aliases     {report.get('aliases', 0)}")
    print(f"  skipped     {len(skipped)}")
    for entry, reason in skipped:
        print(f"    - {entry}: {reason}")
    print()
    print(
        "  ⇒ 导入写身份账本（identities / identity_legacy_aliases）；"
        "重复执行不新增行；不动 flow.db"
    )
    return 0


def _print_migration_section(report: dict[str, Any], *, applied: bool) -> None:
    """打印成员别名迁移的计划 / 完成清单（CLI 上屏契约在这里收口）。"""
    items = report["done"] if applied else report["candidates"]
    label = "完成 · done" if applied else "计划 · plan"
    print(f"  {label}         {len(items)}")
    if not items:
        print("    （没有候选 · no candidates）")
        return
    for item in items:
        print(
            f"    · project={item['project_id']} from={item['from_uid']} "
            f"to={item['to_uid']} role={item['role_after']} action={item['action']}"
            + (f" role_before={item['role_before']}" if item.get("merged") else "")
        )


def _ownership_migrate_member_aliases(args) -> int:
    """``ownership migrate-member-aliases`` —— 迁移 ``project_members`` 旧 profile 名别名。

    缺省 dry-run（只读扫描、只报告）；``--apply`` 才写 flow.db，且 ``--by`` 必须是
    身份账本里的 active human。别名解析只认 ``identity_legacy_aliases``：唯一 uid
    才迁移，多个不同 uid ⇒ ambiguous 跳过，没有匹配 ⇒ unresolved 跳过（绝不猜）。
    """
    from . import identity_migration as migration

    apply_ = bool(getattr(args, "apply", False))
    try:
        report = migration.migrate_member_aliases(
            flow_db=getattr(args, "flow_db", None),
            identity_db=getattr(args, "identity_db", None),
            by=getattr(args, "by", ""),
            apply=apply_,
        )
    except migration.MigrationError as exc:
        print(f"Error: [{exc.code}] {exc.message}", file=sys.stderr)
        return exc.exit_code

    mode = "写入 · apply" if apply_ else "只报告 · dry run（加 --apply 才写库）"
    counts = report["skipped_counts"]
    print(f"成员别名迁移 · ownership migrate-member-aliases（{mode}）")
    print(f"  flow 库 · db      {report['flow_db'] or '(未解析出路径)'}")
    print(f"  identity 库       {report['identity_db']}")
    print(f"  操作人 · by       {report['actor'] or '—'}")
    print(f"  扫描 · scanned    {report['scanned']} 个 active 成员行")
    print(f"  跳过 · skipped    {len(report['skipped'])}")
    for reason in migration.SKIP_REASONS:
        print(f"    - {reason}: {counts.get(reason, 0)}")
    if report["skipped"]:
        print("  跳过明细 · skipped rows:")
        for item in report["skipped"]:
            extra = ""
            if item.get("aliases"):
                extra = f" aliases={','.join(item['aliases'])}"
            print(
                f"    · project={item['project_id']} uid={item['uid']} "
                f"role={item['role']} reason={item['reason']}{extra}"
            )
    if report["pending_grants"]:
        print(
            f"  ⚠️ pending_grants 有 {report['pending_grants']} 行 pending："
            "0.1.4 不迁移，保持原样"
        )
    _print_migration_section(report, applied=apply_)
    if apply_:
        print()
        if not report["done"]:
            print("  ⇒ 没有需要迁移的成员别名（第二次 apply 即此状态，幂等）")
    elif report["candidates"]:
        print()
        print(
            "  下一步 · next: shepherd ownership migrate-member-aliases --apply "
            f"--by {report['actor'] or '<active_human_uid>'}"
        )
    else:
        print()
        print("  ⇒ 没有需要迁移的成员别名（无 candidate）")
    return 0


def _handle_ownership(args) -> int:
    """ownership 子命令 —— 归属绑定的运维入口（**P2 门户之前的过渡入口**）。

    退出码 · Exit codes:
      0 成功（含幂等重放 / 幂等撤销）/ 1 只读查询没命中（``show`` 无绑定、库表不可读）
      / 2 参数非法或**领域拒绝**（``not_target_owner`` / ``agent_not_bound`` /
      ``ownership_exists`` / ``unknown_scope`` …，``code`` 一律打到 stderr）

    纪律：写操作只有 request / confirm / revoke，且都经
    :class:`~shepherd.identity_ownership.OwnershipStore` —— 本层不写一行 SQL、
    不自己判状态机；``show`` / ``list`` / ``reconcile`` **只读**，账本不存在时
    **不建库**（「查一下」不该留下一个半成品账本）。
    """
    from . import identity_ownership as own

    action = getattr(args, "ownership_action", None)
    handlers = {
        "request": _ownership_request,
        "confirm": _ownership_confirm,
        "revoke": _ownership_revoke,
        "grants": _ownership_grants,
        "show": _ownership_show,
        "list": _ownership_list,
        "reconcile": _ownership_reconcile,
        "backfill-grants": _ownership_backfill,
        "import-agents": _ownership_import_agents,
        "migrate-member-aliases": _ownership_migrate_member_aliases,
    }
    if action not in handlers:
        print(
            "Error: missing ownership action "
            "(request|confirm|revoke|grants|show|list|reconcile|backfill-grants"
            "|import-agents|migrate-member-aliases)",
            file=sys.stderr,
        )
        return 2
    try:
        return handlers[action](args)
    except own.OwnershipError as exc:
        print(f"Error: [{exc.code}] {exc.message}", file=sys.stderr)
        return 2


def _handle_soul(args) -> int:
    """框架内置 SOUL 只读查看 · Read-only view over framework SOULs.

    只有 list / show 两个形态 —— 修改一律由人经 git 落地（见 soul_registry）。
    """
    from .soul_registry import (
        framework_soul_path,
        list_framework_souls,
        read_framework_soul,
    )

    action = getattr(args, "soul_action", None)
    if action == "show":
        name = args.name
        path = framework_soul_path(name, language=args.lang)
        if not path:
            print(f"未找到框架 SOUL · framework SOUL not found: {name}", file=sys.stderr)
            return 1
        print(f"# {path}  [read-only · 只读]\n")
        print(read_framework_soul(name, language=args.lang))
        return 0

    if action in (None, "list"):
        souls = list_framework_souls()
        if not souls:
            print("（无框架 SOUL · no framework SOULs）")
            return 0
        print("框架内置 SOUL（只读 · read-only）:")
        for item in souls:
            mirror = "zh+en" if item["has_en"] else "zh"
            print(
                f"  {item['name']:<16} [{mirror}] "
                f"{item['chars']} chars (en {item['chars_en']})  {item['path']}"
            )
        return 0

    print(f"未知 soul 动作 · unknown soul action: {action!r}", file=sys.stderr)
    return 2


def _handle_workspace(args) -> int:
    """workspace 子命令 —— 落点与临时区生命周期的运维入口（人用）.

    Exit codes · 退出码:
      0 成功（``scratch check`` 时 = 没有未处置文件）
      1 有未处置文件 / 前置条件不满足（目标不存在、知识库缺库 …）
      2 参数非法（未给二级动作）

    ⚠️ 与工具 ``workspace`` 共用 ``workspace/lifecycle.py``：CLI 不是绕行口，
    账本、TTL、移动语义完全一致。
    """
    from .workspace import layout, lifecycle

    base = getattr(args, "workspace_base", None)
    area = (getattr(args, "workspace_action", None) or "").strip()
    agent = (getattr(args, "agent", "") or os.environ.get("SHEPHERD_PROFILE", "")).strip()

    if area == "scratch":
        action = (getattr(args, "scratch_action", None) or "").strip()
        if action == "check":
            report = lifecycle.check(
                task_id=getattr(args, "task_id", ""),
                story_id=getattr(args, "story_id", ""),
                agent=agent,
                base=base,
            )
            if getattr(args, "json", False):
                print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
            else:
                print(f"工作区 · workspace root: {report['root']}")
                print(f"检查范围 · owners: {', '.join(report['owners']) or '(none)'}")
                for row in report["entries"]:
                    extra = ""
                    if row.get("state") == lifecycle.STATE_DEFERRED:
                        extra = f"  (到期 {row.get('expires_at', '?')}：{row.get('reason', '')})"
                    print(f"  [{row['state']}] {row['path']}{extra}")
                if report["ok"]:
                    print("✅ 临时区已处置干净 · scratch is settled")
                else:
                    print(
                        f"⛔ 还有 {len(report['unhandled'])} 个文件未处置 · "
                        f"{len(report['unhandled'])} file(s) unsettled"
                    )
            return 0 if report["ok"] else 1
        if action == "sweep":
            report = lifecycle.sweep(apply=bool(getattr(args, "apply", False)), base=base).as_dict()
            if getattr(args, "json", False):
                print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
                return 0
            mode = "已执行 · applied" if report["applied"] else "预演 · dry-run（--apply 才会动手）"
            print(f"清扫模式 · mode: {mode}")
            for row in report["quarantined"]:
                print(f"  → 隔离 · quarantine: {row.get('src', '')}  ({row.get('reason', '')})")
            for row in report["purged"]:
                print(f"  ✕ 删除 · purged: {row.get('path', '')}")
            for row in report["kept_deferred"]:
                print(f"  ⏳ 保留 · kept (deferred): {row.get('path', '')}  到期 {row.get('expires_at', '?')}")
            if not (report["quarantined"] or report["purged"]):
                print("✅ 没有过期文件 · nothing expired")
            return 0
        print("Error: 缺少二级动作（check | sweep）· missing scratch action", file=sys.stderr)
        return 2

    if area == "knowledge":
        action = (getattr(args, "knowledge_action", None) or "").strip()
        try:
            if action == "promote":
                result = lifecycle.promote(
                    args.source,
                    to=getattr(args, "to", ""),
                    project_id=getattr(args, "project", ""),
                    task_id=getattr(args, "task_id", ""),
                    agent=getattr(args, "agent", "") or agent,
                    base=base,
                )
                if result["duplicate"]:
                    print(
                        f"♻️ 知识库已有同内容文件，重复副本已清理 · duplicate removed: "
                        f"{result['src']}（保留 {result['dst']}）"
                    )
                else:
                    print(
                        f"✅ 已提升 · promoted: {result['src']} → {result['dst']}"
                        f"  sha256={result['sha256'][:12]}"
                    )
                return 0
            if action == "discard":
                result = lifecycle.discard(
                    args.source,
                    reason=getattr(args, "reason", ""),
                    agent=getattr(args, "agent", "") or agent,
                    base=base,
                )
                print(f"🗑️ 已进隔离区 · discarded: {result['src']} → {result['dst']}")
                return 0
            if action == "defer":
                result = lifecycle.defer(
                    args.source,
                    expires_at=args.expires_at,
                    reason=args.reason,
                    agent=getattr(args, "agent", "") or agent,
                    base=base,
                )
                print(
                    f"⏳ 已延后 · deferred: {result['path']} 到期 {result['expires_at']}"
                    f"（{result['reason']}）"
                )
                return 0
            if action == "duplicates":
                report = lifecycle.duplicates(
                    clean=bool(getattr(args, "clean", False)),
                    project_id=getattr(args, "project", ""),
                    base=base,
                )
                print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
                if report["needs_review"]:
                    print(
                        "⚠️ 疑似改过的副本需人工复核（已进隔离区，未删除）· "
                        f"edited copies need review: {', '.join(report['needs_review'])}"
                    )
                return 0
        except (layout.WorkspaceError, lifecycle.LifecycleError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(
            "Error: 缺少二级动作（promote | discard | defer | duplicates）· "
            "missing knowledge action",
            file=sys.stderr,
        )
        return 2

    print("Error: 缺少工作区动作（scratch | knowledge）· missing workspace action", file=sys.stderr)
    return 2


def _handle_automation(args) -> int:
    """``automation`` 子命令 —— 事件自动化的**唯一**人手入口（0.7.0 · #432 M2）。

    配置面（list / show / create / update / enable / disable / delete）与执行面
    （dry-run / run / run-once / status）共用同一入口。配置写路径一律走
    :mod:`shepherd.flow.commands`（与 API 同一套授权、校验、审计与幂等），CLI 不自
    己写表。

    ``--db <path>`` 是**统一选项**（所有子命令都认）：项目解析、读面、配置写
    （``path=``）与 runner 全部走同一个库 —— 不会出现「读 A 库、写默认库」的错位。

    退出码 · Exit codes:
      0 成功 / 1 未找到、权限不足或执行失败 / 2 参数非法（**未落库**）
    """
    from .flow import _sqlite_guard as guard
    from .flow import automation_config as config_mod
    from .flow import automation_runner as runner_mod
    from .flow import commands as flow_commands
    from .flow import subjects as flow_subjects

    action = getattr(args, "automation_action", None)
    if not action:
        print(
            "Error: 缺少自动化动作（list | show | create | update | enable | disable | "
            "delete | dry-run | run | run-once | status）",
            file=sys.stderr,
        )
        return 2

    db = (getattr(args, "db", None) or "").strip() or None

    def _open_conn():
        """打开 ``--db``（缺省按部署解析）指向的 flow.db；不可用 ⇒ ``None``（已打印错误）。"""
        conn = guard.connect_existing(db or guard.flow_db_path())
        if conn is None:
            print("Error: flow.db 不可用 · flow.db not available", file=sys.stderr)
        return conn

    def _resolve_project_id(conn, ref: str) -> str | None:
        """在**同一个连接**上按 id / project_key / name 解析项目（唯一解析点；
        ``--db`` 口径一致，不回落默认库）."""
        from .flow import projects as project_mod

        found = project_mod.resolve_project_ref(ref, conn=conn).project
        return found.id if found is not None else None

    def _emit(payload: dict, text: str) -> int:
        if getattr(args, "as_json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            print(text)
        return 0

    def _fail(result) -> int:
        payload = result.data if isinstance(result.data, dict) else {}
        detail = str(payload.get("message") or payload.get("reason") or "")
        reason = str(payload.get("reason") or "")
        extra = f" (reason={reason})" if reason and reason != detail else ""
        print(f"Error: [{result.code or 'unknown'}] {detail}{extra}", file=sys.stderr)
        return 2 if result.http_status in (400, 415, 422) else 1

    # ── runner 可观测 / 单轮 ──────────────────────────────────────────────

    if action == "status":
        conn = guard.connect_existing(db or guard.flow_db_path())
        if conn is None:
            print("Error: flow.db 不可用 · flow.db not available", file=sys.stderr)
            return 1
        try:
            state = runner_mod.runner_state(conn)
            now = guard.now_ms()
            holder = runner_mod.lease_holder(conn, now_ms=now)
            counts: dict[str, int] = {}
            try:
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM automation_runs GROUP BY status"
                ).fetchall():
                    counts[str(row["status"])] = int(row["n"] or 0)
            except Exception:  # noqa: BLE001 - 缺表（067 未装）⇒ 0
                counts = {}
            # M4：把 doctor F6 的同一份只读盘点搬进 status —— runner 配置
            # （embedded / standalone 写错会被静默按 embedded 跑）、规则问题、
            # 游标落后 / 租约过期 / 自动停用 / 限流都能一眼看见。
            from .config_loader import load_profile_config
            from .flow import automation_doctor as doctor_mod

            profile = (os.environ.get("SHEPHERD_PROFILE") or "default").strip() or "default"
            profile_config = None
            try:
                profile_config = load_profile_config(profile, None)
            except Exception:  # noqa: BLE001 - 无 profile.yaml ⇒ 不猜配置，只盘库
                profile_config = None
            inventory = doctor_mod.automation_inventory(
                str(db or guard.flow_db_path() or ""), now_ms=now, config=profile_config
            )
            payload = {
                "runner": state,
                "lease_holder": holder,
                "runs": counts,
                "checked_at_ms": now,
                "config": inventory.get("config") or {},
                "inventory": {
                    "state": inventory.get("state"),
                    "problems": list(inventory.get("problems") or []),
                    "counts": dict(inventory.get("counts") or {}),
                },
            }
            cfg_view = payload["config"]
            cfg_mode = (
                f"{cfg_view.get('mode', '-')} / enabled={'yes' if cfg_view.get('enabled') else 'no'}"
                if cfg_view.get("present")
                else "—（配置未读取 / no config loaded）"
            )
            inv_counts = payload["inventory"]["counts"]
            text_lines = [
                "自动化 runner 状态 · automation runner status",
                f"  游标 · cursor          {state['last_event_id']}",
                f"  最近 tick · last_tick  {state['last_tick_at_ms']}",
                f"  最近错误 · last_error  {state['last_error'] or '—'}",
                f"  租约持有者 · lease     {holder or '—（空闲 ./ idle）'}",
                f"  run 计数 · runs        成功 {counts.get('succeeded', 0)} / "
                f"失败 {counts.get('failed', 0)}",
                f"  规则 · rules           共 {inv_counts.get('rules', 0)} / "
                f"启用 {inv_counts.get('enabled_rules', 0)} / "
                f"自动停用 {inv_counts.get('auto_disabled_rules', 0)}",
                f"  游标落后 · lag         {inv_counts.get('cursor_lag', 0)} event(s)",
                f"  运行模式 · mode        {cfg_mode}",
                f"  体检 · inventory       {payload['inventory']['state']}",
            ]
            for problem in payload["inventory"]["problems"]:
                text_lines.append(f"    - {problem}")
            return _emit(payload, "\n".join(text_lines))
        finally:
            guard.close_quietly(conn)

    if action == "run-once":
        runner = runner_mod.AutomationRunner(db_path=db or guard.flow_db_path())
        try:
            stats = runner.run_once(max_events=getattr(args, "max_events", None))
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001 - CLI 边界：打印错误而不是堆栈
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if stats.get("acquired") is False:
            print(
                f"skipped: 租约被占用（holder={stats.get('holder') or '-'}）"
                " · lease held by another runner"
            )
            return 0
        text = (
            f"run-once cursor {stats.get('cursor_before')} -> {stats.get('cursor_after')} "
            f"events={stats.get('processed_events', 0)} "
            f"skipped={stats.get('skipped_events', 0)} "
            f"succeeded={stats.get('runs_succeeded', 0)} failed={stats.get('runs_failed', 0)}"
        )
        return _emit(stats, text)

    if action == "run":
        settings = runner_mod.RunnerSettings()
        interval = getattr(args, "poll_interval", None)
        if interval is not None:
            if interval <= 0:
                print("Error: --poll-interval 必须 > 0", file=sys.stderr)
                return 2
            settings = runner_mod.RunnerSettings(poll_interval=float(interval))
        runner = runner_mod.AutomationRunner(
            db_path=db or guard.flow_db_path(), settings=settings
        )
        print(
            f"automation runner 启动 · starting — owner={runner.owner} "
            f"poll_interval={settings.poll_interval}s db={runner.db_path}",
            flush=True,
        )
        try:
            runner.run_forever()
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:  # pragma: no cover - 交互式中断
            print("automation runner 已停止 · stopped", flush=True)
        return 0

    # ── 只读预览（dry-run）────────────────────────────────────────────────

    if action == "dry-run":
        conn = _open_conn()
        if conn is None:
            return 1
        try:
            project_id = _resolve_project_id(conn, args.project)
            if project_id is None:
                print(f"Error: project not found: {args.project}", file=sys.stderr)
                return 1
            try:
                result = runner_mod.dry_run_rule(
                    conn,
                    project_id=project_id,
                    rule_id=args.rule_id,
                    event_id=getattr(args, "event_id", None),
                    limit=int(getattr(args, "limit", 20) or 20),
                )
            except LookupError:
                print(
                    f"Error: automation_rule_not_found: {args.rule_id}", file=sys.stderr
                )
                return 1
        finally:
            guard.close_quietly(conn)
        lines = [
            f"dry-run rule={result['rule_id']} name={result['rule_name']} "
            f"revision={result['rule_revision']} enabled={result['rule_enabled']}",
            f"  evaluated_events={result['evaluated_events']} "
            f"would_run={sum(1 for m in result['matched'] if m['would_run'])}",
        ]
        for item in result["matched"]:
            head = (
                f"  event#{item['event_id']} {item['event_action']} "
                f"trigger={'yes' if item['trigger_matched'] else 'no'} "
                f"condition={'true' if item['condition_result'] else 'false'} "
                f"would_run={'yes' if item['would_run'] else 'no'}"
            )
            if item.get("skip_reason"):
                head += f" skip={item['skip_reason']}"
            lines.append(head)
            for plan in item.get("actions") or []:
                lines.append(
                    f"      [{plan.get('index')}] {plan.get('type')} "
                    f"executable={'yes' if plan.get('executable') else 'no'}"
                    + (f" reason={plan.get('reason')}" if plan.get("reason") else "")
                )
        return _emit(result, "\n".join(lines))

    # ── 配置面（走命令层）──────────────────────────────────────────────────

    _proj_conn = _open_conn()
    if _proj_conn is None:
        return 1
    try:
        project_id = _resolve_project_id(_proj_conn, args.project)
    finally:
        guard.close_quietly(_proj_conn)
    if project_id is None:
        print(f"Error: project not found: {args.project}", file=sys.stderr)
        return 1

    if action == "list":
        conn = _open_conn()
        if conn is None:
            return 1
        try:
            data = config_mod.list_rules(conn, project_id)
        finally:
            guard.close_quietly(conn)
        items = list(data.get("items") or [])
        lines = [f"automation rules project={project_id} count={len(items)}"]
        for rule in items:
            lines.append(
                f"  {rule.get('id')} enabled={'yes' if rule.get('enabled') else 'no'} "
                f"rev={rule.get('revision')} name={rule.get('name')}"
            )
        return _emit(data, "\n".join(lines))

    if action == "show":
        conn = _open_conn()
        if conn is None:
            return 1
        try:
            rule = config_mod.get_rule(conn, project_id, args.rule_id)
        finally:
            guard.close_quietly(conn)
        if rule is None:
            print(f"Error: automation_rule_not_found: {args.rule_id}", file=sys.stderr)
            return 1
        text = "\n".join(
            [
                f"rule {rule.get('id')} name={rule.get('name')} "
                f"enabled={rule.get('enabled')} rev={rule.get('revision')}",
                f"  start_after_event_id={rule.get('start_after_event_id')}",
                f"  trigger={json.dumps(rule.get('trigger'), ensure_ascii=False)}",
                f"  condition={json.dumps(rule.get('condition'), ensure_ascii=False)}",
                f"  actions={json.dumps(rule.get('actions'), ensure_ascii=False)}",
                f"  disabled_reason={rule.get('disabled_reason') or '—'} "
                f"consecutive_failures={rule.get('consecutive_failures')}",
            ]
        )
        return _emit(rule, text)

    actor = (getattr(args, "actor", None) or "").strip()
    if not actor:
        conn = _open_conn()
        if conn is None:
            return 1
        try:
            actor = _sole_owner_uid_on(conn, project_id)
        finally:
            guard.close_quietly(conn)
    if not actor:
        print(
            "Error: 需要 --as <uid>（项目里有多个或没有 owner 时无法自动判断操作者）"
            " · pass --as <uid>",
            file=sys.stderr,
        )
        return 2
    credential = flow_subjects.Credential(uid=actor)

    if action == "create":
        try:
            trigger = _load_json_arg(args.trigger)
            condition = _load_json_arg(getattr(args, "condition", None) or "{}")
            actions = _load_json_arg(args.actions)
        except Exception as exc:  # noqa: BLE001 - 参数解析失败即 2
            print(f"Error: JSON 参数无法解析 · bad JSON argument: {exc}", file=sys.stderr)
            return 2
        payload = {
            "name": args.name,
            "description": getattr(args, "description", "") or "",
            "enabled": not bool(getattr(args, "disabled", False)),
            "trigger": trigger,
            "condition": condition if condition is not None else {},
            "actions": actions,
        }
        result = flow_commands.create_automation_rule(
            credential,
            project_id=project_id,
            payload=payload,
            expected_revision=0,
            idempotency_key=f"cli:{uuid.uuid4().hex}",
            path=db,
        )
        if not result.ok:
            return _fail(result)
        data = dict(result.data or {})
        return _emit(
            data,
            f"created rule={data.get('rule', {}).get('id')} "
            f"revision={data.get('revision')} changed={data.get('changed')}",
        )

    if action in ("update", "enable", "disable"):
        conn = _open_conn()
        if conn is None:
            return 1
        try:
            current = config_mod.get_rule(conn, project_id, args.rule_id)
        finally:
            guard.close_quietly(conn)
        if current is None:
            print(f"Error: automation_rule_not_found: {args.rule_id}", file=sys.stderr)
            return 1
        expected = getattr(args, "if_match", None)
        if expected is None:
            expected = int(current.get("revision") or 0)
        if action == "update":
            patch: dict[str, Any] = {}
            for field_name in ("name", "description"):
                value = getattr(args, field_name, None)
                if value is not None:
                    patch[field_name] = value
            for field_name in ("trigger", "condition", "actions"):
                raw = getattr(args, field_name, None)
                if raw is not None:
                    try:
                        patch[field_name] = _load_json_arg(raw)
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"Error: JSON 参数无法解析 · bad JSON argument: {exc}",
                            file=sys.stderr,
                        )
                        return 2
            if not patch:
                print("Error: 没有任何要改的字段 · nothing to update", file=sys.stderr)
                return 2
            result = flow_commands.update_automation_rule(
                credential,
                project_id=project_id,
                rule_id=args.rule_id,
                payload=patch,
                expected_revision=expected,
                idempotency_key=f"cli:{uuid.uuid4().hex}",
                path=db,
            )
        else:
            result = flow_commands.update_automation_rule(
                credential,
                project_id=project_id,
                rule_id=args.rule_id,
                payload={"enabled": action == "enable"},
                expected_revision=expected,
                idempotency_key=f"cli:{uuid.uuid4().hex}",
                path=db,
            )
        if not result.ok:
            return _fail(result)
        data = dict(result.data or {})
        return _emit(
            data,
            f"{action} rule={data.get('rule', {}).get('id') or args.rule_id} "
            f"revision={data.get('revision')} changed={data.get('changed')}",
        )

    if action == "delete":
        conn = _open_conn()
        if conn is None:
            return 1
        try:
            current = config_mod.get_rule(conn, project_id, args.rule_id)
        finally:
            guard.close_quietly(conn)
        if current is None:
            print(f"Error: automation_rule_not_found: {args.rule_id}", file=sys.stderr)
            return 1
        result = flow_commands.delete_automation_rule(
            credential,
            project_id=project_id,
            rule_id=args.rule_id,
            expected_revision=int(current.get("revision") or 0),
            idempotency_key=f"cli:{uuid.uuid4().hex}",
            path=db,
        )
        if not result.ok:
            return _fail(result)
        data = dict(result.data or {})
        return _emit(
            data,
            f"deleted rule={data.get('rule_id')} revision={data.get('revision')} "
            f"deleted_at_ms={data.get('deleted_at_ms')}",
        )

    print(f"Error: 未知自动化动作 · unknown automation action: {action}", file=sys.stderr)
    return 2


def _sole_owner_uid_on(conn, project_id: str) -> str:
    """同一个库里的唯一 owner uid（0 个或多个 ⇒ 空串，不猜谁在操作）。"""
    from .flow import authz as authz_mod

    try:
        members = authz_mod.list_members(project_id, conn=conn)
    except Exception:  # noqa: BLE001 - 读不到成员 ⇒ 当作没有唯一 owner
        return ""
    owners = [m["uid"] for m in members if m.get("role") == "owner"]
    return owners[0] if len(owners) == 1 else ""


def _handle_workflow(args) -> int:
    """``workflow`` 子命令 —— 0.8.2 · #511：``policy clone`` / ``policy rebind-issues``。

    设计 · Design: docs/design/workflow-policy-clone-rebind.md §3.7 / §4.9。
    写路径走 :mod:`shepherd.flow.commands`（与 API 同一套授权 / 校验 / 审计 / 幂等）。

    退出码 · Exit codes:
      0 成功 / 1 命令失败（权限不足、key 冲突、源不存在…）/ 2 参数非法（未落库）
    """
    action = getattr(args, "workflow_action", None)
    policy_action = getattr(args, "policy_action", None)
    if action != "policy":
        print(
            "Error: 缺少工作流动作（policy clone | policy rebind-issues）",
            file=sys.stderr,
        )
        return 2
    if policy_action == "clone":
        return _handle_workflow_policy_clone(args)
    if policy_action == "rebind-issues":
        return _handle_workflow_policy_rebind_issues(args)
    print(
        "Error: 缺少工作流动作（policy clone | policy rebind-issues）",
        file=sys.stderr,
    )
    return 2


def _handle_workflow_policy_clone(args) -> int:
    """``workflow policy clone`` —— 0.8.2 · #511 M1（源策略在位置参数上）。"""
    from .flow import commands as flow_commands
    from .flow import subjects as flow_subjects

    actor = (getattr(args, "actor", None) or "").strip()
    if not actor:
        print(
            "Error: 需要 --as <uid>（全局策略写没有项目上下文可猜操作者） · pass --as <uid>",
            file=sys.stderr,
        )
        return 2
    credential = flow_subjects.Credential(uid=actor)
    db = (getattr(args, "db", None) or "").strip() or None
    result = flow_commands.clone_workflow_policy(
        credential,
        source_policy_key=str(getattr(args, "source_key", "") or ""),
        policy_key=str(getattr(args, "policy_key", "") or ""),
        name=str(getattr(args, "name", "") or ""),
        reason=str(getattr(args, "reason", "") or ""),
        expected_revision=0,
        idempotency_key=f"cli:{uuid.uuid4().hex}",
        path=db,
    )
    if not result.ok:
        payload = result.data if isinstance(result.data, dict) else {}
        detail = str(payload.get("message") or payload.get("reason") or "")
        reason = str(payload.get("reason") or "")
        extra = f" (reason={reason})" if reason and reason != detail else ""
        print(f"Error: [{result.code or 'unknown'}] {detail}{extra}", file=sys.stderr)
        return 1
    data = dict(result.data or {})
    if getattr(args, "as_json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0
    policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
    print(
        f"cloned policy {policy.get('policy_key')} from {data.get('cloned_from')} "
        f"(source rev={data.get('cloned_from_revision')}) → rev={data.get('revision')}"
    )
    return 0


def _handle_workflow_policy_rebind_issues(args) -> int:
    """``workflow policy rebind-issues`` —— 0.8.2 · #511 M2（目标策略在位置参数上）。

    设计 · Design: docs/design/workflow-policy-clone-rebind.md §4.9。

    退出码 · Exit codes:
      0 成功（含 ``--dry-run``）/ 1 命令失败（权限不足、策略不存在、版本冲突…）/
      2 参数非法（选择器混用、缺项、``--if-match`` 非整数 · 未落库）
    """
    from .flow import _sqlite_guard as guard
    from .flow import commands as flow_commands
    from .flow import subjects as flow_subjects

    db = (getattr(args, "db", None) or "").strip() or None
    target = str(getattr(args, "target_key", "") or "").strip()
    if not target:
        print("Error: 目标策略 key 必填 · target policy key is required", file=sys.stderr)
        return 2

    issue_ids = [
        item.strip()
        for item in (getattr(args, "issue_ids", None) or [])
        if str(item).strip()
    ]
    project_ref = str(getattr(args, "project_ref", None) or "").strip()
    from_key = str(getattr(args, "from_policy_key", None) or "").strip()
    statuses_raw = getattr(args, "statuses", None)
    issue_type = str(getattr(args, "issue_type", None) or "").strip()
    business_line = str(getattr(args, "business_line_key", None) or "").strip()
    filters_given = statuses_raw is not None or bool(issue_type) or bool(business_line)

    if issue_ids and project_ref:
        print(
            "Error: --project 与 --issue-id 不能同时给出（选择器二选一） · "
            "selectors are exclusive",
            file=sys.stderr,
        )
        return 2
    if not issue_ids and not project_ref:
        print(
            "Error: 需要 --project <ref> --from-policy <key>，或 --issue-id <id>（可重复）",
            file=sys.stderr,
        )
        return 2
    if issue_ids and filters_given:
        print(
            "Error: --issue-id 模式不接受 --status / --issue-type / --business-line",
            file=sys.stderr,
        )
        return 2
    if project_ref and not from_key:
        print("Error: 过滤模式需要 --from-policy <key>", file=sys.stderr)
        return 2

    statuses: list[str] | None = None
    if statuses_raw is not None:
        statuses = [item.strip() for item in str(statuses_raw).split(",") if item.strip()]
        if not statuses:
            print("Error: --status 不能为空（逗号分隔的状态 key）", file=sys.stderr)
            return 2

    expected_revision: int | None = None
    if_match_raw = getattr(args, "if_match", None)
    if if_match_raw is not None and str(if_match_raw).strip() != "":
        text = str(if_match_raw).strip()
        if not text.isdigit():
            print("Error: --if-match 必须是目标策略 revision 整数", file=sys.stderr)
            return 2
        expected_revision = int(text)

    def _fail(result) -> int:
        payload = result.data if isinstance(result.data, dict) else {}
        detail = str(payload.get("message") or payload.get("reason") or "")
        reason = str(payload.get("reason") or "")
        extra = f" (reason={reason})" if reason and reason != detail else ""
        print(f"Error: [{result.code or 'unknown'}] {detail}{extra}", file=sys.stderr)
        return 2 if result.http_status in (400, 415, 422) else 1

    actor = (getattr(args, "actor", None) or "").strip()
    project_id = ""
    if project_ref:
        conn = guard.connect_existing(db or guard.flow_db_path())
        if conn is None:
            print("Error: flow.db 不可用 · flow.db not available", file=sys.stderr)
            return 1
        try:
            from .flow import projects as project_mod

            found = project_mod.resolve_project_ref(project_ref, conn=conn).project
            if found is None:
                print(f"Error: 项目不存在：{project_ref}", file=sys.stderr)
                return 1
            project_id = found.id
            if not actor:
                actor = _sole_owner_uid_on(conn, project_id)
        finally:
            guard.close_quietly(conn)
        if not actor:
            print(
                "Error: 项目里没有唯一 owner，请显式给 --as <uid>",
                file=sys.stderr,
            )
            return 2
    elif not actor:
        print(
            "Error: 显式 --issue-id 模式必填 --as <uid>（跨项目没有唯一可猜的操作者）",
            file=sys.stderr,
        )
        return 2

    result = flow_commands.rebind_issue_policies(
        flow_subjects.Credential(uid=actor),
        policy_key=target,
        issue_ids=issue_ids if issue_ids else None,
        project_id=project_id,
        from_policy_key=from_key,
        statuses=statuses,
        issue_type=issue_type,
        business_line_key=business_line,
        reason=str(getattr(args, "reason", "") or ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        expected_revision=expected_revision,
        idempotency_key=f"cli:{uuid.uuid4().hex}",
        path=db,
    )
    if not result.ok:
        return _fail(result)
    data = dict(result.data or {})
    if getattr(args, "as_json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0
    counts = data.get("skipped_counts") or {}
    skip_text = ", ".join(f"{key} {value}" for key, value in counts.items())
    skipped_total = sum(int(value or 0) for value in counts.values())
    skipped_tail = f"skipped {skipped_total}" + (f" ({skip_text})" if skip_text else "")
    if data.get("dry_run"):
        print(
            f"dry-run: matched {data.get('matched')}, planned {data.get('planned')} → "
            f"{data.get('policy_key')} (policy rev {data.get('policy_revision')}); "
            f"{skipped_tail}"
        )
        for item in (data.get("items") or [])[:10]:
            print(
                f"  {item.get('issue_id')} {item.get('status')} "
                f"{item.get('from_policy_key')} → {item.get('to_policy_key')}"
            )
    else:
        print(
            f"rebound {data.get('applied')} issues → {data.get('policy_key')} "
            f"(policy rev {data.get('policy_revision')}); {skipped_tail}"
        )
    return 0


def _handle_identity(args) -> int:
    """``identity`` 子命令 · Identity attributes / app scopes（#442 · M6）。

    两个入口都是**进程内管理员入口**（§9.3.4）：操作者证明复用
    ``profile_cli.operator.resolve_operator`` + ``owner_claim._require_proven_admin``
    （``kind=admin`` ∧ ``proven`` ∧ ``role=platform-admin``）；无 ``--by``。
    """
    action = getattr(args, "identity_action", None)
    if action == "attribute":
        if getattr(args, "identity_attribute_action", None) == "set":
            return _handle_identity_attribute_set(args)
        print("Error: missing identity action (attribute set)", file=sys.stderr)
        return 2
    if action == "app-scope":
        if getattr(args, "identity_app_scope_action", None) == "set":
            return _handle_identity_app_scope_set(args)
        print("Error: missing identity action (app-scope set)", file=sys.stderr)
        return 2
    if action == "link":
        return _handle_identity_link(args)
    if action == "links":
        return _handle_identity_links(args)
    if action == "unlink":
        return _handle_identity_unlink(args)
    if action == "repair-approval-ownership":
        return _handle_identity_repair_approval_ownership(args)
    print(
        "Error: missing identity action (attribute|app-scope|link|links|unlink|repair-approval-ownership)",
        file=sys.stderr,
    )
    return 2


def _identity_operator_and_credential():
    """resolve_operator + 证明 + profile→uid 映射 ⇒ ``(operator, credential, conn)`` 或 ``(None, exit_code)``。

    没有 ``--by``：操作者 uid 只能由 ``subjects.resolve_identity(operator.profile)`` 解析；
    不确定 ⇒ fail closed（``operator_identity_unresolved``，退出码 3）。
    """
    from .flow import owner_claim as claim_mod
    from .flow import subjects
    from .flow import db as flow_db
    from .flow import _sqlite_guard as guard
    from .paths import get_shepherd_home
    from .profile_cli.operator import resolve_operator

    operator = resolve_operator(get_shepherd_home())
    try:
        claim_mod._require_proven_admin(operator)
    except claim_mod.OwnerClaimError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return None, int(exc.exit_code)

    conn = flow_db._connect()
    try:
        resolution = subjects.resolve_identity(operator.profile, conn=conn)
        if not resolution.ok or not resolution.uid:
            print(
                "Error: [operator_identity_unresolved] 操作者身份映射不确定（fail closed）："
                f"profile={operator.profile!r} status={resolution.status} "
                f"via={resolution.via} {resolution.detail}".rstrip(),
                file=sys.stderr,
            )
            guard.close_quietly(conn)
            return None, 3
        account = subjects.resolve_account(resolution.uid, conn=conn)
        if account is None or not account.status_known:
            print(
                "Error: [operator_identity_unresolved] 操作者身份映射不确定（fail closed）："
                f"profile={operator.profile!r} → uid={resolution.uid} 查不到账号状态",
                file=sys.stderr,
            )
            guard.close_quietly(conn)
            return None, 3
    except Exception:
        guard.close_quietly(conn)
        raise
    credential = subjects.Credential(uid=resolution.uid)
    return (operator, credential, conn), 0


def _identity_operator_payload(operator) -> dict:
    """写进 override / app-scope 审计事件的 operator 证明字段（§9.6）。"""
    return {
        "operator_profile": operator.profile,
        "operator_unit": operator.unit,
        "operator_proven": bool(operator.proven),
        "operator_proof": operator.detail,
    }


def _handle_identity_attribute_set(args) -> int:
    """``shepherd identity attribute set`` —— 管理员 override 入口（§9.3.4）。

    恒 ``override=True``；``--reason`` 必填（缺 ⇒ ``reason_required``）；值 / 清除
    二选一；仍走字段活跃性、类型约束与 ``--expected-revision``。
    """
    import json
    import uuid

    from .flow import commands as flow_commands
    from .flow import _sqlite_guard as guard

    reason = (getattr(args, "reason", "") or "").strip()
    if not reason:
        print(
            f"Error: [{flow_commands.CODE_REASON_REQUIRED}] --reason 必填（会写进审计事件）",
            file=sys.stderr,
        )
        return 2
    has_value = getattr(args, "value", None) is not None
    clear = bool(getattr(args, "clear", False))
    if has_value == clear:
        print("Error: [invalid_argument] --value 与 --clear 必须二选一", file=sys.stderr)
        return 2
    if clear:
        value = None
    else:
        try:
            value = json.loads(args.value)
        except (TypeError, ValueError):
            print(f"Error: [invalid_argument] --value 不是合法 JSON：{args.value!r}", file=sys.stderr)
            return 2

    resolved, code = _identity_operator_and_credential()
    if resolved is None:
        return code
    operator, credential, conn = resolved
    key = (args.field_key or "").strip()
    expected = (
        {key: int(args.expected_revision)}
        if getattr(args, "expected_revision", None) is not None
        else None
    )
    try:
        result = flow_commands.set_identity_attributes(
            credential,
            uid=(args.uid or "").strip(),
            attributes={key: value},
            expected_revisions=expected,
            override=True,
            reason=reason,
            request_id=f"cli:{uuid.uuid4()}",
            idempotency_key="",
            operator=_identity_operator_payload(operator),
            conn=conn,
        )
    finally:
        guard.close_quietly(conn)
    if not result.ok:
        print(
            f"Error: [{result.code}] {result.data.get('message', result.code)}",
            file=sys.stderr,
        )
        return 2 if int(result.http_status or 0) < 500 else 1
    entry = (result.data.get("attributes") or {}).get(key) or {}
    print(
        f"ok uid={(args.uid or '').strip()} key={key} override=true"
        f" changed={'true' if result.data.get('changed') else 'false'}"
        f" revision={entry.get('revision', 0)}"
    )
    return 0


def _handle_identity_app_scope_set(args) -> int:
    """``shepherd identity app-scope set`` —— 写 ``app_profiles.scopes`` + 审计事件（§9.3.3）。"""
    import uuid

    from .flow import commands as flow_commands
    from .flow import _sqlite_guard as guard

    resolved, code = _identity_operator_and_credential()
    if resolved is None:
        return code
    operator, credential, conn = resolved
    try:
        result = flow_commands.set_identity_app_scopes(
            credential,
            uid=(args.uid or "").strip(),
            scopes=(args.scopes or ""),
            operator=_identity_operator_payload(operator),
            request_id=f"cli:{uuid.uuid4()}",
            conn=conn,
        )
    finally:
        guard.close_quietly(conn)
    if not result.ok:
        print(
            f"Error: [{result.code}] {result.data.get('message', result.code)}",
            file=sys.stderr,
        )
        return 2 if int(result.http_status or 0) < 500 else 1
    print(
        f"ok uid={result.data.get('uid', '')} scopes={','.join(result.data.get('scopes') or [])}"
        f" before={','.join(result.data.get('before') or [])}"
    )
    return 0


# ── 0.8.0 · #405 M3 · 显式身份链接 CLI（唯一入口：进程内已证明的 platform-admin）──────


def _identity_link_operator():
    """证明操作者 = 已证明的 platform-admin，并映射到规范 uid（§4.3）。

    与 :func:`_identity_operator_and_credential` 同一条证明链
    （``profile_cli.operator.resolve_operator`` + ``owner_claim._require_proven_admin``），
    但**失败一律退出码 3**（§4.4：证明不出 3 —— 含 ``platform_admin_required`` 与
    ``operator_identity_unresolved``）。没有 ``--by``：操作者只来自证明结果。

    返回 ``(payload, 0)`` 或 ``(None, 3)``；payload 字段：
    ``operator_uid``（规范 uid）/ ``operator_profile`` / ``operator_proven`` / ``operator_proof``。
    """
    from . import identity_store as id_store
    from .flow import owner_claim as claim_mod
    from .flow import subjects
    from .paths import get_shepherd_home
    from .profile_cli.operator import resolve_operator

    operator = resolve_operator(get_shepherd_home())
    try:
        claim_mod._require_proven_admin(operator)
    except claim_mod.OwnerClaimError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return None, id_store.EXIT_LINK_IDENTITY_UNKNOWN

    try:
        resolution = subjects.resolve_identity(operator.profile)
    except Exception as exc:  # noqa: BLE001 - 解析失败一律按「证明不出」fail closed
        print(
            f"Error: [{id_store.CODE_LINK_OPERATOR_UNRESOLVED}] 操作者身份映射失败（fail closed）："
            f"profile={operator.profile!r} {exc}".rstrip(),
            file=sys.stderr,
        )
        return None, id_store.EXIT_LINK_IDENTITY_UNKNOWN
    if not resolution.ok or not resolution.uid:
        print(
            f"Error: [{id_store.CODE_LINK_OPERATOR_UNRESOLVED}] 操作者身份映射不确定（fail closed）："
            f"profile={operator.profile!r} status={resolution.status} via={resolution.via} "
            f"{resolution.detail}".rstrip(),
            file=sys.stderr,
        )
        return None, id_store.EXIT_LINK_IDENTITY_UNKNOWN

    # 规范 uid：操作者自己若是 active 链接的 alias 则跟到 canonical（§4.6 actor_uid）
    lookup = id_store.canonical_human_uid(resolution.uid)
    if lookup.outcome not in ("self", "linked") or not lookup.uid:
        print(
            f"Error: [{id_store.CODE_LINK_OPERATOR_UNRESOLVED}] 操作者规范 uid 不可用（fail closed）："
            f"profile={operator.profile!r} uid={resolution.uid} "
            f"outcome={lookup.outcome} {lookup.detail}".rstrip(),
            file=sys.stderr,
        )
        return None, id_store.EXIT_LINK_IDENTITY_UNKNOWN
    return (
        {
            "operator_uid": lookup.uid,
            "operator_profile": operator.profile,
            "operator_proven": bool(operator.proven),
            "operator_proof": operator.detail,
        },
        id_store.EXIT_LINK_OK,
    )


def _identity_link_affected(alias_uid: str, external_ids: list) -> dict:
    """dry-run 预览的「受影响的归属计数」（§4.4 ``affected``；只读）。

    - ``projects_created_by``：``projects.created_by = alias``
    - ``owner_rows``：alias 的 active ``owner`` 成员行（``revoked_at_ms IS NULL``）
    - ``approval_rows``：``decided_by_uid = alias`` 或 ``decided_by`` 命中 alias 绑定的
      external_id（含 ``human:<external_id>`` 旧拼法）的审批行
    """
    import os

    from .flow import _sqlite_guard as guard
    from .flow import db as flow_db

    counts = {"projects_created_by": 0, "owner_rows": 0, "approval_rows": 0}
    path = str(getattr(flow_db, "DB_PATH", "") or "")
    if path and not os.path.exists(path):
        return counts
    conn = flow_db._connect()
    try:
        if guard.has_table(conn, "projects"):
            row = conn.execute(
                "SELECT COUNT(*) FROM projects WHERE created_by = ?", (alias_uid,)
            ).fetchone()
            counts["projects_created_by"] = int(row[0] or 0)
        if guard.has_table(conn, "project_members"):
            row = conn.execute(
                "SELECT COUNT(*) FROM project_members"
                " WHERE uid = ? AND role = 'owner' AND revoked_at_ms IS NULL",
                (alias_uid,),
            ).fetchone()
            counts["owner_rows"] = int(row[0] or 0)
        if guard.has_table(conn, "approval_requests"):
            columns = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(approval_requests)")
            }
            keys: list[str] = [alias_uid, ""]
            for ext in external_ids:
                text = str(ext or "")
                if not text:
                    continue
                keys.append(text)
                keys.append(f"human:{text}")
            marks = ",".join("?" for _ in keys)
            clauses = [f"decided_by IN ({marks})"]
            params: list[str] = list(keys)
            if "decided_by_uid" in columns:
                clauses.insert(0, "decided_by_uid = ?")
                params.insert(0, alias_uid)
            row = conn.execute(
                f"SELECT COUNT(*) FROM approval_requests WHERE {' OR '.join(clauses)}",
                tuple(params),
            ).fetchone()
            counts["approval_rows"] = int(row[0] or 0)
    finally:
        guard.close_quietly(conn)
    return counts


def _link_binding_label(binding) -> str:
    return f"{binding.channel}/{binding.claim}/{binding.external_id} (scope={binding.scope})"


def _print_identity_link_outcome(outcome, affected=None) -> None:
    """人读摘要（link / unlink 共用）· Human-readable summary."""
    if outcome.action == "link":
        if outcome.idempotent:
            print(
                f"idempotent: alias={outcome.alias_uid} already linked to"
                f" canonical={outcome.canonical_uid} link_id={outcome.link_id}"
                " (no new row, no new event)"
            )
        elif not outcome.applied:
            print(
                f"dry-run: would link alias={outcome.alias_uid} ->"
                f" canonical={outcome.canonical_uid} would_write=true"
                " (re-run with --apply to write)"
            )
        else:
            print(
                f"ok link_id={outcome.link_id} alias={outcome.alias_uid}"
                f" canonical={outcome.canonical_uid} event_id={outcome.event_id}"
                f" created_at={outcome.created_at}"
            )
        print(
            "  alias_bindings: "
            + ("; ".join(_link_binding_label(b) for b in outcome.alias_bindings) or "none")
        )
        print(
            "  canonical_login_bindings: "
            + (
                "; ".join(_link_binding_label(b) for b in outcome.canonical_login_bindings)
                or "none"
            )
        )
        if affected is not None:
            print(
                "  affected: "
                f"projects_created_by={affected.get('projects_created_by', 0)}"
                f" owner_rows={affected.get('owner_rows', 0)}"
                f" approval_rows={affected.get('approval_rows', 0)}"
            )
        return

    # unlink
    if outcome.idempotent:
        print(f"idempotent: alias={outcome.alias_uid} has no active link (nothing to revoke)")
        return
    if not outcome.applied:
        print(
            f"dry-run: would revoke link_id={outcome.link_id} alias={outcome.alias_uid}"
            f" canonical={outcome.canonical_uid} would_write=true"
            " (re-run with --apply to write)"
        )
        return
    print(
        f"ok revoked link_id={outcome.link_id} alias={outcome.alias_uid}"
        f" canonical={outcome.canonical_uid} event_id={outcome.event_id}"
        f" revoked_at={outcome.link.revoked_at if outcome.link is not None else ''}"
    )


def _handle_identity_link(args) -> int:
    """``shepherd identity link <alias_uid> --to <canonical_uid> --reason … [--apply] [--json]``.

    默认 dry-run（只读预览：跑完全部前置校验 + 双方绑定 + 受影响归属计数）；
    ``--apply`` 才落库，且必须由进程内已证明的 platform-admin 执行（§4.3 / §4.4；无 ``--by``）。
    写 identity.db 的 ``identity_links`` 行 + flow.db 的 ``identity.link_created`` 审计事件
    （事件写不进去 ⇒ 整笔回滚，不留无痕链接）。

    退出码 · Exit codes: 0 成功（含幂等 no-op）／1 内部失败（事件写不进 / 账本不可写）／
    2 参数或前置校验拒绝／3 操作者证明不出。
    """
    import json

    from . import identity_store as id_store
    from .flow import commands as flow_commands

    apply = bool(getattr(args, "apply", False))
    alias_raw = (getattr(args, "alias_uid", "") or "").strip()
    canonical_raw = (getattr(args, "canonical_uid", "") or "").strip()
    reason = (getattr(args, "reason", "") or "").strip()

    operator = None
    if apply:
        operator, code = _identity_link_operator()
        if operator is None:
            return code

    def _audit(link) -> int | None:
        who = operator or {}
        return flow_commands.emit_identity_link_event(
            flow_commands.ACTION_IDENTITY_LINK_CREATED,
            alias_uid=link.alias_uid,
            canonical_uid=link.canonical_uid,
            link_id=link.link_id,
            reason=reason,
            actor_uid=who.get("operator_uid", ""),
            operator_profile=who.get("operator_profile", ""),
            operator_proven=bool(who.get("operator_proven", False)),
            operator_proof=who.get("operator_proof", ""),
        )

    try:
        outcome = id_store.link_identity(
            alias_raw,
            canonical_raw,
            reason=reason,
            created_by=(operator or {}).get("operator_uid", ""),
            operator_profile=(operator or {}).get("operator_profile", ""),
            apply=apply,
            audit=_audit if apply else None,
        )
    except id_store.LinkError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return exc.exit_code

    affected = _identity_link_affected(
        outcome.alias_uid, [b.external_id for b in outcome.alias_bindings]
    )
    if getattr(args, "json", False):
        payload = id_store.outcome_to_dict(outcome)
        payload["affected"] = affected
        print(json.dumps(payload, ensure_ascii=False))
        return id_store.EXIT_LINK_OK
    _print_identity_link_outcome(outcome, affected)
    return id_store.EXIT_LINK_OK


def _handle_identity_links(args) -> int:
    """``shepherd identity links [--all] [--json]`` —— 只读列出链接（默认只看 active）。"""
    import json

    from . import identity_store as id_store

    include_revoked = bool(getattr(args, "include_revoked", False))
    try:
        links = id_store.list_links(include_revoked=include_revoked)
    except id_store.LinkError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return exc.exit_code
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "links": [id_store.link_to_dict(link) for link in links],
                    "count": len(links),
                    "include_revoked": include_revoked,
                },
                ensure_ascii=False,
            )
        )
        return id_store.EXIT_LINK_OK
    if not links:
        suffix = "" if include_revoked else " (active only; use --all for revoked)"
        print(f"no identity links{suffix}")
        return id_store.EXIT_LINK_OK
    for link in links:
        line = (
            f"{link.link_id} {link.status} alias={link.alias_uid}"
            f" canonical={link.canonical_uid} created_at={link.created_at}"
            f" created_by={link.created_by} operator_profile={link.operator_profile}"
            f" reason={link.reason!r}"
        )
        if link.status != "active":
            line += (
                f" revoked_at={link.revoked_at} revoked_by={link.revoked_by}"
                f" revoked_reason={link.revoked_reason!r}"
            )
        print(line)
    return id_store.EXIT_LINK_OK


def _handle_identity_unlink(args) -> int:
    """``shepherd identity unlink <alias_uid> --reason … [--apply] [--json]``.

    默认 dry-run；``--apply`` 需要进程内已证明的 platform-admin（无 ``--by``）。
    幂等：没有 active 链接 ⇒ 成功 no-op（不新行、不新事件，退出码 0）。
    撤销是 ``status='revoked'``（历史行保留）+ ``identity.link_revoked`` 审计事件
    （事件写不进去 ⇒ 整笔回滚）。

    退出码 · Exit codes: 同 ``identity link``（0 / 1 / 2 / 3）。
    """
    import json

    from . import identity_store as id_store
    from .flow import commands as flow_commands

    apply = bool(getattr(args, "apply", False))
    alias_raw = (getattr(args, "alias_uid", "") or "").strip()
    reason = (getattr(args, "reason", "") or "").strip()

    operator = None
    if apply:
        operator, code = _identity_link_operator()
        if operator is None:
            return code

    def _audit(link) -> int | None:
        who = operator or {}
        return flow_commands.emit_identity_link_event(
            flow_commands.ACTION_IDENTITY_LINK_REVOKED,
            alias_uid=link.alias_uid,
            canonical_uid=link.canonical_uid,
            link_id=link.link_id,
            reason=link.revoked_reason or reason,
            actor_uid=who.get("operator_uid", ""),
            operator_profile=who.get("operator_profile", ""),
            operator_proven=bool(who.get("operator_proven", False)),
            operator_proof=who.get("operator_proof", ""),
        )

    try:
        outcome = id_store.unlink_identity(
            alias_raw,
            reason=reason,
            revoked_by=(operator or {}).get("operator_uid", ""),
            operator_profile=(operator or {}).get("operator_profile", ""),
            apply=apply,
            audit=_audit if apply else None,
        )
    except id_store.LinkError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return exc.exit_code
    if getattr(args, "json", False):
        print(json.dumps(id_store.outcome_to_dict(outcome), ensure_ascii=False))
        return id_store.EXIT_LINK_OK
    _print_identity_link_outcome(outcome)
    return id_store.EXIT_LINK_OK


# ── 0.8.0 · #405 M4 · 旧审批归属清点与修复 CLI ─────────────────────────────


def _identity_repair_operator():
    """证明操作者 = 已证明的 platform-admin（§7.3 / §4.3）。

    M4 修复入口与 M3 链接入口共用同一条操作者证明链，实现见
    :func:`_identity_link_operator`（证明失败一律退出码 3，
    ``operator_identity_unresolved``）。
    返回 ``(payload, 0)`` 或 ``(None, 3)``。
    """
    return _identity_link_operator()


def _print_identity_repair_report(report: dict) -> None:
    """人读摘要（repair-approval-ownership）· Human-readable summary."""
    inventory_data = report.get("inventory") or {}
    counts = report.get("counts") or {}
    suspicious = inventory_data.get("suspicious_identities") or {}
    print(f"mode={report.get('mode')} backup_dir={report.get('backup_dir') or '-'}")
    print(
        "inventory: links={} candidate_links={} suspicious(nameless={}, login_candidates={})"
        " approval_rows={} projects={} active_members={} pending_grants={}".format(
            len(inventory_data.get("identity_links") or []),
            len(inventory_data.get("candidate_links") or []),
            len(suspicious.get("nameless_active_humans") or []),
            len(suspicious.get("named_login_candidates") or []),
            len(inventory_data.get("approval_rows") or []),
            (inventory_data.get("projects") or {}).get("total", 0),
            (inventory_data.get("project_members") or {}).get("active_total", 0),
            (inventory_data.get("pending_grants") or {}).get("pending_total", 0),
        )
    )
    for key in ("applied", "would_apply"):
        for item in report.get(key) or []:
            print(
                f"  {key}: project={item.get('project_id')} action={item.get('action')}"
                f" alias={item.get('alias_uid')} canonical={item.get('canonical_uid')}"
                f" approval_id={item.get('approval_id') or '-'}"
            )
            for warning in item.get("warnings") or []:
                print(f"    warning={warning}")
    for item in report.get("skipped") or []:
        print(
            f"  skipped: project={item.get('project_id')} reason={item.get('reason')}"
            f" alias={item.get('alias_uid')} detail={item.get('detail', '')}"
        )
    for item in report.get("warnings") or []:
        print(
            f"  warning: project={item.get('project_id')} reason={item.get('reason')}"
            f" alias={item.get('alias_uid')}"
        )
    print(
        "counts: applied={} would_apply={} skipped={} ambiguous={} warnings={}".format(
            counts.get("applied", 0),
            counts.get("would_apply", 0),
            counts.get("skipped", 0),
            counts.get("ambiguous", 0),
            counts.get("warnings", 0),
        )
    )


def _handle_identity_repair_approval_ownership(args) -> int:
    """``shepherd identity repair-approval-ownership [--alias UID] [--apply --reason …]``.

    退出码（§7.3）：0 成功（dry-run 或 apply，含 0 候选）／1 失败（IO / 备份 / 事务）／
    2 参数或前置校验拒绝（含 apply 缺 ``--reason``）／3 操作者证明不出。
    """
    import json

    from .approval import identity_repair as repair

    apply = bool(getattr(args, "apply", False))
    reason = (getattr(args, "reason", "") or "").strip()
    alias_raw = (getattr(args, "alias_uid", "") or "").strip()
    if apply and not reason:
        print(
            f"Error: [{repair.CODE_REASON_REQUIRED}] --reason 必填（会写进审计事件）",
            file=sys.stderr,
        )
        return int(repair.EXIT_REFUSED)

    operator = None
    if apply:
        operator, code = _identity_repair_operator()
        if operator is None:
            return int(code)

    try:
        report = repair.repair_approval_ownership(
            alias_uid=alias_raw,
            apply=apply,
            reason=reason,
            operator=operator,
        )
    except repair.RepairError as exc:
        print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
        return int(exc.exit_code)
    except Exception as exc:  # noqa: BLE001 - 兜底：退出码 1
        print(f"Error: [repair_failed] {exc}", file=sys.stderr)
        return int(repair.EXIT_FAILED)

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False))
    else:
        _print_identity_repair_report(report)
    return int(repair.EXIT_OK)


def _grant_row_dict(grant) -> dict:
    """一条 ``always`` 授权的 JSON 读面（列名与 §7.4 第 1 条 SQL 同口径）· JSON row."""
    return {
        "grant_id": grant.grant_id,
        "profile_id": grant.profile_id,
        "pattern_key": grant.pattern_key,
        "pattern_label": grant.pattern_label,
        "category": grant.category,
        "verb": grant.verb,
        "form": grant.form,
        "target": grant.target,
        "evidence": grant.evidence,
        "source_approval_id": grant.source_approval_id,
        "granted_by": grant.granted_by,
        "granted_by_name": grant.granted_by_name,
        "granted_by_uid": grant.granted_by_uid,
        "granted_at": grant.granted_at,
        "expires_at": grant.expires_at,
        "revoked_at": grant.revoked_at,
        "revoked_by": grant.revoked_by,
        "revoke_reason": grant.revoke_reason,
        "use_count": int(grant.use_count or 0),
        "last_used_at": grant.last_used_at,
    }


def _sqlite_table_exists(db_path: str, table: str) -> bool:
    """只读探针：库里有没有这张表（**不建库、不建表**）· Read-only table probe."""
    import sqlite3 as _sqlite3

    if not os.path.isfile(db_path):
        return False
    conn = _sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def _parse_day_threshold(raw: Any, *, flag: str = "--older-than") -> int:
    """解析 ``90d`` / ``90`` 形态的天数阈值 · Parse a day threshold."""
    text = str(raw if raw is not None else "").strip().lower()
    if text.endswith("d"):
        text = text[:-1].strip()
    if not text:
        raise ValueError(f"{flag} 需要 <N>d 形式（如 90d）· expected e.g. 90d, got: {raw!r}")
    try:
        days = int(text)
    except ValueError:
        raise ValueError(
            f"{flag} 需要 <N>d 形式（如 90d）· expected e.g. 90d, got: {raw!r}"
        ) from None
    if days < 0:
        raise ValueError(f"{flag} 必须 >= 0 · must be >= 0, got: {raw!r}")
    return days


def _handle_approval(args) -> int:
    """``shepherd approval grants …`` —— 审批作用域授权的运维入口（0.8.0 · #213 · M4）。

    设计 · Design: docs/design/approval-scope.md §7.2 / §7.4。

    只有 ``always`` 落库（``flow.db::approval_grants``）；``session`` 授权在网关进程的
    内存表里，**CLI 撤不了**（结束会话 / 重启网关 —— 设计 §7.2）。

    - ``grants list [--profile <id>] [--json]``
      当前有效的 always 授权（未撤销且未过期）—— §7.4 第 1 条 SQL 的读面。
    - ``grants revoke <grant-id> [--reason <text>]``
      写 ``revoked_at`` / ``revoked_by``（``cli:<OS user>``，经 ``_operator_identity()``）
      / ``revoke_reason``，**不物理删行**；成功一行 ``grant_revoked:<id>`` 审计。
    - ``grants prune --older-than 90d``
      只删 ``expires_at`` 早于阈值的行，打印删除数。
    - ``grants stats [--days N] [--json]``
      §7.4 第 2 / 3 条 SQL 的读面（按作用域的覆盖计数 + 每条授权收益）。

    退出码 · Exit codes: 0 成功 / 1 未命中、库不可读 / 2 参数非法。
    只读命令在库或表不存在时**不建库、不建表**（报告空读面）。
    """
    from .approval import engine as approval_engine
    from .approval import grants as grants_store

    action = getattr(args, "approval_action", None)
    sub = getattr(args, "grants_action", None)
    if action != "grants" or sub not in ("list", "revoke", "prune", "stats"):
        print(
            "Error: usage: shepherd approval grants {list|revoke|prune|stats} ...",
            file=sys.stderr,
        )
        return 2

    import sqlite3 as _sqlite3

    db_path = approval_engine.default_db_path()

    try:
        # ── list ──
        if sub == "list":
            profile = (getattr(args, "profile", None) or "").strip() or None
            items: list = []
            if _sqlite_table_exists(db_path, "approval_grants"):
                try:
                    items = grants_store.list_active(profile, db_path=db_path)
                except _sqlite3.Error as exc:
                    print(f"Error: [grants_unreadable] {exc}", file=sys.stderr)
                    return 1
            if getattr(args, "as_json", False):
                print(json.dumps(
                    [_grant_row_dict(g) for g in items], ensure_ascii=False, indent=2
                ))
                return 0
            if not items:
                print("(no active approval grants)")
                return 0
            print(
                f"审批作用域授权 · approval grants  profile={profile or '*'}  active={len(items)}"
            )
            for g in items:
                print(
                    f"  {g.grant_id}  profile={g.profile_id}"
                    f"  by={g.granted_by_name or g.granted_by or '-'}"
                    f"  granted_at={g.granted_at or '-'}  expires_at={g.expires_at or '-'}"
                    f"  use_count={g.use_count}  last_used_at={g.last_used_at or '-'}"
                )
                print(f"     {g.pattern_label or '-'} · {g.pattern_key}")
            return 0

        # ── revoke ──
        if sub == "revoke":
            gid = (getattr(args, "grant_id", "") or "").strip()
            if not gid:
                print("Error: grant-id is required", file=sys.stderr)
                return 2
            reason = (getattr(args, "reason", "") or "").strip()
            who = _operator_identity()
            changed = False
            if _sqlite_table_exists(db_path, "approval_grants"):
                try:
                    changed = grants_store.revoke(gid, by=who, reason=reason, db_path=db_path)
                except _sqlite3.Error as exc:
                    print(f"Error: [grants_unreadable] {exc}", file=sys.stderr)
                    return 1
            if not changed:
                print(
                    f"Error: grant not found or already revoked: {gid}", file=sys.stderr
                )
                return 1
            # §7.4 撤销行：decision='allow' + matched='grant_revoked:<id>' +
            # tool_name='approval.grants'。审计失败不翻转已落库的撤销。
            try:
                from .security import self_guard as _sg

                _sg.audit_grant_event(
                    matched=f"grant_revoked:{gid}",
                    reason=f"grant revoked by {who}" + (f": {reason}" if reason else ""),
                    target=gid,
                )
            except Exception as exc:  # noqa: BLE001 - 审计缺失不得翻转已提交的撤销
                print(
                    f"[approval-grants] audit grant_revoked failed: {exc}",
                    file=sys.stderr,
                )
            print(f"ok revoked {gid}  by={who}  reason={reason or '-'}")
            return 0

        # ── prune ──
        if sub == "prune":
            try:
                days = _parse_day_threshold(getattr(args, "older_than", "90d"))
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            deleted = 0
            if _sqlite_table_exists(db_path, "approval_grants"):
                try:
                    deleted = grants_store.prune(days, db_path=db_path)
                except _sqlite3.Error as exc:
                    print(f"Error: [grants_unreadable] {exc}", file=sys.stderr)
                    return 1
            print(f"ok pruned {deleted} row(s)  older-than={days}d")
            return 0

        # ── stats（§7.4 第 2 / 3 条 SQL 的读面）──
        days = int(getattr(args, "days", 7) if getattr(args, "days", 7) is not None else 7)
        if days < 0:
            print("Error: --days must be >= 0", file=sys.stderr)
            return 2
        scope_counts: dict[str, int] = {}
        grants_by_use: list = []
        try:
            if _sqlite_table_exists(db_path, "approval_requests"):
                scope_counts = grants_store.grant_usage_by_scope(days, db_path=db_path)
            if _sqlite_table_exists(db_path, "approval_grants"):
                grants_by_use = grants_store.list_by_use_count(db_path=db_path)
        except _sqlite3.Error as exc:
            print(f"Error: [grants_unreadable] {exc}", file=sys.stderr)
            return 1
        if getattr(args, "as_json", False):
            print(json.dumps(
                {
                    "window_days": days,
                    "grant_covered_by_scope": scope_counts,
                    "grants_by_use_count": [_grant_row_dict(g) for g in grants_by_use],
                },
                ensure_ascii=False,
                indent=2,
            ))
            return 0
        summary = " ".join(f"{k}={v}" for k, v in sorted(scope_counts.items())) or "(none)"
        print(
            f"grant 覆盖的卡（近 {days} 天）· grant-covered cards, last {days}d: {summary}"
        )
        print(f"always 授权收益 · per-grant reuse  total={len(grants_by_use)}")
        for g in grants_by_use:
            print(
                f"  {g.grant_id}  profile={g.profile_id}  use_count={g.use_count}"
                f"  last_used_at={g.last_used_at or '-'}  {g.pattern_key}"
            )
        return 0
    except _sqlite3.Error as exc:
        print(f"Error: [grants_unreadable] {exc}", file=sys.stderr)
        return 1


def _parse_audit_time(raw: str, *, now_ms: int) -> int | None:
    """``--since`` / ``--until``：epoch ms 整数，或 ``12h`` / ``7d`` 相对当前时刻。"""
    text = (raw or "").strip().lower()
    if not text:
        return None
    if text[:-1].isdigit() and text[-1] in {"h", "d"}:
        unit = 3_600_000 if text[-1] == "h" else 86_400_000
        return max(0, int(now_ms) - int(text[:-1]) * unit)
    if text.isdigit():
        return int(text)
    raise ValueError(raw)


def _handle_audit(args) -> int:
    """``shepherd audit rejections list|prune`` —— 拒绝审计本地入口（0.8.2 · #541）。

    只读写 ``api_audit.db``（**不碰 flow.db、不碰 HTTP**）：

    - ``list [--project P] [--since 7d] [--until MS] [--code C] [--request-id R]
      [--cursor C] [--limit N] [--json]``
      按 ``occurred_at_ms DESC, id DESC`` 列拒绝行（缺省看最近 7 天；``--project``
      缺省全项目）。库 / 表不存在 ⇒ 空列表（不建库）。
    - ``prune [--days N] [--max-rows M] [--json]``
      显式清理：先删过 TTL 的，再删超行上限的最旧行。

    退出码 · Exit codes: 0 成功 / 2 参数非法。
    """
    import time as _time

    from .api import audit as audit_sink

    action = getattr(args, "audit_action", None)
    sub = getattr(args, "rejections_action", None)
    if action != "rejections" or sub not in {"list", "prune"}:
        print("Error: usage: shepherd audit rejections {list|prune} ...", file=sys.stderr)
        return 2
    if sub == "list":
        now_ms = int(_time.time() * 1000)
        try:
            since = _parse_audit_time(args.since, now_ms=now_ms)
            until = _parse_audit_time(args.until, now_ms=now_ms)
        except ValueError:
            print(
                "Error: [invalid_argument] --since/--until 需为 epoch ms 整数或 7d / 12h",
                file=sys.stderr,
            )
            return 2
        if since is None:
            since = now_ms - audit_sink.REJECTION_READ_SINCE_DAYS * 86_400_000
        if until is not None and since > until:
            print("Error: [invalid_argument] --since 晚于 --until", file=sys.stderr)
            return 2
        payload = audit_sink.list_rejections(
            project_id=(args.project or "").strip(),
            since_ms=since,
            until_ms=until,
            code=(args.code or "").strip(),
            request_id=(args.request_id or "").strip(),
            cursor=(args.cursor or "").strip(),
            limit=int(args.limit),
        )
        if getattr(args, "as_json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        items = payload["items"]
        if not items:
            print("(no rejections)")
            return 0
        for item in items:
            print(
                f"{item['occurred_at_ms']}  {item['response_status']} {item['code']}  "
                f"{item['method']} {item['endpoint']}  actor={item['actor_uid']}  "
                f"project={item['project_id']}  "
                f"resource={item['resource_type']}:{item['resource_id']}  "
                f"req={item['request_id']}"
            )
        if payload.get("next_cursor"):
            print(f"next_cursor: {payload['next_cursor']}")
        return 0
    result = audit_sink.prune_rejections(days=args.days, max_rows=args.max_rows)
    if getattr(args, "as_json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"pruned: deleted_by_age={result['deleted_by_age']} "
            f"deleted_by_rows={result['deleted_by_rows']} remaining={result['remaining']}"
        )
    return 0


def _handle_learning(args) -> int:
    """``shepherd learning proposals …`` —— 证据化学习提案的本地运维入口。

    设计 · Design: docs/design/learning-review-evidence.md §9.4 / §十一 M5。

    只读写本地 ``memory.db``（**不碰 HTTP**），且**不改任何长期资产**：

    - ``list [--profile P] [--status S] [--json]``
      列出本档案的提案（按 ``updated_at`` 倒序）。
    - ``show <id> [--json]``
      一条提案 + 全部事件（只读）。
    - ``decide <id> --accept|--edit|--reject|--defer [--note TEXT]``
      **只记决定**（写事件 + 改状态），不写记忆 / 技能 / KB；``--edit`` 用
      ``--note`` 写编辑后的内容摘要（只记摘要，不覆盖原主张）。
    - ``mark-applied <id> [--note TEXT]``
      记录建议已被**既有通道**落盘 / 检查真的被跑了（``applied`` 事件）。
    - ``outcome <id> --recurred|--not-recurred [--note TEXT]``
      记录后续同类任务复现 / 未复现（``outcome_recorded`` 事件，可重复记）。
    - ``recheck <id>``
      按 ``recheck_condition`` 判定到期 / 重验（``rechecked`` 事件）。

    退出码 · Exit codes: 0 成功 / 1 未命中、库不可读 / 2 参数非法。
    只读命令在库或表不存在时**不建库、不建表**（报告空读面）。
    """
    from .learning import evidence_review as er
    from .learning import proposal_store as ps
    from .learning.profile_scope import ProfileScopeError
    from .locales import LocaleManager

    lm = LocaleManager()
    action = getattr(args, "learning_action", None)
    sub = getattr(args, "proposals_action", None)
    if action != "proposals" or sub not in (
        "list", "show", "decide", "mark-applied", "outcome", "recheck"
    ):
        print(f"Error: {lm.t('learning.cli_usage')}", file=sys.stderr)
        return 2

    profile = (
        getattr(args, "profile", None) or os.environ.get("SHEPHERD_PROFILE") or ""
    ).strip()
    if not profile:
        print(f"Error: {lm.t('learning.cli_profile_required')}", file=sys.stderr)
        return 2

    db_path = get_memory_db_path()
    who = _operator_identity()

    import sqlite3 as _sqlite3

    try:
        # ── list ──
        if sub == "list":
            rows: list = []
            if _sqlite_table_exists(db_path, "learning_proposals"):
                rows = ps.list_proposals(
                    profile,
                    status=(getattr(args, "status", "") or "").strip(),
                    limit=100,
                    db_path=db_path,
                )
            if getattr(args, "as_json", False):
                print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
                return 0
            if not rows:
                print(lm.t("learning.cli_no_proposals"))
                return 0
            status_label = (getattr(args, "status", "") or "").strip() or "*"
            print(
                lm.t(
                    "learning.cli_list_header",
                    profile=profile,
                    status=status_label,
                    count=len(rows),
                )
            )
            for row in rows:
                print(
                    f"  #{row['id']}  [{row['status']}]"
                    f"  {row['destination']}/{row['action']}"
                    f"  score={row['value_score']}  {row['claim_text']}"
                )
            return 0

        # ── show ──
        if sub == "show":
            row = None
            if _sqlite_table_exists(db_path, "learning_proposals"):
                row = ps.get_proposal(profile, args.proposal_id, db_path=db_path)
            if row is None:
                print(
                    f"Error: {lm.t('learning.cli_not_found', id=args.proposal_id)}",
                    file=sys.stderr,
                )
                return 1
            events = ps.list_events(profile, args.proposal_id, db_path=db_path)
            if getattr(args, "as_json", False):
                print(
                    json.dumps(
                        {"proposal": row, "events": events},
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0
            print(lm.t("learning.cli_show_header", id=row["id"]))
            print(f"  status={row['status']}  destination={row['destination']}")
            print(f"  action={row['action']}  verification={row['verification']}")
            print(f"  claim={row['claim_text']}")
            print(f"  rationale={row['rationale']}")
            print(f"  target_ref={row['target_ref']}  value_score={row['value_score']}")
            print(lm.t("learning.cli_events_header", count=len(events)))
            for event in events:
                print(
                    f"  {event.get('event_type')}  actor={event.get('actor') or '-'}"
                    f"  at={event.get('created_at')}"
                )
            return 0

        # ── decide（只记决定，不改任何资产）──
        if sub == "decide":
            decision = str(getattr(args, "decision", "") or "").strip()
            note = (getattr(args, "note", "") or "").strip()
            if decision == "edit" and not note:
                print(
                    f"Error: {lm.t('learning.cli_edit_requires_note')}", file=sys.stderr
                )
                return 2
            edited_digest = ""
            if decision == "edit":
                import hashlib

                edited_digest = hashlib.sha256(note.encode("utf-8")).hexdigest()[:16]
            row = ps.decide(
                profile,
                args.proposal_id,
                decision,
                note=note,
                actor=who,
                edited_digest=edited_digest,
                db_path=db_path,
            )
            print(lm.t("learning.cli_decided", id=row["id"], status=row["status"]))
            return 0

        # ── mark-applied ──
        if sub == "mark-applied":
            ps.mark_applied(
                profile,
                args.proposal_id,
                actor=who,
                note=(getattr(args, "note", "") or "").strip(),
                db_path=db_path,
            )
            print(lm.t("learning.cli_applied", id=args.proposal_id))
            return 0

        # ── outcome ──
        if sub == "outcome":
            recurred = bool(getattr(args, "recurred", False))
            ps.record_outcome(
                profile,
                args.proposal_id,
                recurred=recurred,
                note=(getattr(args, "note", "") or "").strip(),
                actor=who,
                db_path=db_path,
            )
            print(
                lm.t(
                    "learning.cli_outcome",
                    id=args.proposal_id,
                    recurred="true" if recurred else "false",
                )
            )
            return 0

        # ── recheck ──
        outcome = er.recheck(
            profile, args.proposal_id, actor=who, db_path=db_path
        )
        print(
            lm.t(
                "learning.cli_recheck",
                id=args.proposal_id,
                result=str(outcome.get("result") or "-"),
                status=str(outcome.get("status") or "-"),
            )
        )
        return 0
    except LookupError:
        print(
            f"Error: {lm.t('learning.cli_not_found', id=getattr(args, 'proposal_id', '?'))}",
            file=sys.stderr,
        )
        return 1
    except ProfileScopeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except _sqlite3.Error as exc:
        print(f"Error: [learning_proposals_unreadable] {exc}", file=sys.stderr)
        return 1


def _handle_flute(args) -> int:
    """``shepherd flute status [--profile NAME] [--json]`` —— 会话义务只读面（#307）。

    **只读**：``sqlite3`` 以 ``mode=ro`` 打开 ``runtime.db``，**不建表、不自愈、不写**；
    只输出 peer / conversation_id / state / next_speaker / since / updated_at / story_id
    / reason，**不输出消息正文**；不解析 ``flute.db``（不是消息库）。

    退出码 · Exit codes:
      0 成功（含空结果「没有欠着的会话」）/ 1 读面不可用（表缺失、库不在、读失败）
      / 2 参数用法错
    """
    from . import flute_surface, paths

    action = getattr(args, "flute_action", None)
    if action != "status":
        print(
            "Error: usage: shepherd flute status [--profile NAME] [--json]",
            file=sys.stderr,
        )
        return 2
    profile = paths.resolve_workspace_profile(getattr(args, "profile", None))
    db_path = paths.get_runtime_db_path()
    try:
        rows = flute_surface.read_surface(profile, db_path)
    except flute_surface.SurfaceUnavailable as exc:
        print(f"Error: [flute_surface_unavailable] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "as_json", False):
        print(
            json.dumps(
                {"profile": profile, "conversations": rows},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not rows:
        print("no open conversations")
        return 0
    for row in rows:
        print(
            f"  {row['peer']:24s} conv={row['conversation_id'] or '-':14s} "
            f"state={row['state']:17s} next={row['next_speaker']:4s} "
            f"since={row['since'] or '-'} updated_at={row['updated_at'] or '-'} "
            f"story={row['story_id'] or '-'} reason={row['reason'] or '-'}"
        )
    return 0


def _handle_subcommand(args) -> int | None:
    """Handle subcommands that don't need the agent event loop.

    Returns exit code if subcommand was handled, None if no subcommand.
    """
    if args.command in ("profile", "curator"):
        return profile_handle(args)
    if args.command == "worker":
        from .kanban.worker import Worker
        async def _run_worker():
            worker = Worker(task_id=args.task_id)
            summary = await worker.run()
            print(f"Worker result: {summary}")
        asyncio.run(_run_worker())
        return 0
    if args.command == "cron":
        return _handle_cron(args)
    if args.command == "project":
        return _handle_project(args)
    if args.command == "gate":
        return _handle_gate(args)
    if args.command == "automation":
        return _handle_automation(args)
    if args.command == "workflow":
        return _handle_workflow(args)
    if args.command == "ownership":
        return _handle_ownership(args)
    if args.command == "identity":
        return _handle_identity(args)
    if args.command == "soul":
        return _handle_soul(args)
    if args.command == "workspace":
        return _handle_workspace(args)
    if args.command == "approval":
        return _handle_approval(args)
    if args.command == "learning":
        return _handle_learning(args)
    if args.command == "audit":
        return _handle_audit(args)
    if args.command == "flute":
        return _handle_flute(args)
    if args.command == "inventory":
        # 惰性导入：生成器只在 inventory 子命令时加载
        from .tools.gen_inventory import run_cli
        return run_cli(refresh=args.refresh, output=args.output, compact=args.compact)
    return None


async def main():
    args = _parse_args()

    # Subcommands that don't need agent loop
    rc = _handle_subcommand(args)
    if rc is not None:
        sys.exit(rc)

    if args.listen_feishu:
        import subprocess as _sp
        _sp.run([sys.executable, str(Path(__file__).parent / "feishu_listener.py")])
        return

    if args.list_sessions:
        store = SessionStore()
        for s in store.list_sessions():
            print(f"  {s['name']} ({s['message_count']} msgs) [{s['created_at']}]")
        return

    config = _read_config(args.profile)
    registry = ToolRegistry()
    registry.register(read_file)
    registry.register(write_file)
    registry.register(terminal)
    registry.register(web_search)
    registry.register(send_message)

    skills_dir = config.get("skills_dir", "skills")
    loader = SkillLoader(Path(skills_dir))
    loader.discover()

    user_message = sys.stdin.read().strip()
    if not user_message:
        print("Error: no message provided on stdin", file=sys.stderr)
        sys.exit(1)

    # ── Load SOUL for ContextBuilder ──────────────
    # SOUL.md 大写规范名优先，soul.md 小写兼容历史文件
    soul_md = ""
    profile_dir = os.path.expanduser(
        f"~/.shepherd/profiles/{args.profile or 'default'}"
    )
    for soul_name in ("SOUL.md", "soul.md"):
        soul_path = os.path.join(profile_dir, soul_name)
        if os.path.isfile(soul_path):
            try:
                with open(soul_path) as f:
                    soul_md = f.read().strip()
            except Exception:
                pass
            if soul_md:
                break

    session_history = None
    sid = None
    if args.session:
        store = SessionStore()
        s = store.get_session(args.session)
        if s:
            session_history = store.load_messages(s["id"])
        else:
            s = {"id": store.create_session(args.session)}
        sid = s["id"]

    # ── Build context with memory injection ──────
    ctx = await _build_context(
        profile=args.profile,
        user_id=args.user_id,
        soul_md=soul_md,
        tool_defs=registry.get_schemas(),
        history=session_history,
        skills_dir=skills_dir,
    )
    if ctx:
        print(f"[cli] ContextBuilder: {len(ctx.system_parts)} system parts, "
              f"{len(ctx.messages)} messages, "
              f"skills={ctx.loaded_skills}", file=sys.stderr)

    try:
        response = await agent_loop(
            user_message, config, registry,
            loader=loader if loader._skills else None,
            profile=args.profile,
            session_history=session_history,
            ctx=ctx,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.session and sid:
        store.save_message(sid, "user", user_message)
        store.save_message(sid, "assistant", response)

    # ── Gate: extract memories after each response ────
    if args.user_id and sid:
        try:
            from .memory.gate import MemoryGate
            from .memory_backend import ImprintBackend

            async def _gate_llm(messages, system=None):
                from .core.llm import LLM
                llm = LLM.from_merged_config(config, args.profile or "default")
                result = await llm.chat(messages, system=system)
                return result["content"]

            backend = ImprintBackend(db_path=get_memory_db_path())
            gate = MemoryGate.from_profile_config(_gate_llm, backend, config)
            messages = store.load_messages(sid)
            if messages and len(messages) >= 2:
                await gate.extract(
                    session_id=sid,
                    messages=messages,
                    profile_id=args.profile or "default",
                    user_id=args.user_id,
                )
        except Exception:
            pass  # Gate is best-effort; don't crash the CLI

    print(response)

    if args.feishu:
        chat_id = os.getenv("FEISHU_CHAT_ID")
        if chat_id:
            try:
                await send_message(chat_id, response)
            except FeishuError as exc:
                print(f"Feishu: {exc}", file=sys.stderr)


def entry() -> None:
    """Console script entry point (sync wrapper for the async ``main``)."""
    args = _parse_args()
    rc = _handle_subcommand(args)
    if rc is not None:
        sys.exit(rc)
    asyncio.run(main())


if __name__ == "__main__":
    entry()
