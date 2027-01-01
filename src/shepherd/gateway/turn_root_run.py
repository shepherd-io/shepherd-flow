"""网关聊天回合的根 run（0.10.0 · GitHub #610）。

Design: docs/design/agent-branches.md §22（「网关聊天回合的根 run」）。

做什么 · What
    ``GatewayCore._process_for_profile`` 每个**真实入站聊天回合**在驱动 agent loop
    之前建一条 ``kind=manual`` / ``trigger_kind=manual`` 的根 run（``depth=0``），
    并把它绑进 ``tools/subagent.py::run_context_scope``；回合结束时收尾
    （``succeeded`` / ``failed``）。于是同一回合里的 ``subagent`` 工具不再返回
    ``subagent_run_context_missing``，子 run 的 ``parent_run_id`` 指向这条根 run。

三条边界 · Boundaries
    1. **owner 只来自网关校验后的发送者身份**：:func:`turn_owner_uid` 只读
       ``msg.user_id`` / ``user.user_id``（适配器已校验 / 规范化），**绝不**取模型参数
       或工具入参。身份缺失（空 / ``unknown`` 占位）⇒ 不建根 run（fail closed）并记
       warning —— 聊天照常继续，``subagent`` 仍返回 ``subagent_run_context_missing``。
    2. **复用既有生命周期**：``create_run`` → ``claim_run`` → ``finish_attempt``
       （flow 层短事务；agent loop 执行期间**不**持有 flow.db 写锁；本模块不写 SQL）。
    3. **失败不挡聊天**：建 / 领 / 收尾失败只记 warning —— ledger 坏了不能让普通对话
       不可用。重复投递若指向已终态 run ⇒ 记 warning 并降级为「无 run context」，
       **不再** claim 已终态 run。

不做的 · Deliberately absent
    - 不建 session 级 / 常驻 run（粒度就是**每个真实入站回合**一条）；
    - 不在工具层惰性建根 run（owner 来源不可信，且没有收尾方 ⇒ 孤儿行）；
    - 不做跨回合的结果回推（另立项）；不新增迁移 / 配置键 / HTTP operation。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Self

from ..flow import agent_run_lifecycle as lifecycle

logger = logging.getLogger("shepherd.gateway")

#: 根 run ``failed`` 的稳定短码（只增不改）。
#: agent loop 抛异常 ⇒ 回合失败（不把模型回答失败伪造成成功）。
CODE_TURN_AGENT_ERROR = "gateway_turn_agent_error"
#: 回合以非 ``completed`` 的结局收尾（``context_overflow`` / ``max_turns_exhausted``
#: / ``interrupted`` / ``empty_content`` / ``tool_loop_repeated``）⇒ 回合失败。
CODE_TURN_ABNORMAL_EXIT = "gateway_turn_abnormal_exit"

#: 回合键前缀（``request_id`` 的可重放键：同回合 retry / guard 重跑复用同一根 run）。
TURN_REQUEST_ID_PREFIX = "chat-turn:"

#: 不算「已校验身份」的占位值（适配器缺字段时的回落字面量）—— 绝不拿它们当 owner。
_UNIDENTIFIED_OWNERS = frozenset({"", "unknown", "anonymous", "none", "null"})

#: 租约心跳周期 = 生命周期同真源（30s 心跳 / 90s lease）。
HEARTBEAT_INTERVAL_SECONDS = lifecycle.HEARTBEAT_INTERVAL_MS / 1000.0

#: agent loop 的「正常收尾」结局（与 ``core/loop.py::EXIT_COMPLETED`` 同一字面量 ——
#: 不在这里 import ``core.loop``，以免网关模块被拖进 LLM 依赖链；测试钉住两边一致）。
EXIT_REASON_COMPLETED = "completed"


# ── 身份与回合键（只认网关已校验的事实）────────────────────────────────────


def turn_owner_uid(msg: Any, user: Any = None) -> str:
    """本回合的 owner uid —— 只取网关校验后的发送者身份。

    - 飞书：``msg.user_id`` 是 ``union_id`` 解析后的统一 uid（解析失败回落
      ``open_id``，账本已记 ``identity_unresolved``）；
    - 牧笛：``msg.user_id`` 是发送方身份（缺字段时适配器回落 ``"unknown"``）。

    占位值（空 / ``unknown`` 等）**不算身份** ⇒ 返回空串，调用方 fail closed
    （不建根 run；绝不拿 profile 或默认 uid 伪造 owner）。
    """
    for candidate in (getattr(msg, "user_id", ""), getattr(user, "user_id", "")):
        uid = str(candidate or "").strip()
        if uid and uid.lower() not in _UNIDENTIFIED_OWNERS:
            return uid
    return ""


def turn_request_id(*, turn_id: str = "", session_id: str = "", message_id: str = "") -> str:
    """回合键（可重放的 ``request_id``）：优先 journal 的 ``_turn_id``，无 journal 用
    ``session_id`` + ``message_id``。

    两者都取不到 ⇒ 空串（不幂等：同回合重放会各建一条根 run —— 没有键就无从去重，
    但回合照常可跑）。
    """
    tid = str(turn_id or "").strip()
    if tid:
        return f"{TURN_REQUEST_ID_PREFIX}{tid}"
    sid = str(session_id or "").strip()
    mid = str(message_id or "").strip()
    if sid and mid:
        return f"{TURN_REQUEST_ID_PREFIX}{sid}:{mid}"
    return ""


# ── flow.db 短事务（不持锁跨 agent loop）───────────────────────────────────


class TurnRunError(RuntimeError):
    """根 run 生命周期判定失败（已脱离 ``with`` 边界 ⇒ 普通异常）。

    ⚠️ :class:`~shepherd.flow.agent_run_lifecycle.LifecycleError` 是 frozen
    dataclass：让它在 ``contextlib.contextmanager`` 的 ``with`` 边界上离开会触发
    ``exc.with_traceback(tb)`` ⇒ ``FrozenInstanceError`` 把真实判定码吞掉
    （与 ``tools/subagent.py::_ToolError`` 同一条纪律）。故一律在 ``with`` 体内
    转成本类再抛。
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


