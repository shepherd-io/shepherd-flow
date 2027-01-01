"""gateway 内 subagent worker（0.3.2 · #231-b/#231-c）：消费 ``kind=subagent`` 的 queued run。

Design: docs/design/agent-branches.md（§20 子智能体 worker · §21 executor 与
``worktree_isolation`` 开关）。

职责边界 · Boundaries
    - **同一 gateway 进程内的后台 worker**（daemon 线程 + 自己的 asyncio 循环，与
      ``cron/scheduler.py::start_cron_scheduler`` 同款启动形态）；不新增 systemd unit。
    - 只 claim ``kind=subagent`` 且 ``owner_profile == 当前 profile`` 的 run；
      **绝不碰 ``manual`` / ``cron``**（候选查询与 claim 前的双重校验都在这里）。
    - 消费已开放的 route：``reviewer`` / ``researcher``（只读）与 ``executor``
      （#231-c：可写文件 / 跑命令）。
    - 复用现有 lease（90s）/ heartbeat（30s）/ ``finish_attempt`` 与
      ``core/loop.py::agent_loop_outcome``；不新建调度器、不新增表 / 列 / 迁移。

执行闭环 · The loop
    1. 候选查询（只读）：本 profile 的 subagent run —— ``queued`` / ``interrupted``，
       或 ``running`` 但 active attempt 租约已过期（交给 ``claim_run`` 的惰性收尾
       + reclaim 逻辑接管；租约未过期的运行中 run 不会被碰）。
    2. ``claim_run``（CAS + 唯一 active attempt）⇒ 建 active attempt（lease 90s）。
    3. 从 ``run.prompt`` 事件取任务输入（唯一来源；``context_mode`` 只支持 ``spawn``）。
    4. 按 route + 冻结权限（``route_snapshot.permissions``）构造**显式白名单**工具
       注册表（默认拒绝）：白名单外的工具根本不在 registry 里 ⇒ 模型看不见；
       硬调 ⇒ 失败 + 留痕（``ToolCallRecord`` + 审计）。
    5. **执行作用域**（#231-c，``contextvars``，随 asyncio 任务 / 线程传播）：
       - 工作区锚点 = ``branch.workspace_ref``（绑了 branch 的 worktree run）或项目工程
         路径（无 worktree 的 executor run）；都没有 ⇒ 默认工作区；
       - 项目上下文**暂停**（不借用父会话「当前 Story」的项目绑定）；
       - **交互式审批暂停**：需要人类点头的调用直接拒绝（可恢复失败），不阻塞子 run
         （对齐 Hermes 的 ``subagent_auto_approve=false``）。
    6. 用 ``agent_loop_outcome`` 以**独立空白上下文**跑（不带父对话、不加载 profile
       SOUL、不注入技能目录）：system prompt 只描述子智能体角色与 route。
    7. 步骤边界（工具调用）写 ``run.progress``（只写步骤摘要，不写 CoT）；心跳每 30s
       续租；``interrupt_provider`` 在步骤边界检查 run 是否被取消 / 租约是否丢失。
    8. 收尾：
       - 成功 ⇒ ``run.result``（截断 8000，敏感模式检查）与 ``finish_attempt(succeeded)``
         在同一事务里落库；
       - 失败（异常 / 非正常退出 / 空结果 / 结果命中凭据模式）⇒ **不写结果**，
         ``finish_attempt(failed, error_code=..., error_summary=...)``；
       - 取消 ⇒ ``cancel_run`` 已写成事实（run/attempt 都是 cancelled 终态）⇒ worker
         只停手，**不写**任何终态；
       - 租约丢失（心跳 ``stale_attempt``）⇒ 旧 attempt 已无写权 ⇒ 停手，不写终态。
    9. **worktree 处置**（#231-c · 设计 §7，只对绑了 branch 的 run）：成功后无新
       commit 且工作树干净 ⇒ 回收 worktree + 分支置 ``discarded``；有改动 ⇒ **保留**
       分支（不自动合并，由父 agent / 其它任务 review + merge）。两种结果都写
       ``run.branch_outcome`` 事件（``kept`` / ``reclaimed``）。

工具白名单 · Tool whitelist（设计 §6 · 默认拒绝）
    - ``read``：``read_file`` / ``search_files`` / ``web_search``
      —— ``reviewer`` = 只读审阅（**不含** ``web_search``：route 描述是「读取与分析，
      不修改文件」，无联网语义）；``researcher`` = 只读调研（含 ``web_search``：
      描述明确写「检索资料与联网阅读」）；``executor`` 也保留 read 分子。
    - ``write``：``write_file`` / ``patch_tool``；``exec``：``terminal`` / ``process``
      —— 只属 ``executor`` route：只读 route 的白名单里没有它们。
    - 未分类 / 未知工具：不注入；``subagent`` 工具**不注册**（depth 还有服务端校验
      兜底：``create_subagent_run`` 对 depth>=1 的父 run 直接拒）。
    - **工作区围栏**（#231-c）：绑了 worktree 的 run，写类工具（``write_file`` /
      ``patch`` / ``terminal`` 的 ``workdir``）的目标路径必须在 worktree 内，越界
      ⇒ 直接拒绝（可恢复失败）；``classify_tool_risk`` 判为 ``dangerous`` 的命令
      同样直接拒绝（审批默认拒绝的执行面）。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_context as context_sel
from shepherd.flow import agent_run_lifecycle as lifecycle

logger = logging.getLogger("shepherd.gateway.subagent_worker")

# ── 常量（单一事实源 · 测试直接引用）────────────────────────────────────────

#: 后台线程名（gateway 启动日志与 journal 里可辨识）。
WORKER_THREAD_NAME = "subagent-worker"
#: 默认并发（与「同一父 run 最多 3 个活跃子 run」对齐 · 设计 §5.2）。
DEFAULT_CONCURRENCY = 3
#: 候选轮询间隔（秒）：只是空队列时的睡眠，不影响任务延迟上限。
DEFAULT_POLL_INTERVAL = 0.5
#: 心跳周期 = 生命周期同真源（30s 心跳 / 90s lease）。
HEARTBEAT_INTERVAL_S = lifecycle.HEARTBEAT_INTERVAL_MS / 1000.0
#: 当前切片**可消费**的 route（真源 = 生命周期层的公共 route 表）。
SUPPORTED_ROUTES: tuple[str, ...] = tuple(lifecycle.SUBAGENT_ROUTES)

#: route → 显式工具白名单（默认拒绝；不在表里 = 没有工具）。
ROUTE_TOOLS: dict[str, tuple[str, ...]] = {
    "reviewer": ("read_file", "search_files"),
    "researcher": ("read_file", "search_files", "web_search"),
    # #231-c：executor = read + write + exec（设计 §6 的三个权限分子）。
    "executor": (
        "read_file",
        "search_files",
        "web_search",
        "write_file",
        "patch_tool",
        "terminal",
        "process",
    ),
}

#: 权限分子 → 工具（设计 §6）：route 的冻结权限与 route 白名单取交集才生效。
PERMISSION_TOOLS: dict[str, frozenset[str]] = {
    "read": frozenset({"read_file", "search_files", "web_search"}),
    "write": frozenset({"write_file", "patch_tool"}),
    "exec": frozenset({"terminal", "process"}),
}

#: 稳定错误码（只增不改；设计 §8）。
CODE_PROMPT_MISSING = "subagent_prompt_missing"
CODE_EMPTY_RESULT = "subagent_empty_result"
CODE_EXECUTION_FAILED = "subagent_execution_failed"
CODE_RESULT_SECRET = "subagent_result_secret_detected"
#: #231-c：绑了 branch 的 run 找不到可用的 worktree（分支行缺失 / workspace_ref 空 /
#: 目录已被删）—— fail closed，绝不在「以为在 worktree 里」的情况下跑共享工作区。
CODE_BRANCH_WORKSPACE_MISSING = "subagent_branch_workspace_missing"
#: 未开放的 route（防御性：正常路径不 claim，不走这里）。
CODE_ROUTE_UNSUPPORTED = lifecycle.CODE_ROUTE_UNAVAILABLE
REASON_ROUTE_NOT_AVAILABLE = "route_not_available"

#: 步骤边界进度：agent loop 给的最小 reporter 接口。
_PROGRESS_TOOL_STEP_MAX = lifecycle.MAX_PROGRESS_STEP_LEN
_PROGRESS_SUMMARY_MAX = lifecycle.MAX_PROGRESS_SUMMARY_LEN

#: 子智能体系统提示（**fresh 上下文**：不加载 profile SOUL / 技能目录 / 父对话）。
#: 不写 provider / model / endpoint / key（设计 §6：不把内部字段带给模型）。
SUBAGENT_SYSTEM_PROMPT = """You are a subagent running ONE bounded, self-contained task for a parent agent.

