"""CLI entry point — read config, read stdin, run agent loop, print response.

Usage:
    echo "msg" | python -m shepherd.cli
    echo "msg" | python -m shepherd.cli --session mychat
    python -m shepherd.cli --list-sessions
    python -m shepherd.cli --listen-feishu
    python -m shepherd.cli curator run --user <id>
"""

from __future__ import annotations

import argparse, asyncio, os, sys
from pathlib import Path
import yaml

from .profile_cli import handle_command as profile_handle, register_subparser as profile_register
from .context.builder import ContextBuilder, AgentContext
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
        builder = ContextBuilder(
            backend=backend,
            db_path=get_memory_db_path(),
            skills_dir=skills_dir,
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
    cron_list = cron_sub.add_parser("list", help="List cron jobs")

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

    return p.parse_args()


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
        if args.cron_action == "list":
            from .cron.scheduler import _connect
            with _connect() as conn:
                jobs = conn.execute(
                    "SELECT id, name, job_type, schedule, status, next_run_at, last_run_at, run_count FROM cron_jobs ORDER BY id"
                ).fetchall()
            for job in jobs:
                print(f"  {job['id']:20s} {job['name']:20s} {job['schedule']:15s} {job['status']:8s} next={job['next_run_at'] or 'N/A'}")
            return 0
        print(f"Unknown cron action: {args.cron_action}")
        return 1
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
            gate = MemoryGate(_gate_llm, backend)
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