def _as_turn_error(exc: BaseException) -> TurnRunError:
    """把 lifecycle 判定错 / flow.db 异常统一成 :class:`TurnRunError`。"""
    code = str(getattr(exc, "code", "") or "")
    if code and isinstance(exc, lifecycle.LifecycleError):
        return TurnRunError(code, str(getattr(exc, "message", "") or ""))
    return TurnRunError("flow_db_unavailable", f"{type(exc).__name__}: {exc}")


def _flow_tx():
    """flow.db 短事务（``BEGIN IMMEDIATE``；库不可用 ⇒ ``_Unavailable``）。

    路径走 ``flow.commands._db_path()``（与 ``tools/subagent.py`` 同一出口：测试
    改 ``flow.db.DB_PATH`` 即可指向临时库）。**不**建库、**不**做 DDL。
    """
    from ..flow import commands as flow_commands

    return flow_commands._transaction(None)


# ── 根 run 的生命周期 ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class TurnRootRun:
    """一条已 claim 的聊天回合根 run（``kind=manual`` / ``trigger_kind=manual``）。"""

    run_id: str
    attempt_id: str
    owner_uid: str
    owner_profile: str
    project_id: str | None
    request_id: str
    worker_id: str


def _now_ms() -> int:
    return int(time.time() * 1000)