Route: {route}
Role: {description}

Rules:
- Your context is fresh and isolated: you do not see the parent conversation or its history.
  Work only from the task prompt below.
{tool_policy}
- The final message you return is the deliverable: a concise, self-contained answer or findings
  that the parent agent can use directly. Do not include private reasoning traces or credentials.
- If the task cannot be completed with the tools you have, say so plainly instead of guessing.
"""

#: 只读 route 的工具说明（reviewer / researcher）。
READ_ONLY_TOOL_POLICY = (
    "- Your tools are read-only. You cannot modify files, run commands, send messages, "
    "or spawn other agents."
)
#: executor 的工具说明（#231-c：可写 / 可执行，但审批默认拒绝 + 工作区围栏）。
EXECUTOR_TOOL_POLICY = (
    "- You can read files, write/patch files, and run shell commands inside your workspace.\n"
    "- Actions that would need a human approval are DENIED automatically (fail closed): if a call\n"
    "  is refused, adapt your plan — do not retry waiting for approval, nobody will approve it.\n"
    "- Stay inside your workspace: paths outside it are refused.\n"
    "- You cannot send messages to people or spawn other agents."
)


def tool_policy_text(route: str) -> str:
    """route 对应的工具说明段（executor 与只读 route 的边界不同）。"""
    if str(route or "").strip() == "executor":
        return EXECUTOR_TOOL_POLICY
    return READ_ONLY_TOOL_POLICY


# ── flow.db 事务（不用 ``@contextmanager``：LifecycleError 是 frozen dataclass）──


def _flow_commands():
    """懒取 ``flow.commands``（复用它的 flow.db 路径解析：测试会改 ``flow_db.DB_PATH``）。"""
    from shepherd.flow import commands as flow_commands

    return flow_commands


class _FlowTx:
    """flow.db 的 ``BEGIN IMMEDIATE`` 事务（与 ``cron/agent_run_link.py`` 同款语义）。

    🔴 不能用 ``contextlib.contextmanager``：生成器式上下文管理器在异常离开 ``with``
    时会重设 ``exc.__traceback__``，而 :class:`LifecycleError` 是冻结 dataclass ⇒
    ``FrozenInstanceError`` 会把真实的判定码吞掉。

    ``LifecycleError`` 离开时**提交**已发生的判定写入（惰性过期 / attempt→stale /
    run→interrupted），与 ``flow/commands.py`` 同一语义；其它异常回滚。
    """

    def __enter__(self):
        conn = _flow_commands()._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
        except Exception:
            conn.close()
            raise
        self.conn = conn
        return conn

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> bool:
        conn = self.conn
        try:
            if exc is None or isinstance(exc, lifecycle.LifecycleError):
                conn.execute("COMMIT")
            else:
                try:
                    conn.execute("ROLLBACK")
                except Exception:  # pragma: no cover - 回滚失败无更好处置
                    logger.warning("subagent worker: flow.db 回滚失败", exc_info=True)
        finally:
            conn.close()
        return False


def _read_connection():
    """只读连接（每条候选查询自带连接：看得到别的事务已提交的新状态）。"""
    return _flow_commands()._connect()


# ── 路由 / 工具白名单 ────────────────────────────────────────────────────────


def allowed_tools(route: str, permissions: Iterable[str] = ()) -> tuple[str, ...]:
    """route + 冻结权限 ⇒ 生效工具名（**显式白名单 ∩ 权限分子**，默认拒绝）。

    - route 不在 :data:`ROUTE_TOOLS`（未知 / 未开放）⇒ ``()``（没有工具）；
    - 权限分子里没有 ``read``（或权限为空 / 缺字段）⇒ ``()``；
    - 顺序稳定（route 白名单顺序），便于断言与快照比对。
    """
    whitelist = ROUTE_TOOLS.get(str(route or "").strip())
    if not whitelist:
        return ()
    permitted: set[str] = set()
    for perm in permissions or ():
        permitted |= PERMISSION_TOOLS.get(str(perm or "").strip(), frozenset())
    return tuple(name for name in whitelist if name in permitted)


def _builtin_tool_defs() -> dict[str, dict[str, Any]]:
    """白名单里允许出现的**内置工具**定义（唯一来源：``shepherd.tools``）。"""
    from .. import tools as tools_pkg

    return {
        "read_file": tools_pkg.read_file,
        "search_files": tools_pkg.search_files_tool,
        "web_search": tools_pkg.web_search,
        # #231-c · executor 的写 / 执行分子（只读 route 的白名单里没有它们 ⇒ 不注册）
        "write_file": tools_pkg.write_file,
        "patch_tool": tools_pkg.patch_tool,
        "terminal": tools_pkg.terminal,
        "process": tools_pkg.process,
    }


#: 绑了 worktree 的 run 里**受工作区围栏约束**的工具 → 取哪个参数当目标路径。
#: ``terminal`` 的 ``workdir`` 是这个工具的 cwd（省略 = 工作区根，由 handler 钉住）。
WORKSPACE_FENCED_PARAMS: dict[str, str] = {
    "write_file": "path",
    "patch_tool": "path",
    "terminal": "workdir",
}


def _inside_workspace(path: Any, workspace_root: str) -> bool:
    """``path`` 是否落在 ``workspace_root`` 内（相对路径按 ``workspace_root`` 解析）。"""
    import os

    raw = str(path or "").strip()
    if not raw:
        return True  # 省略 ⇒ 由工具 handler 钉在工作区根/当前锚点
    root = os.path.realpath(os.path.expanduser(str(workspace_root)))
    candidate = raw if os.path.isabs(os.path.expanduser(raw)) else os.path.join(root, raw)
    resolved = os.path.realpath(os.path.expanduser(candidate))
    return resolved == root or resolved.startswith(root + os.sep)


def _fence_tool(
    name: str, definition: dict[str, Any], workspace_root: str
) -> dict[str, Any]:
    """给写类工具套上**工作区围栏 + 危险命令拒绝**（#231-c：worktree run 不得越界）。

    两道闸门都在 handler 之前（可恢复失败：返回一段工具结果文字，模型看得到、能改计划）：
      1. **围栏**：``WORKSPACE_FENCED_PARAMS`` 里的路径参数必须落在 ``workspace_root`` 内；
      2. **危险操作拒绝**（审批默认拒绝的执行面）：``approval.classify_tool_risk`` 判成
         ``dangerous`` 的调用直接拒绝（子智能体不等人点头）。
    拒绝**不发审批卡、不阻塞**：run 继续，模型拿到拒绝理由后自己决定下一步。
    """
    param_key = WORKSPACE_FENCED_PARAMS.get(name)
    original = definition.get("handler")
    if original is None:  # pragma: no cover - 内置工具定义必带 handler
        raise ValueError(f"{name}: 工具定义没有 handler，无法加围栏")

    async def fenced(**kwargs: Any) -> str:
        if param_key:
            target = kwargs.get(param_key)
            if not _inside_workspace(target, workspace_root):
                return (
                    f"[blocked] {name}: path {target!r} is outside this subagent's "
                    f"workspace; only paths inside the worktree are allowed."
                )
        try:
            from ..security.approval import RiskLevel, classify_tool_risk

            risk = classify_tool_risk(name, kwargs, workspace=workspace_root)
        except Exception:  # noqa: BLE001 - 判不出来 ⇒ fail closed（拒绝，不猜「安全」）
            return (
                f"[blocked] {name}: risk could not be classified in a subagent scope — "
                "denied (fail closed)."
            )
        if risk == RiskLevel.DANGEROUS:
            return (
                f"[blocked] {name}: this action requires human approval, which a subagent "
                "cannot obtain — denied (fail closed). Use a safer command."
            )
        return await original(**kwargs)

    wrapped = dict(definition)
    wrapped["handler"] = fenced
    return wrapped


def build_route_registry(
    route: str,
    permissions: Iterable[str] = (),
    *,
    workspace_root: str = "",
) -> Any:
    """按 route 权限构造**收窄后的工具注册表**（显式白名单，默认拒绝）。

    🔴 收窄是**结构性**的：「让它做不了」而不是「叫它别做」——
    白名单外的工具（``write_file`` / ``patch_tool`` / ``terminal`` / ``process`` /
    ``send_message`` / ``db_query`` / ``session_search`` / ``subagent`` / issue /
    project / cron …）**根本不注册** ⇒ ``get_schemas()`` 里不出现；硬调只拿到
    「未注册」失败回复并留痕（``ToolCallRecord`` + 审计）。

    ``workspace_root`` 非空 ⇒ 写类工具再套一层**工作区围栏 + 危险操作拒绝**
    （worktree 隔离的 run 不得写到 worktree 外；见 :func:`_fence_tool`）。
    """
    from ..tools.registry import ToolRegistry

    defs = _builtin_tool_defs()
    registry = ToolRegistry()
    for name in allowed_tools(route, permissions):
        definition = defs.get(name)
        if definition is not None:
            if workspace_root and name in WORKSPACE_FENCED_PARAMS:
                definition = _fence_tool(name, definition, workspace_root)
            registry.register(definition)
    return registry


def build_fresh_context(route: str, description: str = "") -> Any:
    """子 run 的**独立空白上下文**（spawn / fresh）：只带子智能体系统提示，无父对话。"""
    from ..context.builder import AgentContext

    text = SUBAGENT_SYSTEM_PROMPT.format(
        route=str(route or ""),
        description=str(description or ""),
        tool_policy=tool_policy_text(route),
    )
    return AgentContext(system_parts=[text], messages=[])


def build_run_config(
    profile: str, llm_model: str = "", *, base: dict[str, Any] | None = None
) -> dict[str, Any]:
    """子 run 的合并配置：profile 合并配置 + **冻结快照的模型**（route 的 ``llm_model``）。

    ``base`` 给出时不再读盘（测试 / 调用方已加载配置）；否则
    ``config_loader.load_profile_config(profile)``。route 快照是冻结事实 ⇒ 模型
    取 ``run.llm_model``（create 时已按 route 解析），不改其他配置键。
    """
    if base is None:
        from ..config_loader import load_profile_config

        base = load_profile_config(profile)
    merged = copy.deepcopy(base or {})
    model_name = str(llm_model or "").strip()
    if model_name:
        model_section = dict(merged.get("model") or {})
        model_section["default"] = model_name
        merged["model"] = model_section
    return merged


# ── 任务 / 回调面 ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SubagentJob:
    """一条已 claim 的 subagent run 的执行事实（交给 runner 的输入）。"""

    run_id: str
    attempt_id: str
    owner_uid: str
    owner_profile: str
    route: str
    route_description: str
    prompt: str
    permissions: tuple[str, ...]
    llm_model: str
    llm_provider: str = ""
    context_mode: str = "spawn"
    #: #231-c：worktree 隔离的 run 绑的分支（无 ⇒ 共享工作区执行）。
    branch_id: str = ""
    #: #231-c：执行作用域的工作区锚点 —— ``branch.workspace_ref``（worktree run）
    #: 或项目工程路径（无 worktree 的 executor run）；空 ⇒ 默认工作区。
    workspace_root: str = ""
    project_id: str = ""


@dataclass
class RunnerResult:
    """runner 的返回（失败/异常出口带 ``exit_reason``；注入的 runner 可直接返回 str）。"""

    text: str = ""
    exit_reason: str = "completed"


class RunHooks:
    """worker 交给 runner 的回调面：步骤边界进度 + 取消 / 租约判定。

    runner（默认的 agent loop 或测试替身）在**步骤边界**调用：

    - :meth:`progress` —— 写 ``run.progress``（只写步骤摘要，不写 CoT）；
    - :meth:`interrupt_reason` —— 作为 ``interrupt_provider`` 传给 agent loop：
      非空 = 立即在检查点退出；``cancelled`` = 父 run 取消了；``lease_lost`` =
      本 attempt 的租约丢了（别人已接管）。
    """

    #: 取消检查的缓存窗口（秒）：步骤边界上避免每次工具调都打 DB。
    _STATUS_CACHE_TTL = 0.2

    def __init__(
        self,
        worker: "SubagentWorker",
        job: SubagentJob,
    ) -> None:
        self._worker = worker
        self.job = job
        self._lease_lost = False
        self._status_cache: str | None = None
        self._status_checked_at = 0.0

    # ── 进度 ──
    def progress(self, step: str, summary: str, percent: Any = None) -> None:
        """写一条 ``run.progress``（失败 / 命中凭据模式 ⇒ 静默跳过，进度绝不影响 run）。"""
        self._worker.write_progress(self.job, step=step, summary=summary, percent=percent)

    # ── 租约 ──
    def mark_lease_lost(self) -> None:
        """心跳发现 ``stale_attempt`` ⇒ 本 attempt 已无写权。"""
        self._lease_lost = True

    @property
    def lease_lost(self) -> bool:
        return self._lease_lost

    # ── 取消 ──
    def run_status(self, *, fresh: bool = False) -> str:
        """当前 run 状态（短缓存；读不到 ⇒ 空串）。"""
        now = time.monotonic()
        if (
            fresh
            or self._status_cache is None
            or (now - self._status_checked_at) >= self._STATUS_CACHE_TTL
        ):
            run = self._worker.read_run(self.job.run_id)
            self._status_cache = str(run.get("status") or "") if run else ""
            self._status_checked_at = now
        return self._status_cache or ""

    def cancelled(self) -> bool:
        return self.run_status() == "cancelled"

    def interrupt_reason(self) -> str | None:
        """步骤边界的中断原因（``None`` = 继续跑）。"""
        if self._lease_lost:
            return "lease_lost"
        if self.cancelled():
            return "cancelled"
        return None


class StepReporter:
    """最小 reporter：把 agent loop 的步骤边界（工具调用）落成 ``run.progress``。

    只实现 agent loop 真正调用的两个方法（``tool_called`` / ``tool_done``）；
    摘要只写「工具名 + 成败 + 耗时」——不写参数、不写工具输出、不写 CoT。
    """

    def __init__(self, hooks: RunHooks) -> None:
        self._hooks = hooks

    def tool_called(
        self, name: str, params: Any = None, *, force: bool = False, call_id: str = ""
    ) -> None:
        step = _clip(f"tool:{name}", _PROGRESS_TOOL_STEP_MAX)
        self._hooks.progress(step, _clip(f"calling {name}", _PROGRESS_SUMMARY_MAX))

    def tool_done(
        self,
        name: str,
        params: Any = None,
        *,
        elapsed_ms: float = 0.0,
        result: Any = "",
        force: bool = False,
        call_id: str = "",
    ) -> None:
        from ..tools.registry import detect_failure_text

        try:
            failed = bool(detect_failure_text(result))
        except Exception:  # pragma: no cover - 归类层坏掉不得影响进度
            failed = False
        status = "failed" if failed else "ok"
        summary = _clip(f"{name} {status} ({int(elapsed_ms)}ms)", _PROGRESS_SUMMARY_MAX)
        self._hooks.progress(_clip(f"tool:{name}:done", _PROGRESS_TOOL_STEP_MAX), summary)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _worktree_state(path: str) -> tuple[bool, str]:
    """读 worktree 的 ``(dirty, head_commit)``（#231-c · 成功后处置分支的判据）。

    读不出来（目录不在 / git 报错）⇒ 保守地当 ``dirty=True`` —— 宁可保留分支，
    绝不把可能有改动的分支回收掉。
    """
    import subprocess

    worktree = str(path or "").strip()
    if not worktree or not os.path.isdir(worktree):
        return True, ""
    head = ""
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if rev.returncode == 0:
            head = rev.stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if status.returncode != 0:
            return True, head
        return bool(status.stdout.strip()), head
    except Exception:  # noqa: BLE001 - 判不出来 ⇒ 当「有改动」保守处理
        return True, head


def _default_runner_factory() -> Callable[[SubagentJob, RunHooks], Awaitable[Any]]:
    """默认 runner：用现有 agent loop 以独立空白上下文跑子 run。

    本 run 的 run context 就绑在 **这里**（GitHub #610 · ``tools/subagent.py::
    run_context_scope``）：真正驱动 agent loop 的地方才绑 ``job.run_id`` /
    ``job.owner_uid``（身份来自已 claim 的 run 行，绝不取模型入参）。当前 depth 规则
    禁止子 run 再派子 run（服务端 ``subagent_depth_exceeded`` 兜底，工具面也不注册
    ``subagent``）⇒ 绑定是 future-proof，**不**放开 depth。
    """

    async def _run(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        from ..core.loop import agent_loop_outcome
        from ..tools.subagent import run_context_scope

        config = build_run_config(job.owner_profile, job.llm_model)
        # #231-c：绑了 branch 的 run ⇒ 写类工具套工作区围栏（不得写到 worktree 外）。
        registry = build_route_registry(
            job.route,
            job.permissions,
            workspace_root=job.workspace_root if job.branch_id else "",
        )
        ctx = build_fresh_context(job.route, job.route_description)
        # 身份来自已 claim 的 run 行；缺任一 ⇒ 不绑上下文（保持 fail closed）。
        run_scope = (
            run_context_scope(
                run_id=job.run_id,
                owner_uid=job.owner_uid,
                owner_profile=job.owner_profile,
                project_id=job.project_id or None,
            )
            if job.run_id and job.owner_uid
            else nullcontext()
        )
        with run_scope:
            outcome = await agent_loop_outcome(
                job.prompt,
                config,
                registry=registry,
                ctx=ctx,
                reporter=StepReporter(hooks),
                profile=job.owner_profile or None,
                session_id="",
                interrupt_provider=hooks.interrupt_reason,
            )
        return RunnerResult(text=str(outcome.text or ""), exit_reason=str(outcome.exit_reason))

    return _run


def make_worker_id(profile: str) -> str:
    """稳定 ``worker_id``：profile + pid + 随机后缀（同一 worker 实例全程不变）。"""
    return f"subagent:{profile or 'default'}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


# ── worker ──────────────────────────────────────────────────────────────────


class SubagentWorker:
    """gateway 内 subagent worker（只读 route 闭环 · #231-b）。

    Args:
        profile: 归属 profile（只 claim ``owner_profile == profile`` 的 subagent run）。
        worker_id: 稳定 worker 标识；缺省 :func:`make_worker_id`。
        max_concurrent: 并发上限（默认 3，与同一父 run 最多 3 个活跃子 run 对齐）。
        poll_interval: 空队列轮询间隔（秒）。
        heartbeat_interval: 心跳周期（秒，默认 30s / lease 90s）。
        runner: 可替换执行体 ``async (job, hooks) -> str | RunnerResult``；
            缺省用现有 agent loop（:func:`_default_runner_factory`）。
        clock: ``() -> now_ms``（测试注入时钟；缺省 ``time.time()*1000``）。
    """

    def __init__(
        self,
        profile: str,
        *,
        worker_id: str = "",
        max_concurrent: int = DEFAULT_CONCURRENCY,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_S,
        runner: Callable[[SubagentJob, RunHooks], Awaitable[Any]] | None = None,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self.profile = str(profile or "").strip()
        self.worker_id = str(worker_id or "").strip() or make_worker_id(self.profile)
        self.max_concurrent = max(1, int(max_concurrent or DEFAULT_CONCURRENCY))
        self.poll_interval = max(0.01, float(poll_interval or DEFAULT_POLL_INTERVAL))
        self.heartbeat_interval = max(0.01, float(heartbeat_interval or HEARTBEAT_INTERVAL_S))
        self._runner = runner or _default_runner_factory()
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._tasks: dict[str, asyncio.Task] = {}
        self._stop_event: asyncio.Event | None = None
        self._loop_task: asyncio.Task | None = None
        #: 最近一次 ``run_once`` / ``tick`` 的结果（排障 / 测试可读）。
        self.last_claimed: list[str] = []

    # ── 基础读取 ──

    def now_ms(self) -> int:
        return int(self._clock())

    def read_run(self, run_id: str) -> dict[str, Any] | None:
        """只读当前 run 行（每次新连接 ⇒ 看得到已提交的新状态）。"""
        try:
            conn = _read_connection()
        except Exception as exc:  # pragma: no cover - 库不可用 ⇒ 当作读不到
            logger.debug("subagent worker: flow.db 不可用: %s", exc)
            return None
        try:
            return store.get_run(conn, str(run_id or ""))
        except Exception as exc:  # pragma: no cover - 读失败按读不到处理
            logger.debug("subagent worker: 读 run=%s 失败: %s", run_id, exc)
            return None
        finally:
            conn.close()

    # ── 候选查询（只读）──

    def candidate_run_ids(self, *, limit: int = 10) -> list[str]:
        """本 profile 可 claim 的 subagent run（新 → 旧顺序由时间戳升序控制：先到先得）。

        条件（全部来自 DB 事实，不看模型输入）：

        - ``kind = 'subagent'``（**绝不碰** ``manual`` / ``cron``）；
        - ``owner_profile = 本 worker 的 profile``；
        - 状态 ∈ ``queued`` / ``interrupted``，或 ``running`` 但 active attempt
          租约已过期（交给 ``claim_run`` 的惰性收尾 + reclaim）；
        - ``role`` ∈ 已开放的只读 route（``reviewer`` / ``researcher``）——
          ``executor`` 留在队列里等 #231-c。
        """
        now = self.now_ms()
        conn = _read_connection()
        try:
            rows = conn.execute(
                """
                SELECT r.run_id AS run_id
                  FROM agent_runs r
                  LEFT JOIN agent_attempts a
                         ON a.attempt_id = r.active_attempt_id
                 WHERE r.kind = ?
                   AND r.owner_profile = ?
                   AND r.status IN ('queued', 'interrupted', 'running')
                   AND (
                        r.status IN ('queued', 'interrupted')
                        OR (r.status = 'running'
                            AND (a.lease_expires_at_ms IS NULL
                                 OR a.lease_expires_at_ms <= ?))
                   )
                 ORDER BY r.created_at_ms ASC, r.run_id ASC
                 LIMIT ?
                """,
                (lifecycle.SUBAGENT_KIND, self.profile, now, max(1, int(limit)) * 3),
            ).fetchall()
        finally:
            conn.close()
        out: list[str] = []
        for row in rows:
            run_id = str(row["run_id"] if hasattr(row, "keys") else row[0])
            run = self.read_run(run_id)
            if run is None:
                continue
            if str(run.get("role") or "") not in SUPPORTED_ROUTES:
                continue
            if not str(run.get("parent_run_id") or "").strip():
                continue
            out.append(run_id)
            if len(out) >= max(1, int(limit)):
                break
        return out

    # ── claim ──

    def claim(self, run_id: str) -> SubagentJob | None:
        """claim 一条候选 run（claim 前再次校验 kind / owner_profile / status）。

        返回 :class:`SubagentJob`；已被别人领走 / 不再可领 / 不属于本 profile ⇒
        ``None``（不抛错；下一轮再看）。``executor`` 等未开放 route 一律 ``None``。
        """
        stamp = self.now_ms()
        with _FlowTx() as conn:
            run = store.get_run(conn, str(run_id or ""))
            if run is None:
                return None
            if str(run.get("kind") or "") != lifecycle.SUBAGENT_KIND:
                return None
            if str(run.get("owner_profile") or "") != self.profile:
                return None
            if str(run.get("status") or "") not in lifecycle.RUN_CLAIMABLE_STATUSES and str(
                run.get("status") or ""
            ) != "running":
                return None
            role = str(run.get("role") or "")
            if role not in SUPPORTED_ROUTES:
                return None
            owner_uid = str(run.get("owner_uid") or "")
            if not owner_uid:
                return None
            try:
                claimed = lifecycle.claim_run(
                    conn,
                    viewer_uid=owner_uid,
                    run_id=str(run["run_id"]),
                    worker_id=self.worker_id,
                    provider="native",
                    now_ms=stamp,
                )
            except lifecycle.LifecycleError as exc:
                # already_claimed（别人抢到）/ already_terminal / invalid_transition
                # ⇒ 不是错误，本轮跳过；惰性过期等已发生的写入由 _FlowTx 提交。
                logger.info(
                    "subagent worker: skip run=%s (%s)", run.get("run_id"), exc.code
                )
                return None
            run_after = claimed["run"]
            attempt_id = str(claimed["attempt"]["attempt_id"])
            prompt_payload = lifecycle.read_run_prompt(conn, str(run["run_id"])) or {}
            snapshot = run_after.get("route_snapshot") or {}
            if not isinstance(snapshot, dict):
                snapshot = {}
            # #231-c · 执行作用域：worktree 隔离的 run 锚到 branch.workspace_ref；
            # 没有 branch 的 executor run 锚到项目工程路径（共享工作区，父 agent 的
            # 真实工作目录）。都缺 ⇒ 空（默认工作区）。
            project_id = str(run_after.get("project_id") or "").strip()
            branch_id, workspace_root = self._resolve_execution_workspace(
                conn, run_after, route=role, project_id=project_id
            )
            return SubagentJob(
                run_id=str(run_after["run_id"]),
                attempt_id=attempt_id,
                owner_uid=owner_uid,
                owner_profile=self.profile,
                route=role,
                route_description=str(snapshot.get("description") or ""),
                prompt=str(prompt_payload.get("prompt") or ""),
                permissions=tuple(str(p) for p in (snapshot.get("permissions") or ())),
                llm_model=str(run_after.get("llm_model") or snapshot.get("llm_model") or ""),
                llm_provider=str(
                    run_after.get("llm_provider") or snapshot.get("llm_provider") or ""
                ),
                context_mode=str(
                    prompt_payload.get("context_mode")
                    or run_after.get("context_mode")
                    or ""
                ),
                branch_id=branch_id,
                workspace_root=workspace_root,
                project_id=project_id,
            )

    def _resolve_execution_workspace(
        self,
        conn: Any,
        run: dict[str, Any],
        *,
        route: str,
        project_id: str,
    ) -> tuple[str, str]:
        """run 行 → ``(branch_id, workspace_root)``（#231-c · 执行作用域锚点）。

        - 绑了 ``branch_id`` ⇒ 锚到 ``branch.workspace_ref``（worktree 路径）；分支行
          缺失 / ``workspace_ref`` 为空 ⇒ 空串（``execute`` 会 fail closed）。
        - 没有 ``branch_id`` 的 ``executor`` run ⇒ 锚到项目工程路径（共享工作区）：
          父 agent 在该项目的真实工作目录就是这里。项目不是工程型 / 路径不可解析
          ⇒ 空串（退回默认工作区，只影响「相对路径起点」，不涉及隔离承诺）。
        - 只读 route 不设锚点（读文件走 ``read_file`` 自己的解析）。
        """
        from shepherd.flow import agent_branch_workspace as workspace_mod

        branch_id = str(run.get("branch_id") or "").strip()
        if branch_id:
            try:
                branch = store.get_branch(conn, branch_id) or {}
            except Exception:  # noqa: BLE001 - 读不到分支 ⇒ 当缺失（execute 会 fail closed）
                branch = {}
            return branch_id, str(branch.get("workspace_ref") or "").strip()
        if route == "executor" and project_id:
            try:
                return "", workspace_mod.resolve_project_repo(conn, project_id)
            except Exception as exc:  # noqa: BLE001 - 非工程项目 / 无路径 ⇒ 默认工作区
                logger.debug(
                    "subagent worker: project=%s has no resolvable repo (%s); "
                    "falling back to default workspace anchor",
                    project_id,
                    exc,
                )
        return "", ""

    # ── 进度 ──

    def write_progress(
        self, job: SubagentJob, *, step: str, summary: str, percent: Any = None
    ) -> None:
        """写 ``run.progress``（步骤摘要；失败 / 命中凭据模式 ⇒ 跳过，进度绝不影响 run）。"""
        try:
            with _FlowTx() as conn:
                lifecycle.record_progress(
                    conn,
                    viewer_uid=job.owner_uid,
                    run_id=job.run_id,
                    attempt_id=job.attempt_id,
                    step=step,
                    summary=summary,
                    percent=percent,
                    now_ms=self.now_ms(),
                )
        except Exception as exc:  # noqa: BLE001 - 进度是旁路，绝不中断执行
            logger.debug("subagent worker: run=%s progress skipped: %s", job.run_id, exc)

    # ── 收尾 ──

    def _finish_failed(self, job: SubagentJob, code: str, summary: str) -> None:
        """失败收尾：**不写结果**，``finish_attempt(failed, error_code=...)``。"""
        try:
            with _FlowTx() as conn:
                lifecycle.finish_attempt(
                    conn,
                    viewer_uid=job.owner_uid,
                    run_id=job.run_id,
                    attempt_id=job.attempt_id,
                    status="failed",
                    error_code=str(code or CODE_EXECUTION_FAILED),
                    error_summary=str(summary or "")[:500],
                    now_ms=self.now_ms(),
                )
        except lifecycle.LifecycleError as exc:
            # stale_attempt（被接管 / 已终态 / 租约过期）⇒ 本 attempt 已无写权，不覆盖。
            logger.info(
                "subagent worker: finish(failed) refused for run=%s (%s)",
                job.run_id,
                exc.code,
            )
        except Exception:  # pragma: no cover - 库写失败只能留日志（等 lease 过期回收）
            logger.exception("subagent worker: finish(failed) failed for run=%s", job.run_id)

    def _finish_succeeded(self, job: SubagentJob, text: str) -> str:
        """成功收尾：``run.result`` + ``finish_attempt(succeeded)`` **同一事务**落库。

        🔴 ``record_run_result`` 是**无闸门**的 append-only helper（设计 §18 的
        ``record_run_result`` / ``read_run_result`` 就是裸事件追加）——如果先追加
        结果再 ``finish_attempt``，被 reclaim 的旧 attempt 会先写进一条 ``run.result``
        才被 ``finish_attempt`` 拒掉，而 :func:`read_run_result` 取的是**最新**一条 ⇒
        结果被旧 attempt 覆盖。所以这里**先用** :func:`heartbeat_run` 过同一道
        ``_require_live_attempt`` 闸门（验 active / run 未终态 / 租约未过期，顺带
        续租，无副作用），它抛 ``stale_attempt`` 就一个字节都不写。

        Returns:
            ``"succeeded"``（已写成终态）/ ``"stale_attempt"``（无写权，什么都没写）/
            ``"error"``（库写失败）。
        """
        try:
            with _FlowTx() as conn:
                lifecycle.heartbeat_run(
                    conn,
                    viewer_uid=job.owner_uid,
                    run_id=job.run_id,
                    attempt_id=job.attempt_id,
                    now_ms=self.now_ms(),
                )
                lifecycle.record_run_result(
                    conn,
                    job.run_id,
                    text,
                    actor_uid=job.owner_uid,
                    now_ms=self.now_ms(),
                )
                lifecycle.finish_attempt(
                    conn,
                    viewer_uid=job.owner_uid,
                    run_id=job.run_id,
                    attempt_id=job.attempt_id,
                    status="succeeded",
                    now_ms=self.now_ms(),
                )
            return "succeeded"
        except lifecycle.LifecycleError as exc:
            # stale_attempt（被接管 / 已终态 / 租约过期）⇒ 本 attempt 已无写权。
            logger.info(
                "subagent worker: finish(succeeded) refused for run=%s (%s)",
                job.run_id,
                exc.code,
            )
            return "stale_attempt"
        except Exception:  # pragma: no cover
            logger.exception("subagent worker: finish(succeeded) failed for run=%s", job.run_id)
            return "error"

    # ── 心跳 ──

    async def _heartbeat_loop(self, job: SubagentJob, hooks: RunHooks) -> None:
        """每 ``heartbeat_interval``（30s）续租；``stale_attempt`` ⇒ 标记 lease_lost 并退出。"""
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            if hooks.lease_lost:
                return
            try:
                with _FlowTx() as conn:
                    lifecycle.heartbeat_run(
                        conn,
                        viewer_uid=job.owner_uid,
                        run_id=job.run_id,
                        attempt_id=job.attempt_id,
                        now_ms=self.now_ms(),
                    )
            except lifecycle.LifecycleError as exc:
                if exc.code == lifecycle.CODE_STALE_ATTEMPT:
                    hooks.mark_lease_lost()
                    logger.warning(
                        "subagent worker: lease lost for run=%s attempt=%s (%s)",
                        job.run_id,
                        job.attempt_id,
                        exc.message,
                    )
                    return
                logger.warning(
                    "subagent worker: heartbeat rejected for run=%s: %s",
                    job.run_id,
                    exc.code,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 抖动不杀心跳；下次再试
                logger.warning("subagent worker: heartbeat error for run=%s: %s", job.run_id, exc)

    # ── 执行 ──

    # ── 执行作用域（#231-c）──

    def _enter_execution_scope(self, job: SubagentJob) -> dict[str, Any]:
        """进入执行作用域：工作区锚点 + 暂停项目上下文 + 暂停交互式审批。

        三个都是 ``contextvars``（随 asyncio 任务 / 线程传播），**不改进程环境变量** ——
        gateway 里多个 worker 并发跑在同一进程，进程级 env 会串号。

        父 run 上下文（GitHub #610）**不**在这里绑：见 :func:`_default_runner_factory`
        —— 只有真正驱动 agent loop 的 runner 才绑本 run 的身份，测试替身 runner 不绑，
        这样「父回合自己的上下文」在测试里可以照常模拟父方取消。
        """
        from ..paths import set_run_workspace_override
        from ..security.self_guard import suppress_approval_requests
        from shepherd.flow import project_context as _project_context

        tokens: dict[str, Any] = {
            "workspace": None,
            "project_scope": _project_context.suspend_project_scope(),
            "approval": suppress_approval_requests(),
        }
        if job.workspace_root:
            tokens["workspace"] = set_run_workspace_override(job.workspace_root)
        return tokens

    def _exit_execution_scope(self, tokens: dict[str, Any]) -> None:
        """退出执行作用域（成对；顺序反过来还原）。"""
        from ..paths import reset_run_workspace_override
        from ..security.self_guard import restore_approval_requests
        from shepherd.flow import project_context as _project_context

        try:
            if tokens.get("workspace") is not None:
                reset_run_workspace_override(tokens["workspace"])
            _project_context.restore_project_scope(tokens["project_scope"])
            restore_approval_requests(tokens["approval"])
        except Exception:  # pragma: no cover - 还原失败只留日志
            logger.warning("subagent worker: exit execution scope failed", exc_info=True)

    # ── worktree 处置（#231-c · 设计 §7）──

    def _settle_branch_after_success(self, job: SubagentJob) -> dict[str, Any] | None:
        """成功后处置 worktree：干净且无新 commit ⇒ 回收；有改动 ⇒ 保留（不自动合并）。

        回收 = ``worktree remove`` + 删 git 分支 + 分支行置 ``discarded``。
        保留 = 什么都不删，只记 ``run.branch_outcome``（``outcome="kept"``）。
        任何一步出问题 ⇒ 保守地 **保留** 分支（绝不把有改动的分支删掉）。
        """
        if not job.branch_id:
            return None
        from shepherd.flow import agent_branch_workspace as workspace_mod

        try:
            with _FlowTx() as conn:
                branch = store.get_branch(conn, job.branch_id) or {}
                if not branch:
                    logger.warning(
                        "subagent worker: branch=%s row missing after success (run=%s)",
                        job.branch_id,
                        job.run_id,
                    )
                    return {"branch_id": job.branch_id, "outcome": "missing"}
                worktree = str(branch.get("workspace_ref") or "").strip()
                dirty, head = _worktree_state(worktree)
                baseline = str(branch.get("base_snapshot_commit") or "").strip()
                has_new_commits = bool(head) and bool(baseline) and head != baseline
                outcome = "kept"
                if not dirty and not has_new_commits and worktree:
                    try:
                        repo_root = workspace_mod.git_repo_root(
                            workspace_mod.resolve_project_repo(conn, branch.get("project_id"))
                        )
                        workspace_mod.remove_worktree(repo_root, worktree, branch_id=job.branch_id)
                        store.update_branch(
                            conn,
                            job.branch_id,
                            expected_version=int(branch["version"]),
                            state="discarded",
                            now_ms=self.now_ms(),
                            commit=False,
                        )
                        outcome = "reclaimed"
                    except Exception:  # noqa: BLE001 - 回收失败 ⇒ 保留（不丢改动）
                        logger.warning(
                            "subagent worker: reclaim worktree failed for branch=%s",
                            job.branch_id,
                            exc_info=True,
                        )
                payload = {
                    "branch_id": job.branch_id,
                    "outcome": outcome,
                    "head_commit": head,
                    "dirty": dirty,
                }
                lifecycle.record_run_branch_outcome(
                    conn,
                    job.run_id,
                    branch_id=job.branch_id,
                    outcome=outcome,
                    head_commit=head,
                    dirty=dirty,
                    actor_uid=job.owner_uid,
                    now_ms=self.now_ms(),
                )
                return payload
        except Exception:  # noqa: BLE001 - 处置是旁路：记账失败不得改写 run 的终态
            logger.exception(
                "subagent worker: branch settlement failed for run=%s branch=%s",
                job.run_id,
                job.branch_id,
            )
            return {"branch_id": job.branch_id, "outcome": "error"}

    async def execute(self, job: SubagentJob) -> dict[str, Any]:
        """执行一条已 claim 的 run，返回执行结局（测试 / 排障可读）。"""
        hooks = RunHooks(self, job)
        # ① claim 后的前置闸门（不猜、不静默降级）
        if not job.prompt.strip():
            self._finish_failed(job, CODE_PROMPT_MISSING, "run.prompt 缺失或为空")
            return {"run_id": job.run_id, "outcome": "failed", "error_code": CODE_PROMPT_MISSING}
        if job.context_mode and job.context_mode != context_sel.MODE_SPAWN:
            code = lifecycle.CODE_SUBAGENT_CONTEXT_MODE_UNSUPPORTED
            self._finish_failed(job, code, f"context_mode={job.context_mode} 不支持（只支持 spawn）")
            return {"run_id": job.run_id, "outcome": "failed", "error_code": code}
        if job.route not in SUPPORTED_ROUTES:
            self._finish_failed(
                job,
                CODE_ROUTE_UNSUPPORTED,
                f"route={job.route} 尚未开放（{REASON_ROUTE_NOT_AVAILABLE}）",
            )
            return {"run_id": job.run_id, "outcome": "failed", "error_code": CODE_ROUTE_UNSUPPORTED}
        # #231-c：绑了 branch 的 run 必须在自己的 worktree 里执行 —— worktree 不在了
        # 就 fail closed，绝不「以为在 worktree 里」跑共享工作区。
        if job.branch_id and not (
            job.workspace_root and os.path.isdir(job.workspace_root)
        ):
            self._finish_failed(
                job,
                CODE_BRANCH_WORKSPACE_MISSING,
                f"branch={job.branch_id} 的 worktree 不可用: "
                f"{job.workspace_root or '(workspace_ref 为空)'}",
            )
            return {
                "run_id": job.run_id,
                "outcome": "failed",
                "error_code": CODE_BRANCH_WORKSPACE_MISSING,
            }

        self.write_progress(
            job,
            step="started",
            summary=f"route={job.route} prompt_chars={len(job.prompt)}"
            + (f" branch={job.branch_id}" if job.branch_id else ""),
            percent=0,
        )
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(job, hooks), name=f"subagent-hb:{job.run_id}"
        )
        scope_tokens = self._enter_execution_scope(job)
        try:
            try:
                raw = await self._runner(job, hooks)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 执行体异常 ⇒ 失败收尾（不写结果）
                self._finish_failed(
                    job, CODE_EXECUTION_FAILED, f"{type(exc).__name__}: {exc}"[:500]
                )
                return {
                    "run_id": job.run_id,
                    "outcome": "failed",
                    "error_code": CODE_EXECUTION_FAILED,
                }
            result = _coerce_runner_result(raw)

            # ② 取消 / 租约丢失：不写任何终态（取消由 cancel_run 写成事实；租约丢失 = 已被接管）
            status = hooks.run_status(fresh=True)
            if status == "cancelled":
                return {"run_id": job.run_id, "outcome": "cancelled"}
            if hooks.lease_lost:
                return {"run_id": job.run_id, "outcome": "lease_lost"}

            # ③ 结果闸门：非正常退出 / 空结果 / 凭据模式 ⇒ failed，**不写结果**
            exit_reason = str(result.exit_reason or "")
            if exit_reason != "completed":
                code = (
                    CODE_EMPTY_RESULT
                    if exit_reason == "empty_content"
                    else CODE_EXECUTION_FAILED
                )
                self._finish_failed(job, code, f"exit_reason={exit_reason}")
                return {"run_id": job.run_id, "outcome": "failed", "error_code": code}
            text = str(result.text or "").strip()
            if not text:
                self._finish_failed(job, CODE_EMPTY_RESULT, "final answer was empty")
                return {"run_id": job.run_id, "outcome": "failed", "error_code": CODE_EMPTY_RESULT}
            snippet = text[: lifecycle.MAX_RUN_RESULT_CHARS]
            secret_hit = context_sel.detect_secret_pattern(snippet)
            if secret_hit:
                self._finish_failed(
                    job,
                    CODE_RESULT_SECRET,
                    f"result matched secret pattern: {secret_hit}",
                )
                return {"run_id": job.run_id, "outcome": "failed", "error_code": CODE_RESULT_SECRET}

            # ④ 成功：结果 + 终态同事务（被 reclaim 的旧 attempt 会被拒 ⇒ 如实报 stale）
            finished = self._finish_succeeded(job, snippet)
            if finished != "succeeded":
                return {"run_id": job.run_id, "outcome": finished}
            # ⑤ #231-c：worktree run 的分支处置（干净无 commit ⇒ 回收；有改动 ⇒ 保留）
            outcome_payload = self._settle_branch_after_success(job)
            result_payload: dict[str, Any] = {"run_id": job.run_id, "outcome": "succeeded"}
            if job.branch_id:
                result_payload["branch_id"] = job.branch_id
            if outcome_payload is not None:
                result_payload["branch_outcome"] = outcome_payload.get("outcome", "")
            return result_payload
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._exit_execution_scope(scope_tokens)

    # ── 调度（gateway 内后台循环）──

    def _reap(self) -> None:
        for run_id, task in list(self._tasks.items()):
            if task.done():
                self._tasks.pop(run_id, None)
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
                except Exception:  # pragma: no cover - execute 自身已兜底
                    logger.exception("subagent worker: task for run=%s crashed", run_id)

    def claim_available(self, *, free_slots: int) -> list[SubagentJob]:
        """claim 至多 ``free_slots`` 条候选；返回已 claim 的 job 列表。"""
        jobs: list[SubagentJob] = []
        if free_slots <= 0:
            return jobs
        for run_id in self.candidate_run_ids(limit=free_slots):
            if len(jobs) >= free_slots:
                break
            job = self.claim(run_id)
            if job is None:
                continue
            jobs.append(job)
        return jobs

    def tick(self) -> list[asyncio.Task]:
        """一个非阻塞调度步：回收已完成任务 → 用空余并发槽 claim 并起后台任务。"""
        self._reap()
        free = self.max_concurrent - len(self._tasks)
        jobs = self.claim_available(free_slots=free)
        started: list[asyncio.Task] = []
        for job in jobs:
            task = asyncio.create_task(
                self.execute(job), name=f"subagent-run:{job.run_id}"
            )
            self._tasks[job.run_id] = task
            started.append(task)
        self.last_claimed = [job.run_id for job in jobs]
        return started

    async def run_once(self) -> list[dict[str, Any]]:
        """claim 当前全部可领的 run 并执行完（测试 / 排障入口，不等轮询）。"""
        results: list[dict[str, Any]] = []
        while True:
            jobs = self.claim_available(free_slots=self.max_concurrent)
            if not jobs:
                break
            outcomes = await asyncio.gather(
                *(self.execute(job) for job in jobs), return_exceptions=True
            )
            for job, outcome in zip(jobs, outcomes):
                if isinstance(outcome, BaseException):
                    results.append(
                        {"run_id": job.run_id, "outcome": "error", "error": repr(outcome)}
                    )
                else:
                    results.append(outcome)
            if len(jobs) < self.max_concurrent:
                break
        self.last_claimed = [r.get("run_id", "") for r in results]
        return results

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """后台循环：每 ``poll_interval`` 做一次 :meth:`tick`，直到 ``stop_event`` 置位。"""
        self._stop_event = stop_event or asyncio.Event()
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:  # pragma: no cover - 一次调度失败不得让 worker 死掉
                logger.exception("subagent worker: tick failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass

    # ── 生命周期（启动 / 停止）──

    def start(self) -> asyncio.Task:
        """在当前事件循环里启动后台循环（幂等）。"""
        if self._loop_task is not None and not self._loop_task.done():
            return self._loop_task
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(
            self.run_forever(self._stop_event), name=f"subagent-worker:{self.profile}"
        )
        return self._loop_task

    async def stop(self, *, timeout: float = 5.0) -> None:
        """停止：不再 claim；等在途任务收尾（超时则取消），最后结束时循环任务。"""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._tasks:
            pending = list(self._tasks.values())
            _done, still = await asyncio.wait(pending, timeout=timeout)
            for task in still:
                task.cancel()
            if still:
                await asyncio.gather(*still, return_exceptions=True)
            self._tasks.clear()
        if self._loop_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._loop_task), timeout=max(0.1, timeout))
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._loop_task.cancel()
                await asyncio.gather(self._loop_task, return_exceptions=True)
            self._loop_task = None


def _coerce_runner_result(raw: Any) -> RunnerResult:
    """runner 返回值归一：``RunnerResult`` 原样；``str`` ⇒ completed；其它 ⇒ 文本化。"""
    if isinstance(raw, RunnerResult):
        return raw
    if raw is None:
        return RunnerResult(text="")
    return RunnerResult(text=str(raw))


# ── gateway 启动入口 ────────────────────────────────────────────────────────


def worker_settings(config: dict[str, Any] | None) -> tuple[bool, int]:
    """读 ``deployment.subagent_worker.*``：返回 ``(enabled, max_concurrent)``。

    默认值**开 + 并发 3**（设计 §5.2：配置开关默认开启）。缺配置（``config=None``）
    ⇒ 不启用（与 ``start_cron_scheduler`` 同款保守语义：网关路径始终传合并配置）。
    """
    if not isinstance(config, dict) or not config:
        return False, DEFAULT_CONCURRENCY
    block = ((config.get("deployment") or {}).get("subagent_worker")) or {}
    if not isinstance(block, dict):
        return False, DEFAULT_CONCURRENCY
    enabled = block.get("enabled", True)
    max_concurrent = block.get("max_concurrent", DEFAULT_CONCURRENCY)
    if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
        max_concurrent = DEFAULT_CONCURRENCY
    return bool(enabled), max_concurrent


def start_subagent_worker(profile: str, config: dict[str, Any] | None) -> Any:
    """随 gateway 启动拉起 subagent worker（daemon 线程 + 自己的 asyncio 循环）。

    与 ``cron/scheduler.py::start_cron_scheduler`` 同款生命周期语义：随网关进程
    生灭（daemon 线程）；gateway 重启时旧 attempt 的 lease（90s）过期后由新 worker
    的 claim 走 reclaim 接管。返回线程对象；未启用返回 ``None``。
    """
    import threading

    enabled, max_concurrent = worker_settings(config)
    if not enabled:
        logger.info("subagent worker disabled by config (deployment.subagent_worker.enabled=false)")
        return None
    worker = SubagentWorker(profile, max_concurrent=max_concurrent)

    def _loop() -> None:
        try:
            asyncio.run(worker.run_forever())
        except Exception:  # pragma: no cover - 后台线程异常只记日志
            logger.exception("subagent worker thread exited unexpectedly")

    thread = threading.Thread(
        target=_loop, daemon=True, name=f"{WORKER_THREAD_NAME}-{profile or 'default'}"
    )
    thread.start()
    print(
        f"[subagent] worker started — profile={profile or 'default'} "
        f"concurrency={max_concurrent} worker_id={worker.worker_id}",
        flush=True,
    )
    return thread


__all__ = [
    "CODE_EMPTY_RESULT",
    "CODE_EXECUTION_FAILED",
    "CODE_PROMPT_MISSING",
    "CODE_RESULT_SECRET",
    "CODE_ROUTE_UNSUPPORTED",
    "DEFAULT_CONCURRENCY",
    "DEFAULT_POLL_INTERVAL",
    "HEARTBEAT_INTERVAL_S",
    "PERMISSION_TOOLS",
    "REASON_ROUTE_NOT_AVAILABLE",
    "ROUTE_TOOLS",
    "SUBAGENT_SYSTEM_PROMPT",
    "SUPPORTED_ROUTES",
    "RunHooks",
    "RunnerResult",
    "StepReporter",
    "SubagentJob",
    "SubagentWorker",
    "allowed_tools",
    "build_fresh_context",
    "build_route_registry",
    "build_run_config",
    "make_worker_id",
    "start_subagent_worker",
    "worker_settings",
]
