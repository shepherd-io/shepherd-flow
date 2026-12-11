"""CLI entry point — read config, read stdin, run agent loop, print response.

Usage:
    echo "msg" | python -m shepherd.cli
    echo "msg" | python -m shepherd.cli --session mychat
    python -m shepherd.cli --list-sessions
    python -m shepherd.cli --listen-feishu
    python -m shepherd.cli curator run --user <id>
    python -m shepherd.cli project create <name> --key KEY --path /abs/path [--path ...] [--primary N]
    python -m shepherd.cli project list | show <name> | add-path <name> <path> [--primary]
"""

from __future__ import annotations

import argparse, asyncio, getpass, json, os, sys
from pathlib import Path
from typing import Any

import yaml

from .profile_cli import handle_command as profile_handle, register_subparser as profile_register
from .context.builder import ContextBuilder, AgentContext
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
    cron_create.add_argument("--reason", default=None,
                             help="变更原因 · Reason recorded in the change audit trail")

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
        help="项目路径（**绝对路径**，可重复）· Absolute path (repeatable)",
    )
    prj_create.add_argument("--description", default="", help="项目描述 · Description")
    prj_create.add_argument(
        "--primary", default=None, metavar="N",
        help="哪条路径是 primary：--path 里的**序号**（从 0 起）或**路径本身**"
             "（默认第 0 条）· Which path is primary: index or the path itself",
    )
    prj_create.add_argument(
        "--created-by", dest="created_by", default=None,
        help="创建者标识 · Creator identity (default: cli:<OS user>)",
    )

    project_sub.add_parser("list", help="List projects")

    prj_show = project_sub.add_parser("show", help="Show one project")
    prj_show.add_argument("name", help="项目名或 id · Project name or id")

    prj_add = project_sub.add_parser("add-path", help="Add a path to a project")
    prj_add.add_argument("name", help="项目名或 id · Project name or id")
    prj_add.add_argument("path", help="绝对路径 · Absolute path")
    prj_add.add_argument(
        "--primary", action="store_true",
        help="设为 primary（默认 secondary）· Make it the primary path",
    )
    prj_add.add_argument(
        "--alias", default="", help="路径别名（项目内唯一）· Path alias (unique per project)",
    )

    # 成员与首个 owner —— 授权初始化的人用入口（此前只有库函数，新部署无法自举）
    member_p = project_sub.add_parser("member", help="Project members — list / add / remove")
    member_sub = member_p.add_subparsers(dest="member_action")
    m_list = member_sub.add_parser("list", help="List active members")
    m_list.add_argument("name", help="项目名或 id · Project name or id")
    m_add = member_sub.add_parser("add", help="Grant a role to a member")
    m_add.add_argument("name", help="项目名或 id")
    m_add.add_argument("--uid", required=True, help="成员的内核 uid")
    m_add.add_argument("--role", default="developer",
                       choices=["reporter", "developer", "maintainer"], help="角色")
    m_add.add_argument("--by", default="", help="授予者 uid（默认：项目唯一的 owner）")
    m_rm = member_sub.add_parser("remove", help="Revoke a membership")
    m_rm.add_argument("name", help="项目名或 id")
    m_rm.add_argument("--uid", required=True, help="成员的内核 uid")
    m_rm.add_argument("--by", default="", help="操作者 uid（默认：项目唯一的 owner）")

    owner_p = project_sub.add_parser("owner", help="First owner bootstrap — init")
    owner_sub = owner_p.add_subparsers(dest="owner_action")
    o_init = owner_sub.add_parser("init", help="Set the first owner (empty project only)")
    o_init.add_argument("name", help="项目名或 id")
    o_init.add_argument("--uid", required=True, help="首任 owner 的内核 uid")
    o_init.add_argument("--by", default="", help="操作者标识（审计用，默认 cli:<OS user>）")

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

    # ownership subcommand — 智能体归属绑定的人用入口（#28 P1）
    # 六个动作全部转调 `shepherd.identity_ownership.OwnershipStore`；CLI 不写 SQL。
    own_parser = subparsers.add_parser(
        "ownership", help="Agent ownership — 智能体归属绑定（列未绑定 / 申请 / 确认 / 撤销 / 授权）"
    )
    own_sub = own_parser.add_subparsers(dest="ownership_action")
    own_db_help = (
        "身份账本路径（默认 SHEPHERD_IDENTITY_DB / $SHEPHERD_HOME/data/identity.db）"
    )

    own_unbound = own_sub.add_parser(
        "list-unbound", help="列出没有 active 归属绑定的 agent 凭据（reconcile 入口）"
    )
    own_unbound.add_argument(
        "--db", default=None,
        help="flow.db 路径（默认 SHEPHERD_FLOW_DB_PATH / $SHEPHERD_HOME/data/flow.db）",
    )
    own_unbound.add_argument("--json", action="store_true", help="机器可读输出（JSON）")

    own_req = own_sub.add_parser("request", help="以 agent 身份发起绑定请求（token 只打印一次）")
    own_req.add_argument("--agent", required=True, help="智能体 uid")
    own_req.add_argument("--owner", required=True, help="目标 owner（人类 uid）")
    own_req.add_argument("--idempotency-key", default="", help="幂等键（同键重放返回同一请求）")
    own_req.add_argument("--ttl-seconds", type=int, default=600, help="有效期秒数（默认 600）")
    own_req.add_argument("--db", default=None, help=own_db_help)

    own_confirm = own_sub.add_parser("confirm", help="目标 owner 本人确认绑定")
    own_confirm.add_argument("request_id", help="绑定请求 id")
    own_confirm.add_argument("--owner", required=True, help="操作人（必须等于请求里的目标 owner）")
    own_confirm.add_argument(
        "--grant", action="append", default=[],
        help="确认时一并授予的作用域（可重复；owner 组带 :owner 后缀）。"
             "默认 self 七项始终写入",
    )
    own_confirm.add_argument("--db", default=None, help=own_db_help)

    own_reject = own_sub.add_parser("reject", help="目标 owner 本人拒绝绑定")
    own_reject.add_argument("request_id", help="绑定请求 id")
    own_reject.add_argument("--owner", required=True, help="操作人（必须等于请求里的目标 owner）")
    own_reject.add_argument("--db", default=None, help=own_db_help)

    own_revoke = own_sub.add_parser("revoke", help="撤销归属绑定（owner 本人或 platform-admin）")
    own_revoke.add_argument("--agent", required=True, help="智能体 uid")
    own_revoke.add_argument("--by", required=True, help="操作人 uid（owner 本人或管理员）")
    own_revoke.add_argument("--reason", default="", help="撤销理由（进审计）")
    own_revoke.add_argument(
        "--admin", action="store_true",
        help="以 platform-admin 身份撤销（能撤不能建；--by 仍必填以便审计）",
    )
    own_revoke.add_argument("--db", default=None, help=own_db_help)

    own_grants = own_sub.add_parser("grants", help="列 / 完整替换某 agent 的授权集合")
    own_grants.add_argument("--agent", required=True, help="智能体 uid")
    own_grants.add_argument(
        "--set", default=None,
        help="完整替换为这些作用域（逗号分隔；空串 = 清空）。不给则只列",
    )
    own_grants.add_argument("--by", default=None, help="改授权时的操作人（--set 时必填）")
    own_grants.add_argument(
        "--admin", action="store_true", help="以 platform-admin 身份改授权（--set 时有效）"
    )
    own_grants.add_argument("--db", default=None, help=own_db_help)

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


