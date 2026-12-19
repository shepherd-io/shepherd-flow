"""gateway 内 subagent worker（0.3.2 · #231-b）：消费 ``kind=subagent`` 的 queued run。

Design: docs/design/agent-branches.md（§20 子智能体 worker · 只读执行闭环）

职责边界 · Boundaries
    - **同一 gateway 进程内的后台 worker**（daemon 线程 + 自己的 asyncio 循环，与
      ``cron/scheduler.py::start_cron_scheduler`` 同款启动形态）；不新增 systemd unit。
    - 只 claim ``kind=subagent`` 且 ``owner_profile == 当前 profile`` 的 run；
      **绝不碰 ``manual`` / ``cron``**（候选查询与 claim 前的双重校验都在这里）。
    - 只消费当前已开放的**只读 route**（``reviewer`` / ``researcher``）。``executor``
      留给 #231-c：**不 claim、不执行**（留在队列里，由后续切片接管）。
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
    5. 用 ``agent_loop_outcome`` 以**独立空白上下文**跑（不带父对话、不加载 profile
       SOUL、不注入技能目录）：system prompt 只描述子智能体角色与 route。
    6. 步骤边界（工具调用）写 ``run.progress``（只写步骤摘要，不写 CoT）；心跳每 30s
       续租；``interrupt_provider`` 在步骤边界检查 run 是否被取消 / 租约是否丢失。
    7. 收尾：
       - 成功 ⇒ ``run.result``（截断 8000，敏感模式检查）与 ``finish_attempt(succeeded)``
         在同一事务里落库；
       - 失败（异常 / 非正常退出 / 空结果 / 结果命中凭据模式）⇒ **不写结果**，
         ``finish_attempt(failed, error_code=..., error_summary=...)``；
       - 取消 ⇒ ``cancel_run`` 已写成事实（run/attempt 都是 cancelled 终态）⇒ worker
         只停手，**不写**任何终态；
       - 租约丢失（心跳 ``stale_attempt``）⇒ 旧 attempt 已无写权 ⇒ 停手，不写终态。

工具白名单 · Tool whitelist（设计 §6 · 默认拒绝）
    - ``read``：``read_file`` / ``search_files`` / ``web_search``
      —— ``reviewer`` = 只读审阅（**不含** ``web_search``：route 描述是「读取与分析，
      不修改文件」，无联网语义）；``researcher`` = 只读调研（含 ``web_search``：
      描述明确写「检索资料与联网阅读」）。
    - ``write``：``write_file`` / ``patch_tool``；``exec``：``terminal`` / ``process``
      —— 只属 #231-c 的 executor route；本切片的只读 route 白名单里没有它们，
      分子（permission → tools）已按设计 §6 登记好，executor 切片直接复用。
    - 未分类 / 未知工具：不注入；``subagent`` 工具**不注册**（depth 还有服务端校验
      兜底：``create_subagent_run`` 对 depth>=1 的父 run 直接拒）。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import time
import uuid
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
#: 当前切片**可消费**的只读 route。
SUPPORTED_ROUTES: tuple[str, ...] = ("reviewer", "researcher")

#: route → 显式工具白名单（默认拒绝；不在表里 = 没有工具）。
ROUTE_TOOLS: dict[str, tuple[str, ...]] = {
    "reviewer": ("read_file", "search_files"),
    "researcher": ("read_file", "search_files", "web_search"),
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
#: 未开放的 route（executor 等）—— 防御性：正常路径不 claim，不走这里。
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
- Your tools are read-only. You cannot modify files, run commands, send messages, or spawn other agents.
- The final message you return is the deliverable: a concise, self-contained answer or findings
  that the parent agent can use directly. Do not include private reasoning traces or credentials.
- If the task cannot be completed with the tools you have, say so plainly instead of guessing.
"""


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
    """白名单里允许出现的**内置只读工具**定义（唯一来源：``shepherd.tools``）。"""
    from .. import tools as tools_pkg

    return {
        "read_file": tools_pkg.read_file,
        "search_files": tools_pkg.search_files_tool,
        "web_search": tools_pkg.web_search,
    }


def build_route_registry(route: str, permissions: Iterable[str] = ()) -> Any:
    """按 route 权限构造**收窄后的工具注册表**（显式白名单，默认拒绝）。

    🔴 收窄是**结构性**的：「让它做不了」而不是「叫它别做」——
    白名单外的工具（``write_file`` / ``patch_tool`` / ``terminal`` / ``process`` /
    ``send_message`` / ``db_query`` / ``session_search`` / ``subagent`` / issue /
    project / cron …）**根本不注册** ⇒ ``get_schemas()`` 里不出现；硬调只拿到
    「未注册」失败回复并留痕（``ToolCallRecord`` + 审计）。
    """
    from ..tools.registry import ToolRegistry

    defs = _builtin_tool_defs()
    registry = ToolRegistry()
    for name in allowed_tools(route, permissions):
        definition = defs.get(name)
        if definition is not None:
            registry.register(definition)
    return registry


def build_fresh_context(route: str, description: str = "") -> Any:
    """子 run 的**独立空白上下文**（spawn / fresh）：只带子智能体系统提示，无父对话。"""
    from ..context.builder import AgentContext

    text = SUBAGENT_SYSTEM_PROMPT.format(
        route=str(route or ""), description=str(description or "")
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


def _default_runner_factory() -> Callable[[SubagentJob, RunHooks], Awaitable[Any]]:
    """默认 runner：用现有 agent loop 以独立空白上下文跑子 run。"""

    async def _run(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        from ..core.loop import agent_loop_outcome

        config = build_run_config(job.owner_profile, job.llm_model)
        registry = build_route_registry(job.route, job.permissions)
        ctx = build_fresh_context(job.route, job.route_description)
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
            )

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

        self.write_progress(
            job,
            step="started",
            summary=f"route={job.route} prompt_chars={len(job.prompt)}",
            percent=0,
        )
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(job, hooks), name=f"subagent-hb:{job.run_id}"
        )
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
            if finished == "succeeded":
                return {"run_id": job.run_id, "outcome": "succeeded"}
            return {"run_id": job.run_id, "outcome": finished}
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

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