def start_turn_root_run(
    *,
    owner_uid: str,
    owner_profile: str,
    project_id: str | None = None,
    request_id: str = "",
    worker_id: str = "",
    now_ms: int | None = None,
) -> TurnRootRun | None:
    """创建并领取本回合的根 run：``create_run`` → ``claim_run``（各自短事务）。

    Returns:
        :class:`TurnRootRun`；身份缺失 / 建或领失败 / 回合键指向已终态 run ⇒
        ``None``（only warning；调用方降级为「无 run context」，聊天照常继续）。
    """
    uid = str(owner_uid or "").strip()
    if not uid:
        logger.warning(
            "GatewayCore: 本轮没有可验证的发送者身份 ⇒ 不建根 run（subagent 保持 fail closed）"
            " · no verified sender identity: root run skipped"
        )
        return None
    profile = str(owner_profile or "").strip()
    stamp = int(now_ms if now_ms is not None else _now_ms())
    worker = str(worker_id or "").strip() or f"gateway:{profile or 'default'}:0"
    req = str(request_id or "").strip()

    # ① create（同 owner + request_id 幂等：返回既有 run 且 created=False）
    try:
        with _flow_tx() as conn:
            try:
                created = lifecycle.create_run(
                    conn,
                    viewer_uid=uid,
                    owner_profile=profile,
                    project_id=str(project_id or "").strip() or None,
                    request_id=req,
                    now_ms=stamp,
                    kind="manual",
                    trigger_kind="manual",
                )
            except Exception as exc:  # noqa: BLE001 - 在 with 体内转成普通异常
                raise _as_turn_error(exc) from None
    except Exception as exc:  # noqa: BLE001 - 建 run 失败不挡聊天
        logger.warning(
            "GatewayCore: 根 run 创建失败（本轮无 run context）· root run create failed: %s",
            exc,
        )
        return None

    run = created["run"]
    run_id = str(run.get("run_id") or "")
    if not run_id:
        logger.warning("GatewayCore: 根 run 创建返回空 run_id ⇒ 本轮无 run context")
        return None
    if str(run.get("kind") or "") != "manual":
        # 回合键撞上了别的 kind（cron / subagent）——不接管、不 claim，直接降级
        logger.warning(
            "GatewayCore: 回合键 %s 指向非 manual run=%s（kind=%s）⇒ 本轮降级为无 run context",
            req or "-",
            run_id,
            run.get("kind") or "-",
        )
        return None
    if (
        not created.get("created", False)
        and str(run.get("status") or "") in lifecycle.RUN_TERMINAL_STATUSES
    ):
        # 重复投递 / 重放：已终态 run 不能再 claim（也不该再被改）
        logger.warning(
            "GatewayCore: 回合键 %s 已指向终态根 run=%s（%s）⇒ 本轮降级为无 run context"
            " · replay onto terminal root run",
            req or "-",
            run_id,
            run.get("status") or "-",
        )
        return None

    # ② claim（CAS + 唯一 active attempt；lease 90s）
    try:
        with _flow_tx() as conn:
            try:
                claimed = lifecycle.claim_run(
                    conn,
                    viewer_uid=uid,
                    run_id=run_id,
                    worker_id=worker,
                    now_ms=stamp,
                )
            except Exception as exc:  # noqa: BLE001 - 在 with 体内转成普通异常
                raise _as_turn_error(exc) from None
    except Exception as exc:  # noqa: BLE001 - 领取失败不挡聊天
        logger.warning(
            "GatewayCore: 根 run 领取失败（run=%s，本轮无 run context）"
            " · root run claim failed: %s",
            run_id,
            exc,
        )
        return None

    attempt_id = str((claimed.get("attempt") or {}).get("attempt_id") or "")
    if not attempt_id:
        logger.warning("GatewayCore: 根 run=%s 领取返回空 attempt_id ⇒ 本轮无 run context", run_id)
        return None
    return TurnRootRun(
        run_id=run_id,
        attempt_id=attempt_id,
        owner_uid=uid,
        owner_profile=profile,
        project_id=str(project_id or "").strip() or None,
        request_id=req,
        worker_id=worker,
    )


def heartbeat_turn_root_run(handle: TurnRootRun, *, now_ms: int | None = None) -> bool:
    """给根 run 的 attempt 续租一次（30s 周期；失败只记日志）。"""
    stamp = int(now_ms if now_ms is not None else _now_ms())
    try:
        with _flow_tx() as conn:
            try:
                lifecycle.heartbeat_run(
                    conn,
                    viewer_uid=handle.owner_uid,
                    run_id=handle.run_id,
                    attempt_id=handle.attempt_id,
                    now_ms=stamp,
                )
            except Exception as exc:  # noqa: BLE001
                raise _as_turn_error(exc) from None
    except Exception as exc:  # noqa: BLE001 - 心跳失败不挡聊天
        logger.warning(
            "GatewayCore: 根 run 心跳失败（run=%s）· root run heartbeat failed: %s",
            handle.run_id,
            exc,
        )
        return False
    return True