def _handle_cron(args) -> int:
    """cron 子命令 —— 任务的创建、列出、修改、启用、停用、移除、立即执行一次、审计。

    退出码 · Exit codes:
      0 成功 / 1 未找到或执行失败 / 2 参数或表达式非法（**不入库**）
    """
    from .cron import scheduler as cron_mod

    action = getattr(args, "cron_action", None)
    if action is None:
        print(
            "Error: missing cron action "
            "(list|show|create|update|enable|disable|remove|run-once|audit|wakes|stories)",
            file=sys.stderr,
        )
        return 2

    if action == "list":
        jobs = cron_mod.list_jobs()
        if not jobs:
            print("(no cron jobs)")
            return 0
        for job in jobs:
            running = " running" if job.get("running_since") else ""
            print(
                f"  {job['id']:22s} {job['name']:18s} {job['job_type']:8s} "
                f"{job['schedule']:15s} {job['status']:9s} "
                f"next={job['next_run_at'] or 'N/A':19s} "
                f"runs={job['run_count'] or 0} fails={job['fail_count'] or 0}{running}"
            )
        return 0

    if action == "show":
        job = cron_mod.get_job(args.job_id)
        if job is None:
            print(f"Error: cron job not found: {args.job_id}", file=sys.stderr)
            return 1
        for key, value in job.items():
            print(f"  {key:16s} {value if value is not None else ''}")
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
                reason=args.reason,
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
        }
        changes = {k: v for k, v in changes.items() if v is not None}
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
    print(f"  {'name':12s} {project.name}")
    print(f"  {'project_key':12s} {project.project_key}")
    print(f"  {'id':12s} {project.id}")
    print(f"  {'description':12s} {project.description}")
    print(f"  {'created_by':12s} {project.created_by}")
    print(f"  {'created_at':12s} {project.created_at}")
    print(f"  {'paths':12s} {len(paths)}")
    for path in paths:
        mark = "*" if path.is_primary else " "
        alias = f" @{path.name}" if path.name else ""
        print(f"    {mark} {path.role:9s} {path.path}{alias}")
    if not paths:
        print("    (no paths)")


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


