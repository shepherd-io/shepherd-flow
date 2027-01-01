"""subagent — 子智能体工具面 · Subagent tool face（#231-a：tool face + run 生命周期）。

设计文档 · Design: docs/design/agent-branches.md（子智能体 run / route / context 模型）

做什么 · What
    模型把边界清晰、可以独立完成的任务交给子智能体：``spawn`` 建一条 subagent run
    （``kind=subagent`` / ``trigger_kind=subagent``，排队等 worker 领取），随后用
    ``wait`` / ``result`` 取状态与最终摘要，``cancel`` 取消，``list`` 列当前父 run 的
    子 run。**一个工具、五个动作** —— 不注册五个独立工具（动作在 ``action`` 上分）。

五条边界（都在工具 / 生命周期层强制 · enforced, not advisory）:
  1. **route 即策略**：模型只能选公共 route **名字**（``reviewer`` / ``researcher`` /
     ``executor``）；**不接受** provider / model / permissions / endpoint / key 之类
     覆盖参数（handler 签名没有这些参数 ⇒ registry 直接拒绝并列出可用参数）。
     返回值只含公开名字，不暴露 route snapshot 内部字段。
  2. **上下文隔离**：首版只接受 ``context_mode=spawn``（fresh）—— ``fork`` 返回
     ``subagent_context_mode_unsupported``，避免「以为隔离、其实继承了父对话」。
  3. **depth / 并发**：子 run 不能再派子 run（``subagent_depth_exceeded``，服务端校验；
     子侧工具不可见由 worker 切片保证）；同一父 run 下活跃子 run 最多 3 个
     （``subagent_concurrency_limit``，超限**不入队**）。
  4. **fail closed**：未知 route / prompt 超限（> 8000，不截断）/ 缺上下文 /
     校验失败 ⇒ 稳定错误码，且**不留下 queued run**。
  5. **归属隔离**：``wait`` / ``result`` / ``cancel`` 只认当前父 run 派生的子 run；
     ``list`` 只列当前父 run 的子 run（别人的 / 别的父 run 的看不到）。

调用上下文 · Call context
    「当前父 run」由执行侧写进 ``contextvars``：生产入口用 token-safe 的
    :func:`run_context_scope`（网关聊天回合的根 run / cron 调度器的现有 cron run /
    subagent worker 驱动 claim 到的 run 时绑定；``set_run_context`` 保留给测试与兼容）。
    **模型不能指定**父 run（参数里没有 ``run_id`` 以外的入口，且 ``run_id`` 也必须是
    该父 run 的子 run）。没有上下文 ⇒ ``subagent_run_context_missing``
    （fail closed，绝不猜一个父 run 出来）。

不做的 · Deliberately absent
    - 不执行子任务（worker 在 ``gateway/subagent_worker.py``；本工具只建 run + 落
      ``run.prompt``）；
    - 不自动合并：``worktree_isolation=true`` 时由生命周期层建分支 / worktree
      （#231-c），子 run 在 worktree 里执行，结束时返回 ``branch_id``；合并是
      另一个任务（父 agent / 其它任务 review + merge）；
    - 不读父对话、不把 CoT / 完整对话 / 凭据放进返回值或事件。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

from .tool_policy import CLASS_EXECUTE, RISK_READ_ONLY, RISK_SAFE_WRITE, declare

# ── 边界常量（单一事实源 · 测试直接引用）────────────────────────────────────

ACTIONS: tuple[str, ...] = ("spawn", "wait", "result", "cancel", "list")
#: ``spawn`` 可选的公共 route 名（真源在 ``flow/agent_run_lifecycle.SUBAGENT_ROUTES``；
#: #231-c 起开放 ``executor``；测试断言两边一致）。
ROUTES: tuple[str, ...] = ("reviewer", "researcher", "executor")
#: ``context_mode`` 首版只接受 ``spawn``。
CONTEXT_MODES: tuple[str, ...] = ("spawn",)
#: 任务 prompt 上限（超限拒绝，不截断）。
MAX_PROMPT_CHARS = 8000
DEFAULT_WAIT_S = 30
MAX_WAIT_S = 30
DEFAULT_LIST_LIMIT = 10
MAX_LIST_LIMIT = 20
#: ``wait`` 的 DB 轮询间隔（秒）：只轮询**数据库状态**，不阻塞子任务。
_WAIT_POLL_INTERVAL_S = 0.25

#: 稳定错误码：本次执行没有父 run 上下文（fail closed）。
CODE_RUN_CONTEXT_MISSING = "subagent_run_context_missing"
#: 稳定错误码：spawn 校验不过 / 队列不可用等框架侧错误（详见 message）。
CODE_UNAVAILABLE = "subagent_unavailable"

# ── 当前父 run 的调用上下文（contextvars，随 async 调用栈传播）──────────────

_RUN_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "shepherd_subagent_run_context", default=None
)


def set_run_context(
    *,
    run_id: str,
    owner_uid: str,
    owner_profile: str = "",
    project_id: str | None = None,
) -> None:
    """设置当前父 run 上下文（由网关 / worker 在驱动该 run 的 agent loop 前调用）。

    Args:
        run_id: 当前（父）run id —— ``spawn`` 创建的子 run 挂在它下面。
        owner_uid: 该 run 的 owner uid（归属判据；取自 run 行，不取模型自述）。
        owner_profile: 归属 profile（子 run 继承）。
        project_id: 父 run 的项目（子 run 缺省继承）。
    """
    pid = str(project_id or "").strip() or None
    _RUN_CONTEXT.set(
        {
            "run_id": str(run_id or "").strip(),
            "owner_uid": str(owner_uid or "").strip(),
            "owner_profile": str(owner_profile or "").strip(),
            "project_id": pid,
        }
    )


def reset_run_context() -> None:
    """清空当前父 run 上下文（测试 / 进程生命周期用）。"""
    _RUN_CONTEXT.set(None)


@contextmanager
def run_context_scope(
    *,
    run_id: str,
    owner_uid: str,
    owner_profile: str = "",
    project_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """生产入口用的**父 run 上下文作用域**（token-safe）：``set`` + ``finally: reset(token)``。

    网关 / cron 调度器 / subagent worker 在**真正驱动某个 run 的 agent loop** 之前
    进入本作用域；tools handler（含并行工具任务）从该上下文继承 ``_RUN_CONTEXT``。

    与 :func:`set_run_context` 的关系：产出**同一个**上下文形状，但按 ``ContextVar``
    token 在 ``finally`` 精确恢复（``reset(token)``）—— 离开作用域不会把外层 / 上层
    的上下文抹成 ``None``，嵌套与并发任务互不干扰。``set_run_context`` /
    ``reset_run_context`` 原样保留（测试与兼容入口）。

    ``run_id`` / ``owner_uid`` 必须非空：它们是归属判据，**只能**来自网关 / 调度器
    已校验的身份（**绝不**取模型参数或工具入参）。空 ⇒ ``ValueError``（fail closed）。
    """
    rid = str(run_id or "").strip()
    uid = str(owner_uid or "").strip()
    if not rid or not uid:
        raise ValueError("run_context_scope 需要非空的 run_id 与 owner_uid（不伪造父 run）")
    pid = str(project_id or "").strip() or None
    payload: dict[str, Any] = {
        "run_id": rid,
        "owner_uid": uid,
        "owner_profile": str(owner_profile or "").strip(),
        "project_id": pid,
    }
    token: Token[dict[str, Any] | None] = _RUN_CONTEXT.set(payload)
    try:
        yield payload
    finally:
        _RUN_CONTEXT.reset(token)


def get_run_context() -> dict[str, Any] | None:
    """读取当前父 run 上下文（无 ⇒ ``None``）。"""
    return _RUN_CONTEXT.get()


# ── 小工具 ────────────────────────────────────────────────────────────────


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _as_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _flow_modules():
    """懒取 flow 层依赖（避免 tools ↔ flow 的导入顺序耦合）。"""
    from ..flow import agent_branch_store as store
    from ..flow import agent_run_lifecycle as lifecycle
    from ..flow import commands as flow_commands

    return store, lifecycle, flow_commands


def _connect():
    _, _, flow_commands = _flow_modules()
    return flow_commands._connect()


def _require_context():
    """取当前父 run 上下文；缺失 ⇒ ``subagent_run_context_missing``（fail closed）。"""
    ctx = get_run_context()
    if (
        not ctx
        or not str(ctx.get("run_id") or "").strip()
        or not str(ctx.get("owner_uid") or "").strip()
    ):
        raise _ToolError(
            CODE_RUN_CONTEXT_MISSING,
            "当前没有父 run 上下文：subagent 只能在某个 run 的执行上下文里调用",
        )
    return ctx


class _ToolError(Exception):
    """工具层错误（与 ``LifecycleError`` 同形：``code`` / ``message`` / ``reason``）。

    注意：**不要**让 :class:`LifecycleError`（frozen dataclass）穿过
    ``contextlib`` 的 ``with`` 边界 —— 生成器式 context manager 的 ``__exit__`` 会
    ``exc.with_traceback(tb)``，对 frozen 实例写 ``__traceback__`` 会抛
    ``FrozenInstanceError`` 把真实错误码吞掉。事务里的 lifecycle 调用一律在
    ``with`` 体内转成 ``_ToolError`` 再抛出。
    """

    def __init__(self, code: str, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason


def _to_tool_error(exc: BaseException) -> _ToolError:
    """把 ``LifecycleError`` / 存储层错误统一转成 :class:`_ToolError`。"""
    code = str(getattr(exc, "code", "") or "")
    if code:
        details = getattr(exc, "details", None)
        reason = str(details.get("reason") or "") if isinstance(details, dict) else ""
        return _ToolError(code, str(getattr(exc, "message", "") or exc), reason=reason)
    return _ToolError(CODE_UNAVAILABLE, f"{type(exc).__name__}: {exc}")


def _require_owned_run(conn, run_id: str, ctx: dict[str, Any]):
    """取一条**属于当前父 run** 的子 run；否则与不存在同一条 ``agent_run_not_found``。"""
    store, lifecycle, _ = _flow_modules()
    rid = str(run_id or "").strip()
    run = store.get_run(conn, rid) if rid else None
    if (
        run is None
        or str(run.get("kind") or "") != lifecycle.SUBAGENT_KIND
        or str(run.get("parent_run_id") or "") != str(ctx["run_id"])
    ):
        raise _ToolError(lifecycle.CODE_RUN_NOT_FOUND, f"agent_run_not_found:{rid}")
    return run


def _public_route(run: dict[str, Any]) -> str:
    """公开 route 名（snapshot 的 ``name`` 是公开投影字段；无 ⇒ ``route_id`` 后缀）。"""
    snapshot = run.get("route_snapshot") or {}
    if isinstance(snapshot, dict):
        name = str(snapshot.get("name") or "").strip()
        if name:
            return name
    route_id = str(run.get("route_id") or "")
    return route_id.split(":", 1)[1] if ":" in route_id else route_id


def _snapshot_payload(
    run: dict[str, Any], result: dict[str, Any] | None, *, hint: bool
) -> dict[str, Any]:
    """run 状态 → 对模型可见的结果信封（只含公开字段；不曝光 snapshot 内部）。"""
    _, lifecycle, _ = _flow_modules()
    rid = str(run.get("run_id") or "")
    status = str(run.get("status") or "")
    # worktree 隔离的 executor run 绑了分支 ⇒ 把公开的 branch_id 带回给父 agent
    # （设计 §7：不自动合并，父 agent / 其它任务拿 branch_id 去 review / merge）。
    branch_id = str(run.get("branch_id") or "").strip()
    if status == "succeeded":
        summary = str((result or {}).get("summary") or "")
        if not summary:
            return {
                "run_id": rid,
                "status": status,
                "error": lifecycle.CODE_SUBAGENT_NO_RESULT,
                "message": "run succeeded 但没有 run.result（不编造结果）",
            }
        payload: dict[str, Any] = {"run_id": rid, "status": status, "summary": summary}
        if branch_id:
            payload["branch_id"] = branch_id
        return payload
    if status == "failed":
        code = str(run.get("error_code") or "")
        payload = {
            "run_id": rid,
            "status": status,
            "error": str(run.get("error_summary") or code or "failed"),
            "error_code": code,
        }
        if branch_id:
            payload["branch_id"] = branch_id
        return payload
    if status == "cancelled":
        payload = {"run_id": rid, "status": status}
        if branch_id:
            payload["branch_id"] = branch_id
        return payload
    payload = {"run_id": rid, "status": status}
    if branch_id:
        payload["branch_id"] = branch_id
    if hint:
        payload["next_action_hint"] = "still in progress: call wait again later, or cancel it"
    return payload


def _read_snapshot(
    ctx: dict[str, Any], run_id: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """只读快照：子 run 行 + 最新 ``run.result``（每次开新连接 ⇒ 看得到已提交的新状态）。"""
    _, lifecycle, _ = _flow_modules()
    conn = _connect()
    try:
        run = _require_owned_run(conn, run_id, ctx)
        result = lifecycle.read_run_result(conn, run_id)
        return run, result
    finally:
        conn.close()


# ── 动作实现 ──────────────────────────────────────────────────────────────


def _spawn(
    ctx: dict[str, Any],
    *,
    route: str,
    prompt: str,
    context_mode: str,
    project_id: str,
    file_scope: list[str] | None,
    worktree_isolation: bool,
) -> dict[str, Any]:
    _, lifecycle, flow_commands = _flow_modules()
    route_name = str(route or "").strip()
    scope: Any = file_scope
    if isinstance(scope, str):
        scope = [scope]
    with flow_commands._transaction(None) as conn:
        try:
            outcome = lifecycle.create_subagent_run(
                conn,
                viewer_uid=str(ctx["owner_uid"]),
                parent_run_id=str(ctx["run_id"]),
                route_name=route_name,
                prompt=prompt,
                context_mode=str(context_mode or "").strip() or "spawn",
                owner_profile=str(ctx.get("owner_profile") or ""),
                project_id=str(project_id or "").strip()
                or str(ctx.get("project_id") or "")
                or None,
                file_scope=scope,
                worktree_isolation=worktree_isolation,
                now_ms=_now_ms(),
            )
        except Exception as exc:  # noqa: BLE001 - 在 with 体内转换（见 _ToolError 注释）
            raise _to_tool_error(exc) from None
    run = outcome["run"]
    payload: dict[str, Any] = {
        "run_id": str(run["run_id"]),
        "status": str(run["status"]),
        "route": route_name,
        "context_mode": str(run.get("context_mode") or ""),
    }
    # worktree_isolation=true 的 executor run 绑了分支 ⇒ 把公开的 branch_id 带回去。
    branch_id = str(run.get("branch_id") or "").strip()
    if branch_id:
        payload["branch_id"] = branch_id
    return payload


async def _wait(ctx: dict[str, Any], *, run_id: str, wait_s: int) -> dict[str, Any]:
    """轮询 DB 状态直到终态或等待上限（``wait_s`` 上限 30s；超时只代表本轮等待结束）。"""
    _, lifecycle, _ = _flow_modules()
    rid = str(run_id or "").strip()
    if not rid:
        raise _ToolError("invalid_argument", "run_id_required（wait 需要 run_id）")
    budget = _clamp(_as_int(wait_s, DEFAULT_WAIT_S), 0, MAX_WAIT_S)
    deadline = time.monotonic() + budget
    while True:
        run, result = _read_snapshot(ctx, rid)
        payload = _snapshot_payload(run, result, hint=True)
        if payload.get("status") in lifecycle.RUN_TERMINAL_STATUSES or "error" in payload:
            return payload
        if time.monotonic() >= deadline:
            return payload
        await asyncio.sleep(_WAIT_POLL_INTERVAL_S)


def _result(ctx: dict[str, Any], *, run_id: str) -> dict[str, Any]:
    """只读查询最新结果（不阻塞）；未完成返回当前状态。"""
    rid = str(run_id or "").strip()
    if not rid:
        raise _ToolError("invalid_argument", "run_id_required（result 需要 run_id）")
    run, result = _read_snapshot(ctx, rid)
    return _snapshot_payload(run, result, hint=False)


def _cancel(ctx: dict[str, Any], *, run_id: str) -> dict[str, Any]:
    """取消子 run（幂等）：已终态 ⇒ 原样返回当前状态（生命周期层留 ``run.cancel_ignored``）。"""
    _, lifecycle, flow_commands = _flow_modules()
    rid = str(run_id or "").strip()
    if not rid:
        raise _ToolError("invalid_argument", "run_id_required（cancel 需要 run_id）")
    with flow_commands._transaction(None) as conn:
        try:
            _require_owned_run(conn, rid, ctx)
            outcome = lifecycle.cancel_run(
                conn,
                viewer_uid=str(ctx["owner_uid"]),
                run_id=rid,
                cascade=False,
                reason="subagent_tool_cancel",
                now_ms=_now_ms(),
            )
        except Exception as exc:  # noqa: BLE001 - 在 with 体内转换（见 _ToolError 注释）
            raise _to_tool_error(exc) from None
        return {
            "run_id": rid,
            "status": str(outcome.get("status") or ""),
            "cancelled": rid in list(outcome.get("cancelled_run_ids") or []),
        }


def _list(ctx: dict[str, Any], *, limit: int) -> dict[str, Any]:
    """只列当前父 run 派生的子 run（新 → 旧）；不返回别的父 run / 别的 owner 的数据。"""
    store, _, _ = _flow_modules()
    cap = _clamp(_as_int(limit, DEFAULT_LIST_LIMIT), 1, MAX_LIST_LIMIT)
    conn = _connect()
    try:
        rows = store.list_runs(conn, parent_run_id=str(ctx["run_id"]), limit=cap)
    finally:
        conn.close()
    items = [
        {
            "run_id": str(row.get("run_id") or ""),
            "status": str(row.get("status") or ""),
            "route": _public_route(row),
            "context_mode": str(row.get("context_mode") or ""),
        }
        for row in rows
    ]
    return {"count": len(items), "runs": items}


# ── 工具 handler ──────────────────────────────────────────────────────────


async def handler(
    action: str = "",
    route: str = "",
    prompt: str = "",
    run_id: str = "",
    context_mode: str = "spawn",
    project_id: str = "",
    file_scope: list[str] | None = None,
    worktree_isolation: bool = False,
    wait_s: int = DEFAULT_WAIT_S,
    limit: int = DEFAULT_LIST_LIMIT,
) -> str:
    """子智能体工具面 · Delegate / wait / result / cancel / list.

    Args:
        action: spawn | wait | result | cancel | list
        route: 公共 route 名（spawn）：reviewer | researcher | executor
        prompt: 自包含的任务说明（spawn；≤ 8000 字符，超限拒绝）
        run_id: 子 run id（wait / result / cancel 必填）
        context_mode: 上下文模式（首版只接受 spawn）
        project_id: 项目（缺省继承父 run；worktree_isolation=true 时用）
        file_scope: 可选路径范围（worktree_isolation=true 时传给 create_branch）
        worktree_isolation: executor 是否在独立 worktree 里执行（默认 false；只读 route 忽略）
        wait_s: wait 的等待上限秒数（0..30，默认 30）
        limit: list 返回条数（1..20，默认 10）

    Returns:
        JSON 字符串。spawn 成功：``{run_id, status, route, context_mode}``；
        失败：``{error: <稳定错误码>, message}``（失败不落任何 run 行）。
    """
    name = str(action or "").strip().lower()
    if name not in ACTIONS:
        return _dumps(
            {
                "error": "invalid_argument",
                "message": f"action 必须是 {'/'.join(ACTIONS)} 之一（收到 {name or '-'}）",
            }
        )
    try:
        ctx = _require_context()
        if name == "spawn":
            payload = _spawn(
                ctx,
                route=route,
                prompt=prompt,
                context_mode=context_mode,
                project_id=project_id,
                file_scope=file_scope,
                worktree_isolation=worktree_isolation,
            )
        elif name == "wait":
            payload = await _wait(ctx, run_id=run_id, wait_s=wait_s)
        elif name == "result":
            payload = _result(ctx, run_id=run_id)
        elif name == "cancel":
            payload = _cancel(ctx, run_id=run_id)
        else:
            payload = _list(ctx, limit=limit)
    except _ToolError as exc:
        payload = {"error": exc.code, "message": exc.message}
        # 只透传**安全**的归因（``reason``）：不把 route snapshot 内部字段
        # （provider / model / permissions / endpoint）带给模型。
        if exc.reason:
            payload["reason"] = exc.reason
        return _dumps(payload)
    except Exception as exc:  # noqa: BLE001 - 生命周期 / 存储层的稳定错误码
        err = _to_tool_error(exc)
        payload = {"error": err.code, "message": err.message}
        if err.reason:
            payload["reason"] = err.reason
        return _dumps(payload)
    return _dumps(payload)


SUBAGENT_TOOL_DEF: dict[str, Any] = {
    "name": "subagent",
    "policy": declare(
        tool="subagent",
        action_param="action",
        hint="spawn-subagent",
        actions={
            "spawn": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "wait": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "result": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "cancel": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "list": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
        },
    ),
    "description": (
        "Delegate a bounded, self-contained task to an isolated subagent. Routes: "
        "reviewer (read-only local review), researcher (read-only local/web research), "
        "executor (can write files and run commands; worktree_isolation is false by "
        "default — set worktree_isolation=true when the task must not touch the shared "
        "workspace; the run then happens in its own git worktree + branch, and the "
        "returned branch_id is left for you to review and merge — subagents never "
        "auto-merge).\n"
        "action: spawn | wait | result | cancel | list.\n"
        "The subagent context is isolated from this conversation (fresh): prompt must be "
        "self-contained. spawn returns run_id; call wait (or result) to collect status and "
        "the final summary. Only route names are accepted — provider / model / permissions "
        "cannot be overridden, and route details are not exposed.\n"
        "Approval-required actions are denied inside a subagent (fail-closed, the run can "
        "continue and report the refusal) — subagents never wait for a human approval.\n"
        "prompt <= 8000 chars; context_mode must be spawn (fork is unsupported). Depth 1 "
        "and at most 3 active subagents per parent run — extra spawns are rejected. Do not "
        "use subagents for work that needs tight coupling with this conversation."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": "Operation · 操作 (spawn/wait/result/cancel/list)",
            },
            "route": {
                "type": "string",
                "enum": list(ROUTES),
                "description": "Public route name · 公共 route 名 (reviewer/researcher/executor)",
            },
            "prompt": {
                "type": "string",
                "description": "Self-contained task prompt · 自包含任务说明 (<= 8000 chars)",
            },
            "run_id": {
                "type": "string",
                "description": "Subagent run id · 子 run id (wait/result/cancel)",
            },
            "context_mode": {
                "type": "string",
                "enum": list(CONTEXT_MODES),
                "default": "spawn",
                "description": "Context mode · 上下文模式 (spawn only)",
            },
            "project_id": {
                "type": "string",
                "description": (
                    "Project id · 项目（缺省继承父 run；worktree_isolation=true 时用来建分支）"
                ),
            },
            "file_scope": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional path scope · 可选路径范围（worktree_isolation=true 时用）",
            },
            "worktree_isolation": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Executor only · 仅 executor：true = run in an isolated git worktree + "
                    "branch off the project repo (default false: run in the shared "
                    "workspace). Ignored for read-only routes."
                ),
            },
            "wait_s": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_WAIT_S,
                "default": DEFAULT_WAIT_S,
                "description": "Wait upper bound in seconds · 等待上限（≤ 30）",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_LIST_LIMIT,
                "default": DEFAULT_LIST_LIMIT,
                "description": "List limit · 返回条数 (1..20)",
            },
        },
        "required": ["action"],
    },
    "handler": handler,
}