def finish_turn_root_run(
    handle: TurnRootRun,
    *,
    error_code: str = "",
    error_summary: str = "",
    now_ms: int | None = None,
) -> bool:
    """收尾根 run（``finish_attempt``）：``error_code`` 空 ⇒ ``succeeded``，否则 ``failed``。

    失败只记 warning（**绝不抛出**：收尾失败不得掩盖回合本身的异常 / 响应）。
    """
    stamp = int(now_ms if now_ms is not None else _now_ms())
    status = "failed" if error_code else "succeeded"
    code = str(error_code or "").strip()[:120]
    summary = str(error_summary or "").strip()[:300]
    try:
        with _flow_tx() as conn:
            try:
                lifecycle.finish_attempt(
                    conn,
                    viewer_uid=handle.owner_uid,
                    run_id=handle.run_id,
                    attempt_id=handle.attempt_id,
                    status=status,
                    error_code=code,
                    error_summary=summary,
                    now_ms=stamp,
                )
            except Exception as exc:  # noqa: BLE001
                raise _as_turn_error(exc) from None
    except Exception as exc:  # noqa: BLE001 - 收尾失败只记 warning
        logger.warning(
            "GatewayCore: 根 run 收尾失败（run=%s status=%s）· root run finish failed: %s",
            handle.run_id,
            status,
            exc,
        )
        return False
    return True


# ── 回合作用域（创建 → 领取 → 绑定上下文 → 收尾）──────────────────────────


async def _heartbeat_loop(handle: TurnRootRun) -> None:
    """回合期间给根 run 续租：长回合（> 90s）不会因租约过期被踢成 ``interrupted``。"""
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        heartbeat_turn_root_run(handle)