def _handle_project(args) -> int:
    """project 子命令 —— 建 / 列 / 看 / 加路径（**人用**，复用 ``flow/projects.py``）。

    退出码 · Exit codes:
      0 成功 / 1 未找到或执行失败（含重名 / 路径冲突，**未落库或未变更**）
      / 2 参数非法（**未落库**）

    ⚠️ 本入口**不再走审批** —— §13 裁定 2 管的是「**智能体**建项目需人类授权」；
    人自己敲 CLI 就是他本人的授权（``created_by`` 记 ``cli:<OS user>``）。
    """
    from .flow import projects as project_mod

    action = getattr(args, "project_action", None)
    if action is None:
        print(
            "Error: missing project action (create|list|show|add-path)",
            file=sys.stderr,
        )
        return 2

    if action == "invite":
        return _handle_project_invite(args)

    if action in ("member", "owner"):
        from .flow import authz as authz_mod

        project = project_mod.get_project_opt(args.name)
        if project is None:
            print(f"Error: project not found: {args.name}", file=sys.stderr)
            return 1

        def _sole_owner() -> str:
            owners = [m["uid"] for m in authz_mod.list_members(project.id) if m["role"] == "owner"]
            return owners[0] if len(owners) == 1 else ""

        if action == "owner":
            if getattr(args, "owner_action", None) != "init":
                print("Error: missing owner action (init)", file=sys.stderr)
                return 2
            by = (args.by or "").strip() or _operator_identity()
            try:
                authz_mod.bootstrap_owner(project.id, args.uid.strip(), granted_by=by)
            except authz_mod.AuthzError as exc:
                print(f"Error: [{exc.code}] {exc}", file=sys.stderr)
                return 1
            print(f"ok owner={args.uid.strip()} project={project.id} by={by}")
            return 0

        member_action = getattr(args, "member_action", None)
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
                "Error: 需要 --by（授予者），或项目里恰好只有一个 owner 时自动取它",
                file=sys.stderr,
            )
            return 2
        try:
            if member_action == "add":
                authz_mod.grant(project.id, args.uid.strip(), args.role, granted_by=by)
                print(f"ok {args.uid.strip()} role={args.role} project={project.id}")
            elif member_action == "remove":
                if not authz_mod.revoke_member(project.id, args.uid.strip(), revoked_by=by):
                    print(f"Error: {args.uid.strip()} 不是该项目有效成员", file=sys.stderr)
                    return 1
                print(f"ok revoked {args.uid.strip()} project={project.id}")
            else:
                print("Error: missing member action (list|add|remove)", file=sys.stderr)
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
            primary = next((p.path for p in paths if p.is_primary), "")
            print(
                f"  {project.name:20s} {project.id:20s} paths={len(paths):<3d} "
                f"primary={primary or '—'}"
            )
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

    # ── create ──
    if action == "create":
        name = (args.name or "").strip()
        if not name:
            print("Error: 项目名不能为空 · project name is required", file=sys.stderr)
            return 2
        raw_paths = [p for p in (args.paths or []) if p and p.strip()]
        if not raw_paths:
            print(
                "Error: 至少给一条 --path（绝对路径）· at least one --path is required"
                " —— 不建空项目 · an empty project is not created",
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
        try:
            project = project_mod.create_project(
                name=name,
                description=args.description or "",
                created_by=created_by,
                project_key=args.project_key,
            )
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

        print(f"created project {project.name} ({project.id}) key={project.project_key} by {project.created_by}")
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


def _ownership_binding_json(binding: Any) -> dict[str, Any]:
    """归属事实 ⇒ 打印用 dict（不含任何 token / 哈希）。"""
    return {
        "agent_uid": binding.agent_uid,
        "owner_uid": binding.owner_uid,
        "status": binding.status,
        "revision": int(binding.revision),
        "confirmed_at": binding.confirmed_at,
        "revoked_at": binding.revoked_at,
    }


def _ownership_list_unbound(args: Any, ownership: Any) -> int:
    """列出「有 active 凭据、却没有 active 归属绑定」的主体（reconcile 入口）。

    为什么要同时看两个库：凭据在 ``flow.db``（谁在用），归属在 ``identity.db``
    （谁同意过）。只看一边都答不了「谁在裸奔」。
    """
    from .flow import _sqlite_guard as guard
    from .flow import credentials

    db = ((getattr(args, "db", None) or "").strip()) or None
    conn = credentials.connect_for_write(db)
    if conn is None:
        print(
            f"flow.db 不存在或打不开：{db or guard.flow_db_path() or '-'}（本命令绝不建库）",
            file=sys.stderr,
        )
        return 2
    try:
        credentials.ensure_schema(conn)  # 老库：补 authz_revision（与迁移同一动作）
        conn.commit()
        keys = credentials.list_keys(conn)
    finally:
        guard.close_quietly(conn)

    store = ownership.OwnershipStore()
    try:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for key in keys:
            uid = str(key.get("uid") or "").strip()
            if not uid or str(key.get("status") or "") != credentials.STATUS_ACTIVE:
                continue
            if uid in seen:
                continue
            seen.add(uid)
            try:
                binding = store.get_binding(uid)
            except ownership.OwnershipError:  # uid 形状不合法：如实列出，不猜归属
                binding = None
            if binding is not None and binding.active:
                continue
            rows.append(
                {
                    "uid": uid,
                    "label": str(key.get("label") or ""),
                    "key_owner": str(key.get("owner_uid") or ""),
                    "authz_revision": int(key.get("authz_revision") or 0),
                    "binding": "none" if binding is None else str(binding.status),
                }
            )
    finally:
        store.close()

    if getattr(args, "json", False):
        print(json.dumps(rows, ensure_ascii=False, sort_keys=True))
        return 0
    if not rows:
        print("没有未绑定的 agent：所有 active 凭据都有 active 归属绑定")
        return 0
    print(f"未绑定的 agent 主体：{len(rows)}")
    for item in rows:
        print(
            f"- {item['uid']}  label={item['label'] or '-'}"
            f"  binding={item['binding']}  key_owner={item['key_owner'] or '-'}"
            f"  key_rev={item['authz_revision']}"
        )
    print("下一步：shepherd ownership request --agent <uid> --owner <人类 uid>")
    return 0


def _handle_ownership(args) -> int:
    """ownership 子命令 —— 归属绑定的**人用入口**（#28 P1）。

    退出码 · Exit codes：0 成功（含幂等命中）/ 1 归属层拒绝或参数不合法 / 2 环境不对

    🔴 六个动作**一律**转调 ``identity_ownership.OwnershipStore``：事务、事件、
    revision 与状态机都在那里。CLI 自己写一条 UPDATE 就会让「谁在什么时候同意的」
    出现两个真源 —— 审计与版本线立刻分叉。
    """
    from . import identity_ownership as ownership

    action = getattr(args, "ownership_action", None)
    if action is None:
        print(
            "Error: missing ownership action "
            "(list-unbound|request|confirm|reject|revoke|grants)",
            file=sys.stderr,
        )
        return 2

    if action == "list-unbound":
        return _ownership_list_unbound(args, ownership)

    db = ((getattr(args, "db", None) or "").strip()) or None
    store = ownership.OwnershipStore(path=db)
    try:
        if action == "request":
            import uuid as _uuid

            key = str(getattr(args, "idempotency_key", "") or "").strip()
            key = key or f"cli-{_uuid.uuid4().hex}"
            request_id, token = store.request_binding(
                args.agent,
                args.owner,
                idempotency_key=key,
                ttl_seconds=int(getattr(args, "ttl_seconds", 600)),
            )
            request = store.get_request(request_id)
            print(
                json.dumps(
                    {
                        "request_id": request_id,
                        "claim_token": token,
                        "expires_at": request.expires_at if request is not None else "",
                        "idempotency_key": key,
                        "replay": not token,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            if token:
                print(
                    "⚠️ claim_token 只在这里出现一次（库里只有 sha256）；"
                    "确认要由目标 owner 本人执行："
                    f"shepherd ownership confirm {request_id} --owner <owner uid>",
                    file=sys.stderr,
                )
            return 0

        if action == "confirm":
            grants = [str(g).strip() for g in (getattr(args, "grant", None) or []) if str(g).strip()]
            binding = store.confirm(args.request_id, args.owner, initial_grants=grants)
            print(json.dumps(_ownership_binding_json(binding), ensure_ascii=False, sort_keys=True))
            return 0

        if action == "reject":
            request = store.reject(args.request_id, args.owner)
            print(
                json.dumps(
                    {
                        "request_id": request.request_id,
                        "agent_uid": request.agent_uid,
                        "target_owner_uid": request.target_owner_uid,
                        "status": request.status,
                        "decided_at": request.decided_at,
                        "decided_by": request.decided_by,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0

        if action == "revoke":
            binding = store.revoke(
                args.agent,
                args.by,
                "admin" if getattr(args, "admin", False) else "human",
                reason=str(getattr(args, "reason", "") or ""),
            )
            print(json.dumps(_ownership_binding_json(binding), ensure_ascii=False, sort_keys=True))
            return 0

        if action == "grants":
            wanted = getattr(args, "set", None)
            if wanted is None:
                binding = store.get_binding(args.agent)
                print(
                    json.dumps(
                        {
                            "agent_uid": args.agent,
                            "binding": None if binding is None else binding.status,
                            "revision": 0 if binding is None else int(binding.revision),
                            "grants": [
                                {"scope": g.scope, "acting_as": g.acting_as}
                                for g in store.list_grants(args.agent)
                            ],
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
                return 0
            actor = str(getattr(args, "by", "") or "").strip()
            if not actor:
                print("Error: --set 需要 --by <操作人 uid>（改授权必须留痕）", file=sys.stderr)
                return 2
            scopes = [s.strip() for s in str(wanted).split(",") if s.strip()]
            binding = store.set_grants(
                args.agent,
                actor,
                scopes,
                actor_kind="admin" if getattr(args, "admin", False) else "human",
            )
            print(
                json.dumps(
                    {
                        "agent_uid": args.agent,
                        "revision": int(binding.revision),
                        "grants": scopes,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0

        print(f"Error: unknown ownership action {action!r}", file=sys.stderr)
        return 2
    except ownership.OwnershipError as exc:
        print(f"✗ {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    finally:
        store.close()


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
    if args.command == "soul":
        return _handle_soul(args)
    if args.command == "ownership":
        return _handle_ownership(args)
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