class TurnScope:
    """一次聊天回合的根 run 作用域（``async with``）。

    用法（``GatewayCore._process_for_profile``）::

        async with turn_root_run.turn_scope(...) as turn:
            ...  # 驱动 agent loop
            turn.mark_failed(CODE, "summary")   # 该分支失败时（可选）
            turn.note_outcome(exit_reason)      # 回合的结构化结局（可选）

    进入：创建 + 领取根 run（失败 ⇒ 只是没有上下文，不抛），绑定
    ``run_context_scope``，起后台心跳。离开：先 reset contextvar，再按结局收尾
    （异常 / ``mark_failed`` / 非 ``completed`` 结局 ⇒ ``failed``；否则 ``succeeded``）。
    ``__aexit__`` 永不抛出、也**不**吞掉 body 的异常（返回 ``False``）。
    """

    def __init__(
        self,
        *,
        owner_uid: str,
        owner_profile: str,
        project_id: str | None = None,
        request_id: str = "",
        worker_id: str = "",
        now_ms: int | None = None,
    ) -> None:
        self._owner_uid = owner_uid
        self._owner_profile = owner_profile
        self._project_id = project_id
        self._request_id = request_id
        self._worker_id = worker_id
        self._now_ms = now_ms
        #: 根 run 句柄（``None`` ⇒ 本轮没有上下文：降级，聊天照常）
        self.handle: TurnRootRun | None = None
        self._scope: Any = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._error_code = ""
        self._error_summary = ""
        self._exit_reason = ""

    # ── 结局标注（body 调）──

    def mark_failed(self, error_code: str, error_summary: str = "") -> None:
        """本回合失败（稳定短码 + 脱敏摘要）：最终以 ``failed`` 收尾。"""
        self._error_code = str(error_code or "").strip()
        self._error_summary = str(error_summary or "").strip()

    def clear_failed(self) -> None:
        """清除失败标注（例如 guard 重试后成功收尾）。"""
        self._error_code = ""
        self._error_summary = ""

    def note_outcome(self, exit_reason: str) -> None:
        """记下 agent loop 的结构化结局（``RunOutcome.exit_reason``）。"""
        self._exit_reason = str(exit_reason or "").strip()

    # ── 作用域 ──

    async def __aenter__(self) -> Self:
        self.handle = start_turn_root_run(
            owner_uid=self._owner_uid,
            owner_profile=self._owner_profile,
            project_id=self._project_id,
            request_id=self._request_id,
            worker_id=self._worker_id,
            now_ms=self._now_ms,
        )
        if self.handle is not None:
            try:
                # 用到时才导入：模块级 `tools.subagent` 会把 `gateway` 拖进
                # `tools/__init__` → `cron_tool` → `cron.scheduler` 的循环导入
                # （`cron.scheduler` → `cron.delivery` → `gateway` 方向的反向链）。
                from ..tools.subagent import run_context_scope

                self._scope = run_context_scope(
                    run_id=self.handle.run_id,
                    owner_uid=self.handle.owner_uid,
                    owner_profile=self.handle.owner_profile,
                    project_id=self.handle.project_id,
                )
                self._scope.__enter__()
                self._heartbeat = asyncio.create_task(
                    _heartbeat_loop(self.handle), name=f"turn-root-hb:{self.handle.run_id}"
                )
            except Exception as exc:  # noqa: BLE001 - 绑上下文失败 ⇒ 降级为无上下文
                logger.warning("GatewayCore: 根 run 上下文绑定失败（本轮无 run context）: %s", exc)
                self._drop_scope()
                self._error_code = ""
                self._error_summary = ""
                handle, self.handle = self.handle, None
                if handle is not None:
                    finish_turn_root_run(
                        handle,
                        error_code="gateway_turn_context_bind_failed",
                        error_summary=f"bind failed: {type(exc).__name__}",
                    )
        return self

    async def __aexit__(self, exc_type: object, exc: BaseException | None, tb: object) -> bool:
        # ① 先停心跳、reset contextvar（无论结局如何都必须复位）
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            try:
                await self._heartbeat
            except (asyncio.CancelledError, Exception) as hb_exc:  # noqa: BLE001 - 旁路
                logger.debug("GatewayCore: 根 run 心跳任务退出: %s", hb_exc)
            self._heartbeat = None
        self._drop_scope()
        # ② 定结局 + 收尾（收尾失败只记 warning；不掩盖 body 的异常）
        handle = self.handle
        self.handle = None
        if handle is None:
            return False
        code = self._error_code
        summary = self._error_summary
        if exc_type is not None:
            code = code or CODE_TURN_AGENT_ERROR
            summary = summary or f"turn raised {exc_type.__name__}"
        elif not code and self._exit_reason and self._exit_reason != EXIT_REASON_COMPLETED:
            # 非 completed 的结局（context_overflow / max_turns_exhausted / interrupted…）
            code = CODE_TURN_ABNORMAL_EXIT
            summary = f"exit_reason={self._exit_reason}"
        finish_turn_root_run(handle, error_code=code, error_summary=summary)
        return False

    def _drop_scope(self) -> None:
        """reset contextvar（幂等）。"""
        scope, self._scope = self._scope, None
        if scope is None:
            return
        try:
            scope.__exit__(None, None, None)
        except Exception:
            logger.warning("GatewayCore: 根 run 上下文复位失败", exc_info=True)


def turn_scope(
    *,
    owner_uid: str,
    owner_profile: str,
    project_id: str | None = None,
    request_id: str = "",
    worker_id: str = "",
    now_ms: int | None = None,
) -> TurnScope:
    """构造本回合的 :class:`TurnScope`（``async with`` 用）。"""
    return TurnScope(
        owner_uid=owner_uid,
        owner_profile=owner_profile,
        project_id=project_id,
        request_id=request_id,
        worker_id=worker_id,
        now_ms=now_ms,
    )
