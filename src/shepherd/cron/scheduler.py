"""Cron scheduler — periodic job execution within the Gateway process.

依赖 croniter 解析标准 cron 表达式。在网关进程内运行两类任务：
系统级维护（curator / backup / cleanup）与实例自定义任务。

生命周期（控制态与运行态分离）:
- **控制态** ``status``：``active`` / ``suspended`` / ``disabled``
  —— 这条任务是否应当被调度
- **运行态** ``running_since``：此刻是否有实例正在执行（执行结束清空）

两者混用同一字段会产生一类严重缺陷：进程在执行中被终止时状态永久停在「运行中」，
而调度查询只挑「等待中」的任务，于是这条任务永久静默死亡。运行态单独记录后，
进程被 kill 只会留下 ``running_since``，超时由调度周期清理（僵尸占位清理），
控制态不被动过，任务重启后仍可被调度。

失败处理：连续失败达 ``MAX_CONSECUTIVE_FAILURES`` 次 → 自动暂停（``suspended``），
把失败变成一个可见状态，而不是每周期无声重试；同时**升级给人**（§十一 11.2：
停止自主重试、关闭自主通道、产出「需要人工介入」消息含失败历史）。

多实例排他：数据库租约（``cron_lease``）。**租约按归属 profile 命名**（``scheduler:<profile>``），
每个 profile 的网关各自持有自己的租约、只执行 ``owner = 自己`` 的到期任务（系统级维护任务
``created_by='system'`` 仍由任一实例原子占位执行）；无 profile 的调用（CLI / 测试 / 单机）
沿用全局租约名 ``scheduler`` 与全量到期任务（行为与历史一致）。租约过期（持有者崩溃）后由
同 owner 的下一个实例接管。单条任务落库前还要用 ``running_since IS NULL`` 做原子占位，
即使同一实例并发触发也只执行一次。

执行体（§二）：由 ``participation`` 显式声明参与程度（``script`` / ``hybrid`` / ``agent``），
由 ``cron/executor.py`` 按声明分发；智能体参与的两种模式按**归属智能体**重建环境
（配置 / 技能 / 凭据，§三 3.2），且使用隔离实例，不复用对话会话（§四）。

归属（§三）：所有任务（含纯脚本）都绑定 ``owner``；``created_by`` 单独记录「由谁创建」。
智能体不得登记「以其他智能体身份执行」的任务。

结果交付与反应（§十）：``delivery_target`` 决定去向（home / origin / 显式），
``reaction`` 决定是否唤醒归属智能体（``always`` / ``on_failure`` 默认 / ``never``），
平台能力不足时降级为文本且记录原因。

Story 触发（§2.3）与多智能体协作（§五）：智能体参与的任务可声明 Flow 模板与 Story
绑定模式（单例 / 每次新建 / 窗口期）——执行前定位/复用 Story 实例并把其持久状态注入
智能体（当前阶段 / 既往结论 / 失败依据），执行后把结论与进展写回 Story；
``steps`` 声明静态编排（步骤 + 承接者），逐步委派到看板并等待结果。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import croniter

from . import delivery as _delivery
from . import executor as _executor
from . import limits as _limits
from . import orchestration as _orchestration
from . import issue_carrier as _carrier
from . import agent_run_link as _runlink
from . import cross_owner as _cross_owner
from . import policy as _policy
from . import resource_locks as _locks
from . import time_bounds as _time_bounds
from . import run_outcomes as _outcomes
from .storage import (  # noqa: F401 - 兼容既有引用（tests/CLI 从本模块取这些名字）
    RUNTIME_DB_PATH,
    _TS_FMT,
    CronError,
    _connect,
    _fmt,
    _get_db_path,
    _now,
    _tx,
    audit_trail,
    ensure_schema,
    list_story_bindings,  # noqa: F401 - CLI `cron stories` 用
    open_run_log,
    record_job_audit,
)

logger = logging.getLogger("shepherd.cron")


class CronJobRunningError(CronError):
    """任务正被占用（``running_since`` 非空）—— 手动 run-once 不能与定时 / 另一轮并发。

    ``CronError`` 的子类：CLI / 既有调用方按 ``CronError`` 捕获的行为不变，
    工具层可以按这个更精确的类给出 ``rejected / job_running``。
    """


class CronResourceLockedError(CronError):
    """手动 run-once 撞上命名资源锁（041 · #123）—— 被别的任务持有。

    ``conflicts``：``[{name, job_id, holder_run_id, acquired_at, expires_at}]``。
    工具层按它返回 ``rejected / lock_conflict``（带冲突锁名 / 持有 job）。
    """

    def __init__(self, conflicts: list[dict[str, Any]], message: str | None = None) -> None:
        self.conflicts = conflicts
        names = ", ".join(str(c.get("name")) for c in conflicts) or "?"
        super().__init__(message or f"resource lock busy: {names}")


def _dedup_run_result(run: dict[str, Any], *, request_id: str) -> dict[str, Any]:
    """幂等命中既有 run 时的返回（#121）—— 不再审批、不再执行、不扣额度。

    终态（``succeeded`` / ``failed`` / ``cancelled`` / ``interrupted``）⇒ 按原 run 的结果
    回 ``ok`` / ``error``；仍在跑（``queued`` / ``running`` / ``waiting``）⇒ ``in_progress``。
    """
    run_status = str(run.get("status") or "")
    if run_status in ("queued", "running", "waiting"):
        status = "in_progress"
    else:
        status = "ok" if run_status == "succeeded" else "error"
    return {
        "status": status,
        "run_id": str(run.get("run_id") or ""),
        "run_status": run_status,
        "request_id": str(request_id or ""),
        "deduplicated": True,
    }


#: 批次 1/2 加进 flow.db 的**状态完整性新表**（14 张 = 023 的 12 + 024 的 2）。
#: 备份脚本逐张核对：只拷贝文件不足以说明「装全了」，缺表要响亮地说出来。
NEW_STATE_TABLES: tuple[str, ...] = (
    "project_members",
    "pending_grants",
    "project_field_defs",
    "task_dependencies",
    "task_claims",
    "runs",
    "git_identities",
    "pushed_commits",
    "delivery_manifests",
    "acceptance_tasks",
    "domain_events",
    "idempotency_keys",
    "gate_policy",
    "gate_tokens",
    # 0.7.1 · #260 M1：自定义字段五表（全局定义 / 值 / append-only 事件 / 项目选择两表）——
    # 只备份、不补 DDL；缺任一张即「装不全」响铃（同 023/024 的逐表核对口径）。
    "field_defs",
    "field_values",
    "field_events",
    "project_field_selections",
    "project_field_selection_items",
)


def _backup_sqlite(src_path: str, dst_path: str) -> None:
    """用 SQLite backup API 做**一致性**副本（WAL 安全；不要用 ``cp`` 拷在写的库）。"""
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def _rotate_backups(backup_dir: str, pattern: str, keep: int = 7) -> None:
    """同一族备份只留最近 ``keep`` 份（按文件名时间戳排序）。"""
    backups = sorted(Path(backup_dir).glob(pattern))
    for old in backups[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass


def _missing_tables(db_path: str, tables: tuple[str, ...]) -> list[str]:
    """副本里缺了哪些表（打不开库 ⇒ 全部算缺，不静默通过）。"""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return list(tables)
    try:
        present = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error:
        return list(tables)
    finally:
        conn.close()
    return [name for name in tables if name not in present]


# Default check interval: 60 seconds
DEFAULT_CHECK_INTERVAL = 60

# 连续失败达此阈值 → 自动暂停（§七）+ 升级给人（§十一 11.2）
MAX_CONSECUTIVE_FAILURES = 3

# 运行态僵尸占位超时（秒）：超过此值仍标着 running_since 视为持有者已崩溃
STALE_RUNNING_TIMEOUT = 3600

# 租约名前缀。全局调用（无 profile）用 ``LEASE_NAME`` 本身；按归属执行时用
# ``scheduler:<profile>``（每 profile 一个租约，互不阻塞 —— §六 owner-scoped 租约）。
LEASE_NAME = "scheduler"


def lease_name_for(profile: str | None) -> str:
    """按归属 profile 命名的租约名（无 profile ⇒ 全局租约名，保持历史行为）。"""
    p = (profile or "").strip()
    return f"{LEASE_NAME}:{p}" if p else LEASE_NAME

# 已知执行体类型；``agent`` 见 §二 2.1（三）
VALID_JOB_TYPES = ("script", "hybrid", "curator", "backup", "cleanup", "agent")

# 控制态取值（对外校验用）
VALID_STATUSES = ("active", "suspended", "disabled")

# 参与程度与执行体的合法组合（§二 2.1 ↔ 具体执行体）
#   script / curator / backup / cleanup → 纯脚本（无智能体参与）
#   hybrid → 脚本段 + 智能体段（job_type=script，脚本段跑 command）
#   agent  → 完全智能体主动执行（job_type=agent，必须带 prompt）
PARTICIPATION_MATRIX = {
    "script": ("script", "curator", "backup", "cleanup"),
    "hybrid": ("hybrid",),
    "agent": ("agent",),
}



def _get_db_path() -> str:
    return os.path.expanduser(
        os.environ.get("SHEPHERD_RUNTIME_DB_PATH", RUNTIME_DB_PATH)
    )


# ── 表达式校验与下次触发时间 ────────────────────────────────

def validate_schedule(schedule: str) -> str:
    """校验 cron 表达式；非法即抛 CronError（不得静默入库）。"""
    expr = (schedule or "").strip()
    if not expr:
        raise CronError("调度表达式为空 · empty schedule expression")
    try:
        ok = croniter.croniter.is_valid(expr)
    except Exception:
        ok = False
    if not ok:
        raise CronError(f"非法 cron 表达式 · invalid cron expression: {expr!r}")
    return expr


def compute_next_run(schedule: str, base: datetime | None = None) -> str:
    """按 cron 表达式计算 ``base`` 之后的下一次触发时间（本地时间字符串）。"""
    expr = validate_schedule(schedule)
    base = base or _now()
    return _fmt(croniter.croniter(expr, base).get_next(datetime))


# ── 租约 · Lease ───────────────────────────────────────────
# （连接 / 事务 / 时间口径 / schema 自愈 / 变更审计在 cron/storage.py，
#   调度、交付、执行体三个模块共用，避免循环导入。）

def _lease_owner(owner: str | None = None) -> str:
    """租约持有者标识：主机名 + 进程号（多实例下唯一）。"""
    return owner or f"{socket.gethostname()}:{os.getpid()}"


class CronLease:
    """数据库租约 —— 保证同一 runtime.db 上只有一个调度循环在跑。

    获取/续约使用 ``BEGIN IMMEDIATE``（写锁），并发实例被 SQLite 串行化，
    因此「同一时刻只有一个持有者」是数据库层面保证的，不依赖应用层时序。
    """

    def __init__(self, name: str = LEASE_NAME, owner: str | None = None,
                 ttl_seconds: float | None = None):
        self.name = name
        self.owner = _lease_owner(owner)
        self.ttl_seconds = float(ttl_seconds) if ttl_seconds else 180.0

    def acquire(self, ttl_seconds: float | None = None) -> bool:
        """尝试获取或续约租约；返回是否持有。"""
        ttl = float(ttl_seconds or self.ttl_seconds)
        now = time.time()
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT owner, expires_at FROM cron_lease WHERE name = ?",
                (self.name,),
            ).fetchone()
            held = False
            if row is None:
                conn.execute(
                    """INSERT INTO cron_lease (name, owner, expires_at, updated_at)
                       VALUES (?, ?, ?, ?)""",
                    (self.name, self.owner, now + ttl, _fmt(_now())),
                )
                held = True
            elif row["owner"] == self.owner or float(row["expires_at"]) <= now:
                conn.execute(
                    """UPDATE cron_lease SET owner = ?, expires_at = ?, updated_at = ?
                       WHERE name = ?""",
                    (self.owner, now + ttl, _fmt(_now()), self.name),
                )
                held = True
            conn.commit()
            return held
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def holder(self) -> str | None:
        """当前租约持有者（未持有或已过期则为 None）。"""
        with _tx() as conn:
            row = conn.execute(
                "SELECT owner, expires_at FROM cron_lease WHERE name = ?",
                (self.name,),
            ).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) <= time.time():
            return None
        return str(row["owner"])

    def release(self) -> None:
        """主动释放（仅当自己是持有者）。"""
        with _tx() as conn:
            conn.execute(
                "DELETE FROM cron_lease WHERE name = ? AND owner = ?",
                (self.name, self.owner),
            )


# ── 任务定义与操作（CLI / 智能体工具共用）────────────────────

def get_job(job_id: str) -> dict[str, Any] | None:
    ensure_schema()
    with _tx() as conn:
        row = conn.execute("SELECT * FROM cron_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_jobs() -> list[dict[str, Any]]:
    ensure_schema()
    with _tx() as conn:
        rows = conn.execute("SELECT * FROM cron_jobs ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def _normalize_created_by(created_by: str | None) -> str:
    """创建者标识：``agent:<profile>`` / ``cli:<user>`` / ``system``。"""
    who = (created_by or "").strip()
    if who:
        return who
    env_profile = os.environ.get("SHEPHERD_PROFILE")
    if env_profile:
        return f"agent:{env_profile}"
    return "cli:unknown"


def _validate_ownership(
    owner: str,
    created_by: str,
    *,
    cross_owner_approval: str | None = None,
) -> tuple[str, dict[str, str] | None]:
    """归属校验（§三 3.1 / 3.3）——所有任务（含纯脚本）必须绑定归属智能体。

    - 归属不得为空（纯脚本也要：脚本读写外部系统同样需要确定「用谁的身份」）
    - 智能体**不得**创建「以其他智能体身份执行」的任务（等于借用他人权限）
    - 唯一的例外是**人类审批过的跨归属登记**（#173）：``created_by=agent:<caller>`` 且
      ``owner != caller`` 时，只有带上有效的审批证明（``cross_owner_approval`` = 审批单 id）
      才放行 —— 校验（已批准 / 人决策 / 目标一致 / 一次性）全在
      :mod:`shepherd.cron.cross_owner`；没有证明 ⇒ 照旧拒绝（边界不变）。

    Returns:
        ``(owner, proof)`` —— ``proof`` 为审批证明详情（非跨归属 / 无审批路径 ⇒ ``None``）。
    """
    who = (owner or "").strip()
    if not who:
        raise CronError("任务必须声明归属智能体 · job must declare an owner")
    proof: dict[str, str] | None = None
    if created_by.startswith("agent:"):
        creator = created_by.split(":", 1)[1]
        if who != creator:
            aid = (cross_owner_approval or "").strip()
            if not aid:
                raise CronError(
                    f"不得以其他智能体身份登记任务 · agent {creator!r} may not create a job "
                    f"owned by {who!r}（越权 · cross-owner registration denied；"
                    f"跨归属登记需人类审批 · a human-approved cross-owner approval is required）"
                )
            proof = _cross_owner.verify_approval(aid, owner=who, caller=creator)
    return who, proof


def _validate_participation(
    participation: str | None,
    job_type: str,
    *,
    agent_segment: str | None,
    handoff_format: str | None,
    command: str | None,
    prompt: str | None,
) -> tuple[str, str | None, str | None]:
    """执行体分级校验（§二 2.2）：参与程度 / 接管环节 / 交接物格式必须显式自洽。"""
    mode = (participation or "").strip() or (
        "agent" if job_type == "agent" else "hybrid" if job_type == "hybrid" else "script"
    )
    if mode not in _executor.PARTICIPATION_MODES:
        raise CronError(
            f"未知参与程度 · unknown participation: {mode!r} "
            f"(valid: {', '.join(_executor.PARTICIPATION_MODES)})"
        )

    allowed = PARTICIPATION_MATRIX[mode]
    if job_type not in allowed:
        raise CronError(
            f"参与程度与执行体不匹配 · participation {mode!r} cannot use job type "
            f"{job_type!r} (allowed: {', '.join(allowed)})"
        )

    segment = (agent_segment or "").strip() or None
    handoff = (handoff_format or "").strip().lower() or None

    if mode == "script":
        if segment or handoff:
            raise CronError(
                "纯脚本任务不声明接管环节与交接物 · script jobs declare neither "
                "agent_segment nor handoff_format"
            )
        return mode, None, None

    # hybrid / agent：必须声明智能体接管的环节（§二 2.2 边界不清的两类问题）
    if not segment:
        raise CronError(
            f"参与程度 {mode!r} 必须声明智能体接管环节 · agent_segment is required "
            f"for participation={mode!r}"
        )
    if mode == "hybrid":
        if not (command or "").strip():
            raise CronError("hybrid 任务必须提供脚本段命令 · hybrid job requires --command")
        if not handoff:
            raise CronError(
                "hybrid 任务必须声明交接物格式 · hybrid job requires --handoff-format"
            )
        if handoff not in _executor.HANDOFF_FORMATS:
            raise CronError(
                f"未知交接物格式 · unknown handoff format: {handoff!r} "
                f"(valid: {', '.join(_executor.HANDOFF_FORMATS)})"
            )
        return mode, segment, handoff

    # agent：完全智能体主动执行
    if not (prompt or "").strip():
        raise CronError("agent 任务必须提供 --prompt · agent job requires a prompt")
    if handoff:
        raise CronError(
            "agent 参与程度没有脚本段，不声明交接物 · agent participation has no handoff"
        )
    return mode, segment, None


def create_job(
    *,
    name: str,
    schedule: str,
    job_type: str,
    job_id: str | None = None,
    owner: str | None = None,
    created_by: str | None = None,
    participation: str | None = None,
    agent_segment: str | None = None,
    handoff_format: str | None = None,
    delivery_target: str = "home",
    origin: str | None = None,
    reaction: str = "on_failure",
    wake_budget_per_hour: int | None = None,
    command: str | None = None,
    prompt: str | None = None,
    skills: str | None = None,
    flow: str | None = None,
    story_binding: str | None = None,
    story_window: str | None = None,
    steps: Any = None,
    max_runs: int | None = None,
    timeout_seconds: int = 600,
    until: str | None = None,
    max_runs_limit: int | None = None,
    reason: str | None = None,
    cross_owner_approval: str | None = None,
    misfire_policy: str | None = None,
    max_lateness_seconds: int | None = None,
    overlap_policy: str | None = None,
    max_jitter_seconds: int | None = None,
    resource_locks: Any = None,
) -> dict[str, Any]:
    """登记一条任务。任一声明不自洽 → 抛 CronError 且不入库。

    - 表达式非法 / 类型未知 / id 冲突 / 归属越权 / 参与程度与执行体不匹配 /
      投递目标未授权 —— 全部在入库前拦下（§九：不得静默入库）
    - 智能体创建的任务，归属只能是创建者自己（§三 3.3）；跨归属登记（#173）唯一的
      例外是带上人类审批证明 ``cross_owner_approval``（审批单 id，校验一次性消费见
      :mod:`shepherd.cron.cross_owner`）
    - Story 触发声明（§2.3）：Flow 模板 + 绑定模式 + 窗口期粒度必须自洽
    - 静态编排（§五）：steps 声明「步骤 + 承接者」，仅智能体参与的任务可声明
    - 时间上限（#521）：``until`` 可选；归一化为本地朴素时间并同时写 ``base_until``；
      归一化后必须 > 现在（否则 ``until_in_past``），不合法的写法 ``until_invalid``
    - ``max_runs_limit``：调用方（工具层）的生效上限。``max_runs`` 超过内置默认时
      在 ``(created)`` 审计行追加 ``/max_runs_limit=<上限>``，让审计链能回答
      「这条额度更高的任务为什么被放行」
    """
    ensure_schema()

    expr = validate_schedule(schedule)

    job_type = (job_type or "").strip()
    if job_type not in VALID_JOB_TYPES:
        raise CronError(
            f"未知执行体类型 · unknown job type: {job_type!r} "
            f"(valid: {', '.join(VALID_JOB_TYPES)})"
        )

    if not (name or "").strip():
        raise CronError("任务名称不能为空 · job name is required")

    jid = (job_id or "").strip() or f"job-{uuid.uuid4().hex[:8]}"
    if any(ch.isspace() for ch in jid):
        raise CronError(f"任务 id 不得包含空白 · invalid job id: {jid!r}")

    if max_runs is not None and int(max_runs) <= 0:
        raise CronError("--max-runs 必须为正整数 · --max-runs must be a positive integer")
    if int(timeout_seconds) <= 0:
        raise CronError("--timeout 必须为正整数 · --timeout must be a positive integer")

    # 时间上限（#521）：归一化 + 必须是未来（工具层已校过一次，这里再校 —— 与
    # ``schedule`` 同款双保险：直接调 scheduler 的路径同样不得落库一个非法期限）
    until_norm: str | None = None
    if until is not None and str(until).strip():
        try:
            until_norm = _time_bounds.normalize_until(until)
            if until_norm is not None:
                _time_bounds.ensure_future(until_norm)
        except _time_bounds.UntilError as exc:
            raise CronError(str(exc)) from None

    # ── 归属（§三）──
    who = _normalize_created_by(created_by)
    owner, cross_owner_proof = _validate_ownership(
        owner or os.environ.get("SHEPHERD_PROFILE") or "",
        who,
        cross_owner_approval=cross_owner_approval,
    )

    # ── 执行体分级（§二 2.2）──
    mode, segment, handoff = _validate_participation(
        participation, job_type,
        agent_segment=agent_segment, handoff_format=handoff_format,
        command=command, prompt=prompt,
    )
    if job_type == "script" and mode == "script" and not (command or "").strip():
        raise CronError("script 任务必须提供 --command · script job requires a command")

    # ── Story 触发声明（§2.3）──
    flow_name, binding, window = _carrier.validate_story_declaration(
        participation=mode, flow=flow, story_binding=story_binding, story_window=story_window,
    )

    # ── 静态编排（§五 5.3）──
    steps_json = _orchestration.validate_steps(steps, participation=mode)

    # ── 结果交付与反应（§十）──
    reaction = (reaction or "on_failure").strip()
    if reaction not in _delivery.REACTIONS:
        raise CronError(
            f"非法反应策略 · invalid reaction: {reaction!r} "
            f"(valid: {', '.join(_delivery.REACTIONS)})"
        )
    delivery_target = _delivery.validate_delivery_target(owner, delivery_target)
    budget = 6 if wake_budget_per_hour is None else int(wake_budget_per_hour)
    if budget < 0:
        raise CronError("--wake-budget 不得为负 · --wake-budget must be >= 0")

    # ── 调度策略（#123）：校验 + 缺省补齐（缺省值逐项等于现状）──
    policy_fields: dict[str, Any] = dict(_policy.DEFAULT_POLICY)
    try:
        policy_fields.update(
            _policy.normalize_policy_fields(
                misfire_policy=misfire_policy,
                max_lateness_seconds=max_lateness_seconds,
                overlap_policy=overlap_policy,
                max_jitter_seconds=max_jitter_seconds,
                resource_locks=resource_locks,
            )
        )
    except _policy.PolicyError as exc:
        raise CronError(str(exc)) from None

    next_run, applied_jitter = _policy.next_run_with_policy(
        {"id": jid, "schedule": expr, **policy_fields}
    )
    now_str = _fmt(_now())

    with _tx() as conn:
        if conn.execute("SELECT id FROM cron_jobs WHERE id = ?", (jid,)).fetchone():
            raise CronError(f"任务 id 已存在 · job id already exists: {jid}")
        if cross_owner_proof is not None:
            # #173：跨归属登记的审批单是一次性凭据 —— 消费记录与任务落库**同一事务**
            # （重放 / 后续失败都不会留下半截：要么都成，要么都不成）
            _cross_owner.consume_approval(
                conn,
                proof=cross_owner_proof,
                job_id=jid,
                owner=owner,
                caller=who.split(":", 1)[1],
                reason=reason,
            )
        conn.execute(
            """INSERT INTO cron_jobs
               (id, name, schedule, job_type, owner, created_by, skills, prompt, command,
                participation, agent_segment, handoff_format, delivery_target, origin,
                reaction, wake_budget_per_hour, flow, story_binding, story_window, steps,
                status, next_run_at, run_count, max_runs, base_max_runs,
                timeout_seconds, until, base_until, created_at, updated_at,
                misfire_policy, max_lateness_seconds, overlap_policy, max_jitter_seconds,
                next_run_jitter_seconds, resource_locks)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       ?, ?, ?, ?,
                       'active', ?, 0, ?, ?, ?, ?, ?, ?, ?,
                       ?, ?, ?, ?, ?, ?)""",
            (jid, name.strip(), expr, job_type, owner, who, skills, prompt,
             (command or "").strip() or None, mode, segment, handoff, delivery_target,
             (origin or os.environ.get("SHEPHERD_ORIGIN") or None), reaction, budget,
             flow_name, binding, window, steps_json,
             next_run, max_runs, max_runs, int(timeout_seconds),
             until_norm, until_norm, now_str, now_str,
             policy_fields["misfire_policy"], policy_fields["max_lateness_seconds"],
             policy_fields["overlap_policy"], policy_fields["max_jitter_seconds"],
             int(applied_jitter), policy_fields["resource_locks"]),
        )

    record_job_audit(
        jid, changed_by=who, field="(created)",
        new_value=f"{job_type}/{mode}/owner={owner}"
                  + (f"/flow={flow_name}/story={binding}" if binding != "none" else "")
                  + (f"/steps={len(_orchestration.parse_steps(steps_json))}" if steps_json else "")
                  + (f"/approval={cross_owner_proof['approval_id']}" if cross_owner_proof else "")
                  + _max_runs_limit_audit(max_runs, max_runs_limit),
        reason=reason,
    )
    logger.info("Cron job created: %s (%s, %s, owner=%s)", jid, expr, job_type, owner)
    return get_job(jid)  # type: ignore[return-value]


def _max_runs_limit_audit(max_runs: Any, max_runs_limit: int | None) -> str:
    """``(created)`` 审计段 ``/max_runs_limit=<生效上限>``（仅在超额放行时写）。

    判据：给了生效上限**且** ``max_runs`` 超过内置默认 —— 只有这时才需要回答
    「这条额度更高的任务为什么被放行」。缺省额度（<= 内置默认）或人类 CLI
    （未传生效上限）不追加。
    """
    if max_runs is None or max_runs_limit is None:
        return ""
    from ..config_loader import DEFAULT_CONFIG

    builtin = int(DEFAULT_CONFIG["tools"]["cron"]["max_runs_limit"])
    if int(max_runs) <= builtin:
        return ""
    return f"/max_runs_limit={int(max_runs_limit)}"


# 允许通过 update_job 修改的字段（白名单）
UPDATABLE_FIELDS = (
    "name", "schedule", "command", "prompt", "skills", "max_runs", "timeout_seconds",
    "participation", "agent_segment", "handoff_format",
    "delivery_target", "origin", "reaction", "wake_budget_per_hour",
    "flow", "story_binding", "story_window", "steps", "until",
    # 041（#123）：调度策略（校验与规范化见 update_job）
    "misfire_policy", "max_lateness_seconds", "overlap_policy",
    "max_jitter_seconds", "resource_locks",
)


def update_job(
    job_id: str,
    changes: dict[str, Any],
    *,
    changed_by: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """修改任务定义并留痕（§十一 11.3：谁改的 / 何时 / 改了什么 / 为什么）。

    智能体修改任务时同样受归属边界约束：只能改自己名下的任务。
    """
    ensure_schema()
    job = get_job(job_id)
    if job is None:
        raise CronError(f"任务不存在 · cron job not found: {job_id}")

    if changed_by.startswith("agent:"):
        creator = changed_by.split(":", 1)[1]
        if str(job.get("owner") or "") != creator:
            raise CronError(
                f"不得修改他人名下的任务 · agent {creator!r} may not modify a job "
                f"owned by {job.get('owner')!r}"
            )

    unknown = [k for k in changes if k not in UPDATABLE_FIELDS]
    if unknown:
        raise CronError(
            f"不可修改的字段 · fields not updatable: {', '.join(sorted(unknown))} "
            f"(allowed: {', '.join(UPDATABLE_FIELDS)})"
        )

    # 先校验后写：schedule 变化要重算下次触发；参与程度变化要重新自洽
    merged = dict(job)
    merged.update(changes)
    if "schedule" in changes:
        merged["schedule"] = validate_schedule(str(changes["schedule"]))
    if "participation" in changes or "agent_segment" in changes or "handoff_format" in changes:
        mode, segment, handoff = _validate_participation(
            merged.get("participation"), str(merged.get("job_type")),
            agent_segment=merged.get("agent_segment"),
            handoff_format=merged.get("handoff_format"),
            command=merged.get("command"), prompt=merged.get("prompt"),
        )
        changes = {**changes, "participation": mode}
        if "agent_segment" in changes or mode == "script":
            changes["agent_segment"] = segment
        if "handoff_format" in changes or mode != "hybrid":
            changes["handoff_format"] = handoff
    # Story 触发声明（§2.3）与静态编排（§五）：任一相关字段变化都要重新自洽
    if {"participation", "flow", "story_binding", "story_window", "steps"} & set(changes):
        flow_name, binding, window = _carrier.validate_story_declaration(
            participation=str(merged.get("participation") or "script"),
            flow=merged.get("flow"),
            story_binding=merged.get("story_binding"),
            story_window=merged.get("story_window"),
        )
        changes["flow"] = flow_name
        changes["story_binding"] = binding
        changes["story_window"] = window
        if "steps" in changes:
            changes["steps"] = _orchestration.validate_steps(
                changes["steps"], participation=str(merged.get("participation") or "script")
            )
        elif str(merged.get("steps") or "").strip():
            # 参与程度降级为纯脚本时，编排声明必须一并清除（否则是无主的孤儿声明）
            if str(merged.get("participation") or "") == "script":
                changes["steps"] = None
    if "delivery_target" in changes:
        changes = {
            **changes,
            "delivery_target": _delivery.validate_delivery_target(
                str(merged.get("owner") or ""), str(changes["delivery_target"])
            ),
        }
    if "reaction" in changes and str(changes["reaction"]) not in _delivery.REACTIONS:
        raise CronError(
            f"非法反应策略 · invalid reaction: {changes['reaction']!r} "
            f"(valid: {', '.join(_delivery.REACTIONS)})"
        )
    if "until" in changes:
        # 时间上限（#521）：None / 空串 = 清除（人类 CLI 的 --clear-until）；
        # 非空 = 归一化 + 必须未来（工具层已校过一次，调度层再校 —— 双保险）
        raw_until = changes["until"]
        if raw_until is None or not str(raw_until).strip():
            changes["until"] = None
        else:
            try:
                normalized_until = _time_bounds.normalize_until(raw_until)
                if normalized_until is not None:
                    _time_bounds.ensure_future(normalized_until)
            except _time_bounds.UntilError as exc:
                raise CronError(str(exc)) from None
            changes["until"] = normalized_until

    # 调度策略（#123）：给出即校验并规范化；未出现在 changes 里的字段保持原值。
    if any(k in changes for k in _policy.POLICY_FIELDS):
        try:
            normalized_policy = _policy.normalize_policy_fields(
                misfire_policy=changes.get("misfire_policy") if "misfire_policy" in changes else None,
                max_lateness_seconds=(
                    changes.get("max_lateness_seconds")
                    if "max_lateness_seconds" in changes else None
                ),
                overlap_policy=changes.get("overlap_policy") if "overlap_policy" in changes else None,
                max_jitter_seconds=(
                    changes.get("max_jitter_seconds") if "max_jitter_seconds" in changes else None
                ),
                resource_locks=changes.get("resource_locks") if "resource_locks" in changes else None,
            )
        except _policy.PolicyError as exc:
            raise CronError(str(exc)) from None
        changes = {**changes, **normalized_policy}
        merged.update(normalized_policy)

    now_str = _fmt(_now())
    next_run_after_update: str | None = None
    applied_jitter: int = 0
    if "schedule" in changes or "max_jitter_seconds" in changes:
        # 下次触发（含抖动；#123）—— 与 create / 收尾 / 跳过推进同一入口
        next_run_after_update, applied_jitter = _policy.next_run_with_policy(
            merged, base=_now()
        )
    with _tx() as conn:
        if "schedule" in changes:
            conn.execute(
                "UPDATE cron_jobs SET schedule = ?, updated_at = ? WHERE id = ?",
                (merged["schedule"], now_str, job_id),
            )
        if next_run_after_update is not None:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ?, next_run_jitter_seconds = ?, "
                "updated_at = ? WHERE id = ?",
                (next_run_after_update, int(applied_jitter or 0), now_str, job_id),
            )
        for field, value in changes.items():
            if field == "schedule":
                continue
            conn.execute(
                f"UPDATE cron_jobs SET {field} = ?, updated_at = ? WHERE id = ?",
                (value, now_str, job_id),
            )
        if "max_runs" in changes:
            # 额度定义变更（人 / 命令行）：bounded 基线跟着走；耗尽提醒重新计数；
            # 上限已提到 run_count 之上 ⇒ 旧「已耗尽」停止原因不再成立，清掉。
            conn.execute(
                "UPDATE cron_jobs SET base_max_runs = ?, exhaustion_notified_at = NULL, "
                "stop_reason = CASE WHEN run_count < ? THEN NULL ELSE stop_reason END, "
                "updated_at = ? WHERE id = ?",
                (changes["max_runs"], changes["max_runs"], now_str, job_id),
            )
        if "until" in changes:
            # 时间上限的定义变更（人 / 命令行，或智能体收紧）：基线跟着走
            # （正如 max_runs 同时写 base_max_runs）—— 已生效的批准仍留在
            # cron_grants 轨迹里，但不再抬高上限。
            conn.execute(
                "UPDATE cron_jobs SET base_until = ?, updated_at = ? WHERE id = ?",
                (changes["until"], now_str, job_id),
            )

    for field, value in changes.items():
        if str(job.get(field) or "") == str(value or ""):
            continue
        record_job_audit(
            job_id, changed_by=changed_by, field=field,
            old_value=job.get(field), new_value=value, reason=reason,
        )
    logger.info("Cron job %s updated by %s: %s", job_id, changed_by, sorted(changes))
    return get_job(job_id)  # type: ignore[return-value]


def set_job_status(job_id: str, status: str, *, changed_by: str | None = None,
                   reason: str | None = None) -> bool:
    """启用/停用任务（手动控制态切换）。返回是否命中。"""
    if status not in VALID_STATUSES:
        raise CronError(f"非法状态 · invalid status: {status!r}")
    ensure_schema()
    now_str = _fmt(_now())
    with _tx() as conn:
        row = conn.execute(
            "SELECT schedule, status, attention_required FROM cron_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return False
        # 启用时重算下次触发（避免启用后仍带一个过期时间点）；同时清掉失败计数、
        # 升级标记与自主通道关闭时间 —— 人处理过 = 自主重试通道重新打开（§十一 11.2）
        if status == "active":
            next_run = compute_next_run(row["schedule"])
            conn.execute(
                """UPDATE cron_jobs SET status = ?, next_run_at = ?, fail_count = 0,
                   last_error = NULL, attention_required = 0, retry_closed_at = NULL,
                   stop_reason = NULL, exhaustion_notified_at = NULL,
                   updated_at = ? WHERE id = ?""",
                (status, next_run, now_str, job_id),
            )
        else:
            conn.execute(
                "UPDATE cron_jobs SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_str, job_id),
            )
    record_job_audit(
        job_id, changed_by=changed_by or _normalize_created_by(None), field="status",
        old_value=row["status"], new_value=status, reason=reason,
    )
    logger.info("Cron job %s → %s", job_id, status)
    return True


def remove_job(job_id: str, *, changed_by: str | None = None) -> bool:
    """移除任务（连同运行日志与唤醒记录）。返回是否命中。"""
    ensure_schema()
    with _tx() as conn:
        if conn.execute("SELECT id FROM cron_jobs WHERE id = ?", (job_id,)).fetchone() is None:
            return False
        conn.execute("DELETE FROM cron_run_log WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM cron_wake_inbox WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM cron_jobs WHERE id = ?", (job_id,))
    record_job_audit(
        job_id, changed_by=changed_by or _normalize_created_by(None),
        field="(removed)", reason="任务移除 · job removed",
    )
    logger.info("Cron job removed: %s", job_id)
    return True


# ── 执行留痕 · Run trace ──────────────────────────────────────
# 判据（docs/design/scheduling.md §1.3 一致性检查第 2 条）：**每次执行都落一次可查的
# 留痕（成功 / 失败 / 跳过 / 被取消都算），且至少有一处人类可读**。
#
# 在此之前：每次 job 执行的唯一痕迹是 ``cron_run_log`` 里一行 DB 记录，日志里一个字
# 都没有 —— 一次故障要靠翻源码 + 查 DB + 猜日志顺序才能定位。
#
# 🔴 **为什么是 ``print`` 而不是 ``logger.*``**：本仓网关从不调用 ``logging.basicConfig``，
# 只靠 logger 的痕迹在生产（journald）**看不见**（团队约定见
# ``shepherd/gateway/storm_fuse.py`` 的模块注释）。``logger.*`` 那几行照旧保留，
# 它们服务于直接跑模块 / 已配好 handler 的场景。
#
# 🔴 **留痕口径与持久化口径分开**：这一行说人话（触发来源含 ``catch-up`` 这种**展示
# 口径**取值），``cron_run_log.trigger_kind`` 仍只记 ``scheduled`` / ``manual``
# —— 持久化取值集合是契约，不在这里新造（见 :func:`run_trigger_source`）。

# 产出摘要截断长度（留痕恒为一行，防止把整份 stdout 灌进 journal）
RUN_TRACE_PREVIEW_CHARS = 120

# 产出摘要优先取哪几个字段（人话优先，取不到才退回整份结果）
# ``response`` = 智能体段返回的正文（cron/executor.py）；``reason`` 兜失败原因
_TRACE_PREVIEW_KEYS = ("reply", "response", "output", "summary", "stdout", "reason")

# 展示口径的第三种触发来源：定时任务**到点时调度不在**（槽位已过期 ⇒ 这一轮是补跑）。
# ⚠️ 只用于留痕措辞 —— **不**进 ``storage.TRIGGER_KINDS``（那是对外校验的取值集合）。
TRIGGER_CATCH_UP = "catch-up"


def run_trigger_source(
    trigger_kind: str,
    *,
    slot: str | None = None,
    check_interval: float = DEFAULT_CHECK_INTERVAL,
    now: datetime | None = None,
) -> str:
    """这一轮**怎么被触发的**（留痕口径）· Human-readable trigger source.

    - ``manual``    —— 人工触发（``cron run-once`` / 修好失败后的重跑）
    - ``catch-up``  —— 定时任务，但**到点时调度不在**：槽位（``next_run_at``）已过期
      超过一个检查周期 ⇒ 这一轮是恢复后的补跑，不是按时到达
    - ``scheduled`` —— 定时任务，在检查周期内按时发现

    只决定**这一行留痕怎么措辞**：持久化口径不变，``cron_run_log.trigger_kind``
    仍取 :func:`storage.normalize_trigger_kind` 认可的值（未知值照旧拒绝）。
    """
    kind = _carrier.normalize_trigger_kind(trigger_kind)
    interval = float(check_interval or 0)
    if kind != _carrier.TRIGGER_SCHEDULED or not slot or interval <= 0:
        return kind
    try:
        slot_at = datetime.strptime(str(slot)[:19], _TS_FMT)
    except Exception:  # noqa: BLE001 - 槽位不可解析 ⇒ 不硬套补跑口径
        return kind
    overdue = ((now or _now()) - slot_at).total_seconds()
    return TRIGGER_CATCH_UP if overdue > interval else kind


def result_preview(result: Any, *, limit: int = RUN_TRACE_PREVIEW_CHARS) -> str:
    """产出摘要（截断、压平为一行）· One-line preview of a run result."""
    text = ""
    if isinstance(result, dict):
        for key in _TRACE_PREVIEW_KEYS:
            value = result.get(key)
            if value not in (None, "", {}, []):
                text = str(value)
                break
    if not text:
        text = str(result)
    text = " ".join(text.split())  # 换行 / 连续空白压平 ⇒ 留痕恒为一行
    if len(text) > limit:
        text = text[:limit] + "…"
    return text or "(空)"


def format_run_trace(
    job: dict[str, Any],
    *,
    source: str,
    status: str,
    duration_ms: int,
    result: Any,
    run_id: str | None = None,
) -> str:
    """执行留痕一行 · The single human-readable run trace line.

    含：任务 id / 名称 / 归属 / 触发来源 / 状态 / 耗时 / 产出摘要（截断），
    以及 0.3.1 起的 ``run_id``（指向 flow.db ``agent_runs``；没有 run 的
    旧轮次 / 跳过回合记 ``-``，不伪造）。排障时 ``journalctl`` 里直接看这一行即可，
    再按 ``run_id`` 去读 run / attempt。
    """
    return (
        f"🕐 [cron] 执行留痕 · run trace — job={job.get('id')} "
        f"name={job.get('name') or '(未命名)'} owner={job.get('owner') or '(未声明)'} "
        f"trigger={source} status={status} "
        f"run_id={str(run_id or '').strip() or '-'} "
        f"elapsed={int(duration_ms)}ms output={result_preview(result)}"
    )


# ── Cron scheduler ────────────────────────────────────────────

async def _cancel_and_wait(task: "asyncio.Task[Any]", *, timeout: float = 5.0) -> None:
    """取消任务并有界等待其收尾（子进程清理见 ``_run_script`` 的 CancelledError 分支）。

    必须**有界**：取消后不无限等待执行体；超时后放弃等待，读结果以免告警。
    """
    if not task.done():
        task.cancel()
    try:
        await asyncio.wait({task}, timeout=timeout)
    except Exception:  # noqa: BLE001 - 收尾是旁路
        pass
    if task.done():
        try:
            task.result()
        except BaseException:  # noqa: BLE001 - 取走结果/异常，避免「未取回」告警
            pass


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """杀掉脚本子进程**及其子进程**（脚本跑在独立进程组 ⇒ 整组 SIGKILL，不留孤儿）。

    ``_run_script`` 以 ``start_new_session=True`` 起 shell，因此 ``proc.pid`` 即组长；
    只 ``proc.kill()`` 杀不掉 shell 起的后台子进程。已退出 / 组不存在时退回单杀。
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


class CronScheduler:
    """周期任务调度器（网关进程内运行，多实例经数据库租约排他）。"""

    def __init__(
        self,
        check_interval: int | float = DEFAULT_CHECK_INTERVAL,
        *,
        profile: str | None = None,
        owner: str | None = None,
        lease_ttl: float | None = None,
        stale_running_timeout: float = STALE_RUNNING_TIMEOUT,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
        agent_runner: Any = None,
        delivery: Any = None,
        wake_handler: Any = None,
        delegate_poll_interval: float | None = None,
        heartbeat_interval: float | None = None,
    ):
        self.check_interval = check_interval
        self.profile = (profile or "").strip() or None
        # 租约按归属 profile 命名（§六 owner-scoped 租约）：A 的网关持有 ``scheduler:A``，
        # 不会阻塞 B 的网关；无 profile（CLI / 测试）沿用全局名，行为与历史一致。
        self.lease = CronLease(
            name=lease_name_for(self.profile),
            owner=owner,
            ttl_seconds=lease_ttl or max(3 * float(check_interval), 30.0),
        )
        self.stale_running_timeout = float(stale_running_timeout)
        self.max_consecutive_failures = int(max_consecutive_failures)
        # 智能体执行体（§二 2.1 二三）：默认按归属重建环境后跑隔离 agent 轮次；
        # 测试与宿主可注入替身，避免真调 LLM。
        self.agent_runner = agent_runner or _executor.default_agent_runner
        # 结果交付器（§十 10.2）：默认按平台适配形态，能力不足降级为文本。
        self.delivery = delivery or _delivery.CronDelivery()
        # 同进程唤醒处理器（§十 10.3）：结果投递给归属智能体时免等轮询。
        self.wake_handler = wake_handler
        # 静态编排的委派轮询间隔（§五）：默认取委派模块默认值，验收/测试可调小。
        self.delegate_poll_interval = (
            float(delegate_poll_interval) if delegate_poll_interval is not None
            else float(_orchestration.DELEGATE_POLL_SECONDS)
        )
        # run 租约心跳周期（S3-b）：默认 30s（lease 90s，与 flow 生命周期同真源）；
        # 测试注入短周期以验证 stale_attempt 的取消行为。
        self.heartbeat_interval = (
            float(heartbeat_interval) if heartbeat_interval is not None
            else float(_runlink.HEARTBEAT_INTERVAL_SECONDS)
        )

    # ── 主循环 ────────────────────────────────────────────────

    async def run(self, stop: asyncio.Event | None = None) -> None:
        """主调度循环。``stop`` 置位后退出（测试与优雅停机用）。"""
        ensure_schema()
        logger.info(
            "Cron scheduler started (check=%ss, lease=%ss, owner=%s)",
            self.check_interval, self.lease.ttl_seconds, self.lease.owner,
        )

        self._seed_system_jobs()

        while not (stop is not None and stop.is_set()):
            try:
                await self.tick()
            except Exception:
                logger.exception("Cron scheduler tick error")

            try:
                if stop is not None:
                    await asyncio.wait_for(stop.wait(), timeout=float(self.check_interval))
                else:
                    await asyncio.sleep(float(self.check_interval))
            except asyncio.TimeoutError:
                pass

        logger.info("Cron scheduler stopped (owner=%s)", self.lease.owner)

    async def tick(self) -> dict[str, Any]:
        """一个调度周期：取租约 → 清僵尸 → 到期扫除 → 取到期任务 → 原子占位 → 执行。

        未持有租约的实例不查询不执行（多实例排他）。有 ``profile`` 时只执行归属自己的
        到期任务（系统维护任务除外），别家到期的任务计入 ``deferred`` —— 它们留在
        原处等归属 profile 的网关醒来执行，不静默丢失。
        """
        if not self.lease.acquire():
            logger.debug(
                "Cron tick skipped — lease held by %s", self.lease.holder()
            )
            return {"lease": False, "zombies": 0, "expired": 0, "due": 0, "executed": 0}

        zombies = self._cleanup_zombies()
        # 041（#123）：回收过期命名资源锁（持有者崩溃 / 进程被杀留给 TTL 收口）
        self._cleanup_expired_locks()
        # 时间上限扫除（#521 §4.2 ①）：在「取到期任务」之前 —— 已过 until 的任务
        # 先停掉，不再进入执行（逾期槽位不补跑）；不等它下一个槽位。
        expired = self._expire_jobs(_now())
        executed, due = await self._execute_due_jobs()
        deferred = self._deferred_due_count()
        if deferred:
            logger.warning(
                "Cron tick: %d due job(s) owned by other profiles wait for their own "
                "gateway (owner-scoped scheduling, profile=%s)",
                deferred, self.profile,
            )
        logger.info(
            "Cron tick: due=%d executed=%d zombies=%d expired=%d deferred=%d lease=%s",
            due, executed, zombies, expired, deferred, self.lease.owner,
        )
        return {
            "lease": True, "zombies": zombies, "expired": expired, "due": due,
            "executed": executed, "deferred": deferred,
        }

    # ── 立即执行一次 ──────────────────────────────────────────

    async def run_job_once(self, job_id: str, *, request_id: str = "") -> dict[str, Any]:
        """立即执行一条任务一次（不改变控制态与下次触发时间 / **不扣调度额度**）。

        用于 ``shepherd cron run-once``、工具 ``cron(action="run_once")`` 与人工排障：
        suspended / disabled 的任务也可以手动跑一次看结果。返回执行体结果 dict（含 status）。

        **不触发智能体反应**：人工触发不产生「需要唤醒」的语义（§十 10.3 的唤醒
        针对自动调度产生的非正常结果），结果只落运行日志。

        幂等（#121）：``request_id`` 非空时 —— 先只读预查既有 run，命中就直接返回它
        （**不占位、不执行**）；占位成功后把 request_id 交给 ``_execute_round`` 建 run，
        与审批窗口的并发重复（``created=False``）由 ``_execute_round`` 释放占位并返回既有 run。

        并发（#121）：``running_since IS NULL`` 原子占位冲突 ⇒ 抛
        :class:`CronJobRunningError`（``CronError`` 子类；不排队、不并发）。
        """
        job = get_job(job_id)
        if job is None:
            raise CronError(f"任务不存在 · cron job not found: {job_id}")

        rid = str(request_id or "").strip()
        if rid:
            existing = _runlink.find_run_by_request_id(job_id=job_id, request_id=rid)
            if existing is not None:
                return _dedup_run_result(existing, request_id=rid)

        started_at = _fmt(_now())
        with _tx() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs SET running_since = ?, last_run_at = ?, updated_at = ?
                   WHERE id = ? AND running_since IS NULL""",
                (started_at, started_at, started_at, job_id),
            )
            claimed = cur.rowcount == 1
        if not claimed:
            raise CronJobRunningError(f"任务正在执行中 · job is already running: {job_id}")

        # 041（#123）命名资源锁（手动路径）：撞锁 ⇒ 释放 running_since 并抛
        # :class:`CronResourceLockedError`（工具层按 rejected / lock_conflict 回报）。
        lock_names = _policy.effective_policy(job)["resource_locks"]
        lock_holder = f"lock:{job_id}:{uuid.uuid4().hex[:12]}" if lock_names else ""
        if lock_names:
            try:
                _locks.acquire(
                    job_id, lock_names, lock_holder, _locks.lock_ttl_seconds(job.get("timeout_seconds"))
                )
            except _locks.ResourceLockBusy as busy:
                self._release_claim(job_id)
                raise CronResourceLockedError(busy.conflicts) from None
            except Exception:  # noqa: BLE001 - 锁表不可用 ⇒ 无锁不执行
                self._release_claim(job_id)
                raise

        # 人工触发（run-once）是这一轮的**触发方式**，显式声明（v1.7 §二②）：
        # 与调度周期发现到期不同 —— 排查时要能分辨「这次是我手动跑的」。
        # S3-b：与定时路径共用同一个「run 身份 + 日志占位 + 心跳」的执行轮次。
        # S3-d：把本轮 ``run_id`` 带给调用方（CLI / 排障读面可跳 run / attempt）；
        # 只加字段到返回副本，不改执行体结果语义（投递 / 唤醒在 _execute_job 侧）。
        # #121：request_id 贯穿建 run（幂等）；命中既有 run ⇒ 不执行、不扣额度。
        sink: dict[str, Any] = {}
        try:
            result, _status = await self._execute_round(
                job,
                started_at=started_at,
                trigger_kind=_carrier.TRIGGER_MANUAL,
                reschedule=False,
                run_id_sink=sink,
                request_id=rid,
                lock_holder=lock_holder or None,
            )
        finally:
            if lock_holder:
                try:
                    _locks.release(lock_holder)
                except Exception:  # noqa: BLE001 - 释放失败留给 TTL / tick cleanup
                    logger.exception("Cron job %s 释放资源锁失败 · lock release failed", job_id)
        if result.get("_deduplicated"):
            return _dedup_run_result(
                {"run_id": result.get("run_id"), "status": result.get("run_status")},
                request_id=rid,
            )
        run_id = str(sink.get("run_id") or "").strip()
        if run_id:
            result = {**result, "run_id": run_id}
        if rid:
            result = {**result, "request_id": rid, "deduplicated": False}
        return result

    # ── seed system jobs ──────────────────────────────────────

    def _seed_system_jobs(self) -> None:
        """确保系统级任务存在，且 ``next_run_at`` 是未来时间（按表达式计算）。

        已存在的任务只补 ``next_run_at IS NULL``（从未排期）；**不覆盖**已过期的
        ``next_run_at`` —— 逾期的补跑由调度周期完成一次（§十五「只补跑一次」），
        跑完即写回未来的时间点。

        系统级任务同样绑定归属智能体（§三 3.1）—— 框架维护也读写生产数据
        （memory.db / sessions），必须确定「用谁的身份」。归属取调度进程的 profile。
        """
        ensure_schema()
        owner = self.profile or os.environ.get("SHEPHERD_PROFILE") or "system"
        system_jobs = [
            {
                "id": "sys-curator",
                "name": "Curator周期整理",
                "schedule": "0 3 * * 0",  # Sundays at 3 AM
                "job_type": "curator",
            },
            {
                "id": "sys-backup",
                "name": "数据库备份",
                "schedule": "0 2 * * *",  # Daily at 2 AM
                "job_type": "backup",
            },
            {
                "id": "sys-cleanup",
                "name": "会话清理",
                "schedule": "0 4 * * *",  # Daily at 4 AM
                "job_type": "cleanup",
            },
        ]

        now_str = _fmt(_now())
        with _tx() as conn:
            for job in system_jobs:
                existing = conn.execute(
                    "SELECT id, next_run_at, owner FROM cron_jobs WHERE id = ?", (job["id"],)
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """INSERT INTO cron_jobs
                           (id, name, schedule, job_type, owner, created_by, participation,
                            reaction, delivery_target, status, next_run_at,
                            run_count, timeout_seconds)
                           VALUES (?, ?, ?, ?, ?, 'system', 'script',
                                   'on_failure', 'home', 'active', ?, 0, 600)""",
                        (job["id"], job["name"], job["schedule"], job["job_type"], owner,
                         compute_next_run(job["schedule"])),
                    )
                else:
                    if not existing["next_run_at"]:
                        conn.execute(
                            "UPDATE cron_jobs SET next_run_at = ?, updated_at = ? WHERE id = ?",
                            (compute_next_run(job["schedule"]), now_str, job["id"]),
                        )
                    # 老库升级：归属缺失的系统任务补上归属（§三 3.1 不留孤儿）
                    if not existing["owner"]:
                        conn.execute(
                            "UPDATE cron_jobs SET owner = ?, updated_at = ? WHERE id = ?",
                            (owner, now_str, job["id"]),
                        )

    # ── 僵尸占位对账（S3-c）───────────────────────────────────

    def _cleanup_zombies(self) -> int:
        """对账超时僵尸占位：按 flow.db 的 run 事实收尾，再释放 ``running_since``。

        设计 §六（``docs/design/scheduling.md``「执行轮次与运行身份」）：

        1. **先只读选候选**（runtime.db 短事务）—— 不持 runtime 事务去等 flow.db；
        2. 每个僵尸 job 找当前 ``status='running'`` 的 ``cron_run_log`` 占位行
           （按 job_id，多条取最新）：
           - 没有占位 / 占位 ``run_id`` 为空（旧行）：保持旧行为 —— 只清
             ``running_since``，不伪造 run、不新增日志；
           - 有 ``run_id``：调 ``agent_run_link.reconcile_run``：
             * ``active``（lease 未过期）⇒ 不回收，保留 ``running_since`` 与占位；
             * ``reclaimed`` / ``terminal`` ⇒ 把占位修复为对应终态（补齐
               ``completed_at`` / ``duration_ms`` / ``error``），并在**同一个 runtime
               事务**里条件清 ``running_since``；
             * 对账抛错（flow.db 不可用 / ``schema_unsupported`` / 锁超时）或
               ``undetermined``（断链）⇒ 保留占位与 ``running_since``，下个 tick 重试。
        3. 僵尸回收**只清 ``running_since``**：不改 ``cron_jobs`` 的 ``status`` /
           ``fail_count`` / ``next_run_at``（控制态维持旧行为，不因回收额外 suspend）。

        Returns:
            本次释放了 ``running_since`` 的僵尸 job 数。
        """
        now = _now()
        now_ms = int(time.time() * 1000)
        candidates: list[dict[str, Any]] = []
        with _tx() as conn:
            rows = conn.execute(
                """SELECT id, running_since, timeout_seconds FROM cron_jobs
                   WHERE running_since IS NOT NULL"""
            ).fetchall()
            for r in rows:
                # 单条任务的占位容忍度不低于它自己的执行超时 —— 长任务执行中不会被误判为僵尸
                allowed = max(self.stale_running_timeout, float(r["timeout_seconds"] or 600) + 60)
                if _age_seconds(r["running_since"]) <= allowed:
                    continue
                placeholder = conn.execute(
                    """SELECT id, job_id, status, run_id, started_at, trigger_kind
                       FROM cron_run_log
                       WHERE job_id = ? AND status = 'running'
                       ORDER BY (run_id IS NULL), id DESC LIMIT 1""",
                    (r["id"],),
                ).fetchone()
                candidates.append(
                    {
                        "job_id": str(r["id"]),
                        "running_since": r["running_since"],
                        "placeholder": dict(placeholder) if placeholder is not None else None,
                    }
                )
        reclaimed: list[str] = []
        for cand in candidates:
            if self._reconcile_zombie_job(cand, now=now, now_ms=now_ms):
                reclaimed.append(cand["job_id"])
        for jid in reclaimed:
            logger.warning("Cron job %s: running marker expired → reclaimed", jid)
        return len(reclaimed)

    @staticmethod
    def _duration_ms_between(started_at: str | None, now: datetime) -> int | None:
        """占位行 ``started_at`` → ``now`` 的耗时（解析失败留空，不编造）。"""
        if not started_at:
            return None
        try:
            start = datetime.strptime(str(started_at), _TS_FMT)
        except ValueError:
            return None
        return max(0, int((now - start).total_seconds() * 1000))

    @staticmethod
    def _zombie_log_repair(outcome: dict[str, Any]) -> tuple[str, str | None]:
        """对账结果 → (占位日志 status, error 文本)。

        日志状态沿用 cron 原生取值（设计 §四）：run ``succeeded`` → ``ok``；
        ``failed`` / ``cancelled`` → ``error``；``interrupted`` → ``interrupted``。
        回收 / 中断场景的 ``error`` 必带 ``cron_zombie_reclaimed``。
        """
        run = outcome.get("run") or {}
        run_status = str(outcome.get("run_status") or run.get("status") or "")
        run_code = str(run.get("error_code") or "").strip()
        run_summary = str(run.get("error_summary") or "").strip()
        if run_status == "succeeded":
            return "ok", None
        if run_status == "interrupted":
            detail = _runlink.CODE_ZOMBIE_RECLAIMED
            if run_code and run_code != _runlink.CODE_ZOMBIE_RECLAIMED:
                detail += f": run interrupted ({run_code})"
            elif run_summary and run_summary != "cron zombie reclaimed":
                detail += f": {run_summary}"
            return "interrupted", detail
        if run_status == "failed":
            text = f"{run_code}: {run_summary}" if run_code and run_summary else (run_code or run_summary)
            return "error", text or _runlink.CODE_ZOMBIE_RECLAIMED
        # cancelled / 未知终态：按 error 修复并保留原因
        text = f"{run_status}: {run_code or run_summary}".rstrip(": ")
        return "error", f"{_runlink.CODE_ZOMBIE_RECLAIMED}: {text or run_status or 'unknown'}"

    def _reconcile_zombie_job(self, cand: dict[str, Any], *, now: datetime, now_ms: int) -> bool:
        """对一个僵尸候选做 flow 对账 + runtime 条件落库；返回是否释放了占位。"""
        job_id = str(cand["job_id"])
        running_since = cand["running_since"]
        placeholder = cand.get("placeholder")
        run_id = str((placeholder or {}).get("run_id") or "").strip()
        if placeholder is None or not run_id:
            # 旧占位 / 旧任务（无 run_id）：保持旧行为，只清 running_since。
            return self._release_running_marker(job_id, running_since, now)
        try:
            outcome = _runlink.reconcile_run(job_id=job_id, run_id=run_id, now_ms=now_ms)
        except Exception as exc:  # noqa: BLE001 - flow 不可用 / schema / 锁 ⇒ 保留占位，下个 tick 重试
            logger.error(
                "Cron job %s 僵尸对账失败（保留占位，下个 tick 重试）· cron_reconcile_failed "
                "(run=%s): %s: %s",
                job_id, run_id, type(exc).__name__, exc,
            )
            return False
        kind = str(outcome.get("outcome") or "")
        if kind == _runlink.RECONCILE_ACTIVE:
            logger.info(
                "Cron job %s 僵尸对账：run=%s 租约仍有效，本次不回收", job_id, run_id,
            )
            return False
        if kind not in (_runlink.RECONCILE_RECLAIMED, _runlink.RECONCILE_TERMINAL):
            logger.error(
                "Cron job %s 僵尸对账不可判定（保留占位，下个 tick 重试）· "
                "cron_reconcile_undetermined (run=%s reason=%s)",
                job_id, run_id, outcome.get("reason"),
            )
            return False
        log_status, error_text = self._zombie_log_repair(outcome)
        return self._repair_zombie_placeholder(
            job_id=job_id,
            placeholder_id=int(placeholder["id"]),
            run_id=run_id,
            observed_running_since=running_since,
            log_status=log_status,
            error_text=error_text,
            completed_at=_fmt(now),
            duration_ms=self._duration_ms_between(placeholder.get("started_at"), now),
        )

    @staticmethod
    def _release_running_marker(job_id: str, observed_running_since: str | None, now: datetime) -> bool:
        """清 ``running_since``（条件守卫：只清被观察到的那个值，不误清新占位）。"""
        with _tx() as conn:
            cur = conn.execute(
                "UPDATE cron_jobs SET running_since = NULL, updated_at = ? "
                "WHERE id = ? AND running_since = ?",
                (_fmt(now), job_id, observed_running_since),
            )
            released = cur.rowcount == 1
        if released:
            # 041（#123）：旧占位（无 run_id）没有绑定 run —— 条件删该任务遗留的锁行
            # （事务外调用：另开连接，不能与上面的写事务嵌套）
            try:
                _locks.release_for_job(job_id, holder_run_id=None)
            except Exception:  # noqa: BLE001 - 清锁失败留给 TTL / tick cleanup
                logger.exception("Cron job %s 僵尸清理释放资源锁失败", job_id)
        return released

    @staticmethod
    def _repair_zombie_placeholder(
        *,
        job_id: str,
        placeholder_id: int,
        run_id: str,
        observed_running_since: str | None,
        log_status: str,
        error_text: str | None,
        completed_at: str,
        duration_ms: int | None,
    ) -> bool:
        """修复占位日志 + 清 ``running_since``（同一 runtime 事务 + 条件更新收口）。

        - 占位只在其仍是 ``status='running'`` 且同一 ``run_id`` 时更新 —— 不覆盖
          ``_finish_job`` 已写好的终态，也不产生第二条日志；
        - ``running_since`` 只在仍等于被观察值时清 —— 不误清新一轮刚占上的位。
        """
        with _tx() as conn:
            cur = conn.execute(
                """UPDATE cron_run_log
                   SET status = ?, completed_at = ?, duration_ms = ?, error = ?
                   WHERE id = ? AND status = 'running' AND run_id = ?""",
                (log_status, completed_at, duration_ms, error_text,
                 int(placeholder_id), run_id),
            )
            repaired = cur.rowcount == 1
            cur_job = conn.execute(
                "UPDATE cron_jobs SET running_since = NULL, updated_at = ? "
                "WHERE id = ? AND running_since = ?",
                (completed_at, job_id, observed_running_since),
            )
            released = cur_job.rowcount == 1
        if repaired or released:
            # 041（#123）：本僵尸轮绑定的资源锁按 run 条件清理（不误删新持有者）
            try:
                _locks.release_for_job(job_id, holder_run_id=run_id)
            except Exception:  # noqa: BLE001 - 清锁失败留给 TTL / tick cleanup
                logger.exception("Cron job %s 僵尸修复释放资源锁失败", job_id)
        return repaired or released

    # ── 时间上限到期扫除（#521 §4.2 ①）─────────────────────────

    def _expire_jobs(self, now: datetime | None = None) -> int:
        """扫除已过 ``until`` 的 active 任务 → ``disabled`` + ``stop_reason='expired'``。

        设计 §4.2 ①（``docs/design/cron-time-bounds.md``）：

        - **不等下一个槽位**：`until=03-31` 的任务在第一个 tick 就被停掉，而不是等到
          04-01 的槽位才发现（期间 ``cron list`` 里看着还是 active）；
        - **全局、不按 owner 过滤**（与 :meth:`_cleanup_zombies` 同款：租约是全库唯一的，
          只有持租约的实例执行；停用不是执行）。被停任务的通知走它自己的投递目标与
          归属凭据，不越界；
        - **跳过 ``running_since IS NOT NULL``**（正在跑的那一轮不打断、不抢控制态，
          跑完由 :meth:`_finish_job` 收尾 —— §4.5）；
        - 命中一条写一条审计：扫除没有 run 日志，审计行（``field='status'``）是它唯一
          的痕迹；
        - 通知挂在**状态迁移**上：条件更新 ``rowcount == 1`` 的那次才是赢家（与
          :meth:`_finish_job` 的 expired 分支共用「同一 ``until`` 只通知一次」的判据）.

        Returns:
            本次停用的任务数.
        """
        moment = _now() if now is None else now
        now_str = _fmt(moment)
        with _tx() as conn:
            rows = conn.execute(
                """SELECT * FROM cron_jobs
                   WHERE status = 'active' AND until IS NOT NULL AND until < ?
                     AND running_since IS NULL""",
                (now_str,),
            ).fetchall()
        candidates = [dict(r) for r in rows]
        swept = 0
        for job in candidates:
            job_id = str(job["id"])
            until = str(job.get("until") or "")
            with _tx() as conn:
                cur = conn.execute(
                    """UPDATE cron_jobs
                       SET status = 'disabled', stop_reason = ?, updated_at = ?
                       WHERE id = ? AND status = 'active' AND running_since IS NULL
                         AND until IS NOT NULL AND until < ?""",
                    (_limits.STOP_EXPIRED, now_str, job_id, now_str),
                )
                transitioned = cur.rowcount == 1
            if not transitioned:
                continue
            swept += 1
            try:
                record_job_audit(
                    job_id, changed_by="system:cron", field="status",
                    old_value="active", new_value="disabled",
                    reason=f"until reached · 到期停用 until={until}",
                )
            except Exception:  # noqa: BLE001 - 审计写入失败不得掀翻扫除
                logger.exception("Cron job %s 到期审计写入失败 · expire audit failed", job_id)
            try:
                self._notify_expired(job, until=until)
            except Exception:  # noqa: BLE001 - 通知是旁路
                logger.exception("Cron job %s 到期通知失败 · expiry notice failed", job_id)
        if swept:
            logger.info("Cron expired %d job(s) past until · 到期停用", swept)
        return swept

    # ── 执行 ──────────────────────────────────────────────────

    # 系统级维护任务（created_by='system'）是实例共享的：任一 profile 实例都可原子占位执行
    _SYSTEM_CREATED_BY = "system"

    def _due_scope(self) -> tuple[str, tuple[str, ...]]:
        """到期任务的归属范围条件 · Owner scope for the due-job query.

        - 无 ``profile``（CLI / 测试 / 单机）：不限制 —— 历史行为（全局租约 + 全量到期任务）。
        - 有 ``profile``：只看归属自己的任务 + 系统级维护任务（后者由任一实例原子
          占位执行，不因首个 seed 它的 profile 停用而集体停摆）。
        """
        if not self.profile:
            return "", ()
        return " AND (owner = ? OR created_by = ?)", (self.profile, self._SYSTEM_CREATED_BY)

    def _deferred_due_count(self) -> int:
        """已到期但归属别的 profile 的任务数（不执行、不丢 —— 等归属网关醒来）。"""
        if not self.profile:
            return 0
        with _tx() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS n FROM cron_jobs
                   WHERE status = 'active' AND next_run_at IS NOT NULL
                     AND next_run_at <= ? AND owner != ?
                     AND COALESCE(created_by, '') != ?""",
                (_fmt(_now()), self.profile, self._SYSTEM_CREATED_BY),
            ).fetchone()
        return int(row["n"] or 0) if row else 0

    def _max_concurrent_runs(self) -> int:
        """本 tick 的并发执行上限（``tools.cron.max_concurrent_runs``，1..16；非法回退 1）。"""
        default = 1
        try:
            from ..config_loader import DEFAULT_CONFIG, load_config_value
        except Exception:  # noqa: BLE001 - 配置层不可用 ⇒ 串行（现状）
            return default
        try:
            default = int(DEFAULT_CONFIG["tools"]["cron"]["max_concurrent_runs"])
        except Exception:  # noqa: BLE001
            default = 1
        try:
            raw = load_config_value("tools.cron.max_concurrent_runs", agent=self.profile or "")
            value = int(raw)
        except Exception:  # noqa: BLE001 - 未声明 / 读不到 / 类型不符 ⇒ 默认
            return default
        if value < 1 or value > 16:
            return default
        return value

    def _lease_keepalive_interval(self) -> float:
        """并发 tick 的租约续约周期：``max(30, lease.ttl_seconds / 3)``（#123）。"""
        return max(30.0, float(self.lease.ttl_seconds) / 3.0)

    def _cleanup_expired_locks(self) -> int:
        """回收过期命名资源锁（tick 每轮调；幂等）。失败只记日志，不掀翻调度。"""
        try:
            return _locks.cleanup()
        except Exception:  # noqa: BLE001
            logger.exception("Cron: 过期资源锁清理失败 · lock cleanup failed")
            return 0

    async def _execute_due_jobs(self) -> tuple[int, int]:
        """找出到期任务并执行；返回（执行数, 到期数）。

        #123：``tools.cron.max_concurrent_runs > 1`` ⇒ 并发执行（信号量限并发）；
        缺省 1 走串行路径（与历史逐字一致）。
        """
        now = _now()
        scope_sql, scope_params = self._due_scope()
        with _tx() as conn:
            due = conn.execute(
                "SELECT * FROM cron_jobs "
                "WHERE status = 'active' AND next_run_at IS NOT NULL "
                f"AND next_run_at <= ?{scope_sql}",
                (_fmt(now), *scope_params),
            ).fetchall()

        jobs = [dict(r) for r in due]
        if not jobs:
            return 0, 0
        limit = self._max_concurrent_runs()
        if limit <= 1:
            executed = 0
            for job in jobs:
                # 每条任务执行前续约：租约在长任务执行期间过期会让接管者与本实例交错
                if not self.lease.acquire():
                    logger.warning(
                        "Cron: lease lost (%s) — 本轮剩余任务交给接管者 · stop this tick",
                        self.lease.holder(),
                    )
                    break
                outcome = await self._execute_due_job(job, now)
                if outcome != "skipped":
                    executed += 1
            return executed, len(jobs)
        return await self._execute_due_jobs_concurrently(jobs, now, limit)

    async def _execute_due_jobs_concurrently(
        self, jobs: list[dict[str, Any]], now: datetime, limit: int
    ) -> tuple[int, int]:
        """并发执行到期任务（#123）：信号量限并发；租约丢失 ⇒ 后续不再占位、已在跑的收尾。"""
        sem = asyncio.Semaphore(int(limit))
        lease_lost = asyncio.Event()
        keepalive = asyncio.create_task(self._tick_lease_keepalive(lease_lost))

        async def _one(job: dict[str, Any]) -> str:
            if lease_lost.is_set():
                return "skipped"
            async with sem:
                if lease_lost.is_set():
                    return "skipped"
                if not self.lease.acquire():
                    lease_lost.set()
                    logger.warning(
                        "Cron: lease lost (%s) — 本轮剩余任务交给接管者 · stop this tick",
                        self.lease.holder(),
                    )
                    return "skipped"
                try:
                    return await self._execute_due_job(job, now)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 单条异常不得拖垮同批其余任务
                    logger.exception(
                        "Cron job %s 并发执行异常 · concurrent job failed", job.get("id")
                    )
                    return "skipped"

        try:
            results = await asyncio.gather(*(_one(j) for j in jobs), return_exceptions=True)
        finally:
            keepalive.cancel()
            try:
                await asyncio.wait({keepalive}, timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        executed = sum(1 for r in results if isinstance(r, str) and r != "skipped")
        return executed, len(jobs)

    async def _tick_lease_keepalive(self, lease_lost: asyncio.Event) -> None:
        """并发 tick 期间的租约续约循环：失去租约 ⇒ 置 ``lease_lost`` 并退出。"""
        interval = max(0.001, float(self._lease_keepalive_interval()))
        while True:
            await asyncio.sleep(interval)
            try:
                if not self.lease.acquire():
                    lease_lost.set()
                    logger.warning(
                        "Cron: lease lost during concurrent tick (%s)", self.lease.holder()
                    )
                    return
            except Exception:  # noqa: BLE001 - 瞬时 DB 错误：下一周期重试
                logger.warning("Cron: tick 租约续约失败（下一周期重试）")

    async def _execute_due_job(self, job: dict[str, Any], now: datetime) -> str:
        """到期决策（#123 误点策略）→ 执行或跳过留痕；返回 status / ``"skipped"``。"""
        try:
            decision = _policy.decide_misfire(job, now, job.get("next_run_at"))
        except Exception:  # noqa: BLE001 - 决策失败 ⇒ 按普通执行（不让异常吞掉这次到期）
            logger.exception(
                "Cron job %s 误点决策失败 · misfire decision failed", job.get("id")
            )
            decision = None
        if decision is not None and decision.get("action") == "skip":
            reason = str(decision.get("skip_reason") or _policy.REASON_MISFIRE_SKIP)
            recorded = self._record_skipped_tick(
                job,
                now=now,
                reason=reason,
                missed_count=int(decision.get("missed_count") or 0),
                skipped_count=int(decision.get("skipped_count") or 0),
                decision=decision,
            )
            logger.info(
                "Cron job %s 误点跳过 · skipped (%s, missed=%s, recorded=%s)",
                job.get("id"), reason, decision.get("missed_count"), recorded,
            )
            return "skipped"
        return await self._execute_job(job, now, misfire=decision)

    def _record_skipped_tick(
        self,
        job: dict[str, Any],
        *,
        now: datetime,
        reason: str,
        missed_count: int = 1,
        skipped_count: int = 1,
        decision: dict[str, Any] | None = None,
    ) -> bool:
        """记录一次「本该跑但被放弃」的槽位推进（#123 §5.2）。

        单事务：CAS 推进 ``next_run_at``（含抖动）→ 插入聚合 ``skipped`` 行。

        - **不动** ``run_count`` / ``fail_count`` / 控制态 / ``last_result`` / ``last_error``；
        - **不建** run、不冻结产物、不投递、不唤醒；
        - CAS 未命中（已被别的实例推进 / 任务已非 active）⇒ 返回 ``False``，不写重复行。
        """
        job_id = str(job.get("id") or "")
        scheduled_for = str(job.get("next_run_at") or "")
        now_str = _fmt(now)
        try:
            next_run, jitter = _policy.next_run_with_policy(job, base=now)
        except Exception:  # noqa: BLE001 - 重算失败：不推进（下个 tick 重试）
            logger.exception("Cron job %s 跳过推进重算 next_run 失败", job_id)
            return False
        payload: dict[str, Any] = {
            "reason": reason,
            "missed_count": int(missed_count),
            "skipped_count": int(skipped_count),
            "scheduled_for": scheduled_for or None,
            "next_run_at": next_run,
        }
        if decision:
            payload["lateness_seconds"] = decision.get("lateness_seconds")
            payload["capped"] = bool(decision.get("capped"))
        owner = str(job.get("owner") or "")
        with _tx() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs
                   SET next_run_at = ?, next_run_jitter_seconds = ?, updated_at = ?
                   WHERE id = ? AND next_run_at = ? AND status = 'active'""",
                (next_run, int(jitter), now_str, job_id, scheduled_for),
            )
            if cur.rowcount != 1:
                return False
            conn.execute(
                """INSERT INTO cron_run_log
                   (job_id, status, started_at, completed_at, duration_ms, error, output,
                    trigger_kind, run_id, owner, outcome_version, artifact_status,
                    delivery_status, missed_count, skipped_count, skip_reason, scheduled_for)
                   VALUES (?, 'skipped', ?, ?, 0, ?, ?, ?, NULL, ?, 1, 'not_applicable',
                           'not_applicable', ?, ?, ?, ?)""",
                (
                    job_id, now_str, now_str, reason, str(payload),
                    _carrier.TRIGGER_SCHEDULED, owner,
                    int(missed_count), int(skipped_count), reason,
                    scheduled_for or None,
                ),
            )
        return True

    async def _execute_job(
        self,
        job: dict[str, Any],
        now: datetime,
        *,
        misfire: dict[str, Any] | None = None,
    ) -> str:
        """执行单条任务：原子占位 →（重叠策略 / 命名资源锁）→ run 身份 → 执行 → 收尾。"""
        job_id = job["id"]
        started_at = _fmt(now)
        policy = _policy.effective_policy(job)

        # 原子占位：只有把 running_since 从 NULL 置位成功的实例才执行
        if not self._claim_job(job_id, started_at):
            if policy["overlap_policy"] == _policy.OVERLAP_SKIP:
                # #123 重叠策略 skip：放弃当前槽位并推进 next_run（不建 run、不投递、
                # 不动 run_count / fail_count / 控制态）
                recorded = self._record_skipped_tick(
                    job, now=now, reason=_policy.REASON_OVERLAP_SKIP,
                    missed_count=1, skipped_count=1,
                )
                logger.info(
                    "Cron job %s 重叠 → 跳过并推进 (overlap_policy=skip, recorded=%s)",
                    job_id, recorded,
                )
                return "skipped"
            logger.debug("Cron job %s already claimed — skip", job_id)
            # 跳过也是「这次执行」的一次留痕（§1.3 第 2 条：跳过 / 被取消都算）——
            # 否则「本该跑但被占位挡下」在日志里同样看不见。
            try:
                print(
                    format_run_trace(
                        job,
                        source=run_trigger_source(
                            _carrier.TRIGGER_SCHEDULED,
                            slot=job.get("next_run_at"),
                            check_interval=self.check_interval,
                        ),
                        status="skipped",
                        duration_ms=0,
                        result={"reason": "占位已被持有（并发实例 / 上一轮仍在跑）· already claimed"},
                    ),
                    flush=True,
                )
            except Exception:  # noqa: BLE001 - 留痕是旁路，不许掀翻调度
                logger.exception("Cron job %s 跳过留痕失败 · skip trace failed", job_id)
            return "skipped"

        # 041（#123）命名资源锁：占位成功后、建 run 之前占锁（拿到锁才建 run）
        lock_names = list(policy["resource_locks"])
        lock_holder = f"lock:{job_id}:{uuid.uuid4().hex[:12]}" if lock_names else ""
        if lock_names:
            ttl = _locks.lock_ttl_seconds(job.get("timeout_seconds"))
            try:
                _locks.acquire(job_id, lock_names, lock_holder, ttl)
            except _locks.ResourceLockBusy as busy:
                # 定时轮锁冲突：释放本次 running_since → 记录 skip（lock_conflict）→ 推进
                # 槽位账：本次拒绝的是整轮到期（catch-up 时 missed_count 可 > 1），
                # 故 skipped_count 等于本轮 missed_count，而不是固定的 1。
                self._release_claim(job_id)
                missed = int((misfire or {}).get("missed_count") or 1)
                self._record_skipped_tick(
                    job, now=now, reason=_policy.REASON_LOCK_CONFLICT,
                    missed_count=missed,
                    skipped_count=missed,
                )
                logger.warning(
                    "Cron job %s 资源锁冲突 → 跳过并推进 · lock_conflict: %s",
                    job_id, [c.get("name") for c in busy.conflicts],
                )
                return "skipped"
            except Exception:  # noqa: BLE001 - 锁表不可用 ⇒ 无锁不执行（fail closed）
                logger.exception("Cron job %s 获取资源锁失败 · lock acquire error", job_id)
                self._release_claim(job_id)
                return "skipped"

        try:
            # 调度周期发现任务到期 → 这一轮的触发方式是**定时**（默认值，v1.7 §二②）
            sink: dict[str, Any] = {}
            result, status = await self._execute_round(
                job,
                started_at=started_at,
                trigger_kind=_carrier.TRIGGER_SCHEDULED,
                reschedule=True,
                run_id_sink=sink,
                misfire=misfire,
                lock_holder=lock_holder or None,
            )
        finally:
            if lock_holder:
                try:
                    _locks.release(lock_holder)
                except Exception:  # noqa: BLE001 - 释放失败留给 TTL / tick cleanup
                    logger.exception("Cron job %s 释放资源锁失败 · lock release failed", job_id)
        run_id = str(sink.get("run_id") or "").strip()

        if status == "deduplicated":
            # #121：幂等命中既有 run（仅带 request_id 的手动路径会走到）—— 这一轮没有执行，不投递
            return "skipped"

        # 结果交付与智能体反应（§十）：正常完成默认不唤醒，非正常结束把结果投递给归属。
        # 连续失败达阈值 → 走升级路径（§十一 11.2），不再走常规唤醒。
        fresh = get_job(job_id) or job
        escalated = None
        if (
            status not in ("ok", "skipped")
            and int(fresh.get("fail_count") or 0) >= self.max_consecutive_failures
            and not int(fresh.get("attention_required") or 0)
        ):
            try:
                escalated = await _delivery.escalate(
                    fresh,
                    reason=f"连续失败达阈值（{fresh.get('fail_count')} ≥ "
                           f"{self.max_consecutive_failures}）· consecutive failure threshold",
                    delivery=self.delivery,
                )
            except Exception:  # noqa: BLE001 - 升级通道失败不得影响任务自身状态
                logger.exception("Cron job %s 升级失败 · escalation failed", job_id)

        if escalated is None:
            try:
                reaction = await _delivery.deliver_result(
                    job, result, delivery=self.delivery, wake_handler=self.wake_handler,
                    run_id=run_id,
                )
            except Exception:  # noqa: BLE001 - 反应通道失败不得影响任务自身状态
                logger.exception("Cron job %s 结果反应失败 · reaction failed", job_id)
            else:
                if reaction.get("woken"):
                    logger.warning("Cron job %s reaction: %s", job_id, reaction)
        return status

    # ── 一轮执行的 run 生命周期（S3-b）─────────────────────────
    #
    # 写入顺序（设计 §三）：先占位（running_since）→ 建 run → claim run（active
    # attempt）→ 写运行日志占位 → 执行（30s 心跳）→ **run 终态（提交点）** →
    # 更新占位日志 + 控制态 + 清 running_since（同一 runtime 事务）。
    #
    # 失败语义逐段 fail closed：任一 setup 失败都不执行任务；run 终态写失败 /
    # 日志写失败都保留占位，交给后续对账（S3-c），**不重复执行**。

    @staticmethod
    def _cron_run_outcome(result: dict[str, Any], error_code: str = "") -> tuple[str, str]:
        """执行结果 → (run/attempt 终态, error_code)。（设计 §四 状态映射）"""
        if error_code:
            return "failed", error_code
        status = str(result.get("status") or "error")
        if status == "ok":
            return "succeeded", ""
        if status == "waiting":
            # 0.3.1 不支持 cron run 等待人工输入：按 failed 收尾，不自动 resume
            return "failed", _runlink.CODE_WAITING_UNSUPPORTED
        if result.get("timeout") is True:
            return "failed", _runlink.CODE_TIMEOUT
        # error / failed / 未知状态 → failed（原状态保留在日志 output）
        return "failed", _runlink.CODE_EXECUTION_FAILED

    async def _execute_round(
        self,
        job: dict[str, Any],
        *,
        started_at: str,
        trigger_kind: str,
        reschedule: bool,
        run_id_sink: dict[str, Any] | None = None,
        request_id: str = "",
        misfire: dict[str, Any] | None = None,
        lock_holder: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """一轮**已占位成功**的执行：返回 ``(result, status)``。

        ``reschedule=False``（手动 run-once）不动 ``next_run_at``；``reschedule=True``
        时把 ``duration_ms`` 写进结果（既有行为）。

        ``run_id_sink`` 给出时，一旦 run 建好就把 ``run_id`` 填进去（CLI 输出 /
        诊断读面用；不写日志、不改结果语义）。

        ``request_id`` 非空（#121）时：建 run 按它幂等；命中既有 run（``created=False``）
        ⇒ **释放占位、不执行**，返回带 ``_deduplicated`` 标记的结果（调用方按既有 run 回报）。

        ``misfire``（041 · #123）：误点决策（``missed_count`` / ``skipped_count`` /
        ``skip_reason`` / ``scheduled_for``）—— 落占位行与终态行；``None`` ⇒ 普通轮
        （定时轮 1/0/None/原槽位，手动轮 0/0/None/None）。

        ``lock_holder``（041 · #123）：已持有的命名资源锁令牌 —— 建 run 后绑定
        ``holder_run_id``，执行期间随 run 心跳续期，续不到 ⇒ 走 ``lease_lost`` 路径。
        """
        job_id = str(job["id"])
        trigger = _carrier.normalize_trigger_kind(trigger_kind)
        started_ms = int(time.time() * 1000)
        timeout = float(job.get("timeout_seconds") or 600)
        slot = self._slot_metrics(job, misfire, reschedule)
        lock_names = _policy.effective_policy(job)["resource_locks"] if lock_holder else []

        def elapsed_ms() -> int:
            return int(time.time() * 1000) - started_ms

        def finish(result: dict[str, Any], **kw: Any) -> str:
            return self._finish_job(
                job, result, started_at, elapsed_ms(),
                reschedule=reschedule, trigger_kind=trigger,
                # #121：手动轮（reschedule=False）不扣调度额度；定时轮行为不变
                track_quota=bool(reschedule), slot=slot, **kw,
            )

        # ① owner 闸门：缺失则不建 run（不落匿名身份），按 error 收尾
        owner = str(job.get("owner") or "").strip()
        if not owner:
            result = {
                "status": "error",
                "reason": f"{_runlink.CODE_RUN_CREATE_FAILED}: job.owner 缺失（拒绝匿名 run）",
            }
            return result, finish(result)

        # ② 建 run（flow.db，kind=cron / status=queued）—— 失败 fail closed，不执行
        run_marker = f"{job_id}-{started_ms}-{uuid.uuid4().hex[:8]}"
        now_ms = int(time.time() * 1000)
        try:
            run = _runlink.create_run(
                job_id=job_id,
                owner_profile=owner,
                trigger_kind=trigger,
                run_marker=run_marker,
                now_ms=now_ms,
                request_id=request_id,
            )
            run_id = str(run["run_id"])
            if run_id_sink is not None:
                run_id_sink["run_id"] = run_id
        except Exception as exc:  # noqa: BLE001 - 建 run 失败 ⇒ 不执行任务
            logger.error("Cron job %s 建 run 失败 · cron_run_create_failed: %s", job_id, exc)
            result = {
                "status": "error",
                "reason": f"{_runlink.CODE_RUN_CREATE_FAILED}: {type(exc).__name__}: {exc}"[:500],
            }
            return result, finish(result)

        # ②' 幂等命中既有 run（#121：与审批窗口的并发重复）—— 释放占位、不执行、不扣额度
        if run.get("created") is False:
            self._release_claim(job_id)
            logger.info(
                "Cron job %s 手动执行命中既有 run（request_id=%s）· deduplicated run=%s",
                job_id, request_id, run_id,
            )
            return {
                "status": "in_progress" if str(run.get("status") or "") in ("queued", "running", "waiting")
                else ("ok" if str(run.get("status") or "") == "succeeded" else "error"),
                "run_id": run_id,
                "run_status": str(run.get("status") or ""),
                "_deduplicated": True,
            }, "deduplicated"

        # ②'' 命名资源锁绑定到本轮 run（041 · #123）—— 排障视图 / 僵尸清理按 run 条件删
        if lock_holder:
            try:
                _locks.bind_holder(lock_holder, run_id)
            except Exception:  # noqa: BLE001 - 绑定失败只影响排障视图（续期/释放按 holder）
                logger.exception(
                    "Cron job %s 资源锁绑定 run 失败 (run=%s) · lock bind failed", job_id, run_id
                )

        # ③ claim run（建 active attempt，lease 90s）—— 失败取消刚建的 queued run，不执行
        try:
            claimed = _runlink.claim_run(
                job_id=job_id,
                run_id=run_id,
                worker_id=str(self.lease.owner),
                now_ms=int(time.time() * 1000),
            )
            attempt_id = str(claimed["attempt"]["attempt_id"])
        except Exception as exc:  # noqa: BLE001
            logger.error("Cron job %s claim run 失败 · cron_run_claim_failed: %s", job_id, exc)
            try:
                _runlink.cancel_run(
                    job_id=job_id,
                    run_id=run_id,
                    reason=_runlink.CODE_RUN_CLAIM_FAILED,
                    now_ms=int(time.time() * 1000),
                )
            except Exception:  # noqa: BLE001 - 取消失败只记日志，仍要收尾释放占位
                logger.exception("Cron job %s 取消 queued run 失败 (run=%s)", job_id, run_id)
            result = {
                "status": "error",
                "reason": f"{_runlink.CODE_RUN_CLAIM_FAILED}: {type(exc).__name__}: {exc}"[:500],
            }
            return result, finish(result, run_id=run_id)

        # ④ 写运行日志占位行（status=running + run_id + owner 快照）—— 失败不执行，取消 run
        try:
            placeholder_id = open_run_log(
                job_id=job_id,
                run_id=run_id,
                trigger_kind=trigger,
                started_at=started_at,
                owner=owner,
                missed_count=slot["missed_count"],
                skipped_count=slot["skipped_count"],
                skip_reason=slot["skip_reason"],
                scheduled_for=slot["scheduled_for"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Cron job %s 写运行日志占位失败 · cron_run_log_failed: %s", job_id, exc)
            try:
                _runlink.cancel_run(
                    job_id=job_id,
                    run_id=run_id,
                    reason=_runlink.CODE_RUN_LOG_FAILED,
                    now_ms=int(time.time() * 1000),
                )
            except Exception:  # noqa: BLE001
                logger.exception("Cron job %s 取消 run 失败 (run=%s)", job_id, run_id)
            err = {
                "status": "error",
                "reason": f"{_runlink.CODE_RUN_LOG_FAILED}: {type(exc).__name__}: {exc}"[:500],
            }
            try:
                return err, finish(err, run_id=run_id)
            except Exception:  # noqa: BLE001 - 日志仍写不进去 ⇒ 保留 running_since 待对账
                logger.exception("Cron job %s 写 error 日志失败（保留 running_since 待对账）", job_id)
                return err, "error"

        # ⑤ 执行（心跳 30s / lease 90s；stale_attempt ⇒ 取消本地执行）
        result, run_error_code, lease_lost = await self._run_with_run_lease(
            job,
            trigger_kind=trigger,
            timeout=timeout,
            run_id=run_id,
            attempt_id=attempt_id,
            lock_holder=lock_holder,
            lock_expected=len(lock_names),
        )
        if reschedule:
            result["duration_ms"] = elapsed_ms()

        def freeze_artifact_now(result_obj: dict[str, Any]) -> None:
            """产物校验与冻结（#122）。

            独立于执行终态：应交付但产物缺失/空/不可读 ⇒ ``artifact_status=failed``；
            ``reaction=never`` / 手工执行 ⇒ ``not_applicable``。**不改写执行状态**，
            自身失败也不得掀翻执行收尾（只记日志）。
            """
            try:
                _outcomes.freeze_artifact(
                    job, result_obj, run_id=run_id, run_marker=run_marker, trigger_kind=trigger,
                )
            except Exception:  # noqa: BLE001 - 产物冻结是旁路事实，不许掀翻执行收尾
                logger.exception("Cron job %s 产物冻结失败 · freeze artifact failed", job_id)

        # ⑤' 心跳发现 run 租约丢失：不再写 run 终态（可能已被接管），只落 error 日志 + 释放占位
        if lease_lost:
            result = {
                "status": "error",
                "reason": f"{_runlink.CODE_LEASE_LOST}: run lease lost during execution",
            }
            freeze_artifact_now(result)
            try:
                return result, finish(result, placeholder_id=placeholder_id, run_id=run_id)
            except Exception:  # noqa: BLE001
                logger.exception("Cron job %s lease_lost 收尾失败（保留占位待对账）", job_id)
                return result, "error"

        # ⑤'' 产物校验并冻结（#122）：在 run 终态 / 日志终态**之前**落库，
        # 之后 ``deliver_result`` 只读这份冻结产物（重试交付不重跑执行）。
        freeze_artifact_now(result)

        # ⑥ run 终态写入（flow.db）—— **提交点**；失败则不更新日志、不清 running_since
        run_status, run_code = self._cron_run_outcome(result, run_error_code)
        try:
            _runlink.finish_run(
                job_id=job_id,
                run_id=run_id,
                attempt_id=attempt_id,
                status=run_status,
                error_code=run_code,
                error_summary=str(result.get("reason") or "")[:500],
                now_ms=int(time.time() * 1000),
            )
        except Exception as exc:  # noqa: BLE001 - run 终态写失败 ⇒ 交给后续对账
            logger.error(
                "Cron job %s run 终态写入失败 · cron_run_finish_failed (run=%s): %s",
                job_id, run_id, exc,
            )
            err = {
                "status": "error",
                "reason": f"{_runlink.CODE_RUN_FINISH_FAILED}: {type(exc).__name__}: {exc}"[:500],
            }
            return err, "error"

        # ⑦ 更新占位日志 + 控制态 + 清 running_since（同一 runtime 事务）
        try:
            return result, finish(result, placeholder_id=placeholder_id, run_id=run_id)
        except Exception as exc:  # noqa: BLE001 - run 已终态：占位保留，由对账修复
            logger.error(
                "Cron job %s 日志/控制态更新失败（run 已终态，占位保留待对账）: %s", job_id, exc,
            )
            err = {
                "status": "error",
                "reason": f"{_runlink.CODE_RUN_LOG_FAILED}: {type(exc).__name__}: {exc}"[:500],
            }
            return err, "error"

    async def _run_declared_with_run_context(
        self,
        job: dict[str, Any],
        *,
        trigger_kind: str,
        run_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """在**当前 cron run 的 run context** 里驱动 ``_run_declared``（GitHub #610）。

        cron 已由 :meth:`_execute_round` 建好并 claim 了 ``kind=cron`` 的 run（owner 是
        服务主体 ``cron:<job_id>``）⇒ 这里把**同一条** run 绑进
        ``run_context_scope``，**不**另造 manual 根 run。缺这一步，cron agent 里的
        ``subagent`` 一律 ``subagent_run_context_missing``（cron 的 ``core/kernel.py``
        默认装配同样注册 subagent）。

        run context 随 ``asyncio.create_task`` 的上下文拷贝进入本任务（绑定点在这里，
        工具 handler 从任务上下文继承）；owner 只来自已 claim 的 cron run 身份。
        """
        from ..tools.subagent import run_context_scope

        owner_profile = str(job.get("owner") or "").strip()
        try:
            owner_uid = _runlink.cron_owner_uid(job_id)
        except Exception:  # noqa: BLE001 - 拿不到服务主体身份 ⇒ 不绑上下文（保持 fail closed）
            owner_uid = ""
        if not owner_uid:
            return await self._run_declared(job, trigger_kind=trigger_kind)
        with run_context_scope(
            run_id=run_id,
            owner_uid=owner_uid,
            owner_profile=owner_profile,
            project_id=None,
        ):
            return await self._run_declared(job, trigger_kind=trigger_kind)

    async def _run_with_run_lease(
        self,
        job: dict[str, Any],
        *,
        trigger_kind: str,
        timeout: float,
        run_id: str,
        attempt_id: str,
        lock_holder: str | None = None,
        lock_expected: int = 0,
    ) -> tuple[dict[str, Any], str, bool]:
        """执行 ``_run_declared`` 并在 run 上保持心跳（设计 §五）。

        返回 ``(result, error_code, lease_lost)``：

        - ``lease_lost=True``：心跳拿到 ``stale_attempt``（已失去 run 租约）⇒ 本地执行
          被取消、有界等待清理；调用方**不再写 run 终态**；
        - ``error_code`` 非空：超时 ``cron_timeout`` / 执行体抛异常 ``cron_execution_failed``；
        - 心跳遇瞬时 DB 错误只记日志，下一周期重试。

        ``lock_holder`` / ``lock_expected``（041 · #123）：命名资源锁随同一心跳续期；
        续到的行数 < 应持数量 ⇒ 按 ``lease_lost`` 走取消 / 对账路径（锁已被别人拿走）。
        """
        job_id = str(job.get("id") or "")
        lock_ttl = _locks.lock_ttl_seconds(job.get("timeout_seconds")) if lock_holder else 0.0
        exec_task = asyncio.create_task(
            self._run_declared_with_run_context(
                job, trigger_kind=trigger_kind, run_id=run_id, job_id=job_id
            )
        )
        lease_lost = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_run_loop(
                exec_task,
                lease_lost,
                job_id=job_id,
                run_id=run_id,
                attempt_id=attempt_id,
                lock_holder=lock_holder,
                lock_ttl=lock_ttl,
                lock_expected=int(lock_expected),
            )
        )
        result: Any
        error_code = ""
        try:
            try:
                await asyncio.wait({exec_task}, timeout=timeout + 5)
            except asyncio.CancelledError:  # 外层取消（停机）：先清理再原样抛出
                await _cancel_and_wait(exec_task)
                raise
            if lease_lost.is_set():
                await _cancel_and_wait(exec_task)
                return {"status": "error", "reason": _runlink.CODE_LEASE_LOST}, _runlink.CODE_LEASE_LOST, True
            if not exec_task.done():
                # 外层的兜底超时：留 5s 余量给执行体自己清理子进程（既有语义）
                await _cancel_and_wait(exec_task)
                result = {"status": "error", "reason": f"timeout after {timeout:g}s"}
                error_code = _runlink.CODE_TIMEOUT
            else:
                try:
                    result = exec_task.result()
                except asyncio.CancelledError:  # pragma: no cover - 非 lease_lost 的取消
                    raise
                except Exception as exc:  # 执行体崩溃 → 明确失败，不静默
                    logger.exception("Cron job %s raised", job_id)
                    result = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:500]}
                    error_code = _runlink.CODE_EXECUTION_FAILED
        finally:
            hb_task.cancel()
            try:
                await asyncio.wait({hb_task}, timeout=2.0)
            except Exception:  # noqa: BLE001 - 心跳任务收尾失败不影响主流程
                pass
        if not isinstance(result, dict):
            result = {"status": "error", "reason": f"非法返回类型: {type(result).__name__}"}
        return result, error_code, False

    async def _heartbeat_run_loop(
        self,
        exec_task: "asyncio.Task[Any]",
        lease_lost: asyncio.Event,
        *,
        job_id: str,
        run_id: str,
        attempt_id: str,
        lock_holder: str | None = None,
        lock_ttl: float = 0.0,
        lock_expected: int = 0,
    ) -> None:
        """run 租约心跳循环：每 ``heartbeat_interval`` 续租一次（默认 30s / lease 90s）。

        ``stale_attempt`` ⇒ 已失去 run 租约：置 ``lease_lost`` 并取消本地执行；
        其它异常（瞬时 DB 错误）只记日志，下一周期重试；执行结束由调用方取消本任务。

        ``lock_holder`` 给出时（041 · #123）同一心跳里给命名资源锁续期；续到的行数
        < ``lock_expected`` ⇒ 锁已丢失（被回收 / 被他人拿走）⇒ 同样按 ``lease_lost``
        取消本地执行（不能以为还持锁继续跑）。
        """
        interval = max(float(self.heartbeat_interval), 0.001)
        while True:
            await asyncio.sleep(interval)
            try:
                _runlink.heartbeat(
                    job_id=job_id,
                    run_id=run_id,
                    attempt_id=attempt_id,
                    now_ms=int(time.time() * 1000),
                )
            except Exception as exc:  # noqa: BLE001
                if _runlink.is_stale_attempt(exc):
                    logger.error(
                        "Cron job %s 失去 run 租约 · cron_lease_lost (run=%s attempt=%s)",
                        job_id, run_id, attempt_id,
                    )
                    lease_lost.set()
                    exec_task.cancel()
                    return
                logger.warning(
                    "Cron job %s run 心跳失败（下一周期重试）· heartbeat error: %s", job_id, exc,
                )
            if lock_holder:
                try:
                    renewed = _locks.renew(lock_holder, lock_ttl)
                except Exception as exc:  # noqa: BLE001 - 瞬时 DB 错误：下一周期重试
                    logger.warning(
                        "Cron job %s 资源锁续期失败（下一周期重试）· lock renew error: %s",
                        job_id, exc,
                    )
                else:
                    if renewed < int(lock_expected):
                        logger.error(
                            "Cron job %s 失去命名资源锁 · cron_lock_lost (run=%s renewed=%d/%d)",
                            job_id, run_id, renewed, int(lock_expected),
                        )
                        lease_lost.set()
                        exec_task.cancel()
                        return

    def _release_claim(self, job_id: str) -> None:
        """释放占位（``running_since = NULL``），**不碰任何控制态**（#121 · 幂等命中用）。"""
        with _tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = NULL, updated_at = ? WHERE id = ?",
                (_fmt(_now()), job_id),
            )

    def _claim_job(self, job_id: str, started_at: str) -> bool:
        """原子占位：``running_since IS NULL`` + 未过时间上限是唯一成功的条件。

        时间上限（#521 §4.2 ②）：到期即**占不到位** —— ``until`` 在数据库层原子判定
        （不靠应用层时序）；**含端点**：恰好落在 ``until`` 那一秒（``until >= now``）
        的槽位/运行照常放行。``until IS NULL`` 的任务行为逐字不变。
        """
        with _tx() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs
                   SET running_since = ?, last_run_at = ?, updated_at = ?
                   WHERE id = ? AND status = 'active' AND running_since IS NULL
                     AND (until IS NULL OR until >= ?)""",
                (started_at, started_at, started_at, job_id, started_at),
            )
            return cur.rowcount == 1

    @staticmethod
    def _slot_metrics(
        job: dict[str, Any], misfire: dict[str, Any] | None, reschedule: bool
    ) -> dict[str, Any]:
        """一轮的槽位账 · Per-round slot accounting (041 · #123).

        - 有误点决策 ⇒ 取决策（``missed_count`` / ``skipped_count`` / ``skip_reason`` /
          ``scheduled_for``）；
        - 无决策 + 定时轮 ⇒ 普通轮（``1 / 0 / None / job.next_run_at``）；
        - 无决策 + 手动轮 ⇒ ``0 / 0 / None / None``（人工触发不占槽位）。
        """
        if misfire:
            return {
                "missed_count": int(misfire.get("missed_count") or 0),
                "skipped_count": int(misfire.get("skipped_count") or 0),
                "skip_reason": misfire.get("skip_reason"),
                "scheduled_for": misfire.get("scheduled_for"),
            }
        if reschedule:
            return {
                "missed_count": 1,
                "skipped_count": 0,
                "skip_reason": None,
                "scheduled_for": str(job.get("next_run_at") or "") or None,
            }
        return {
            "missed_count": 0,
            "skipped_count": 0,
            "skip_reason": None,
            "scheduled_for": None,
        }

    def _finish_job(
        self,
        job: dict[str, Any],
        result: dict[str, Any],
        started_at: str,
        duration_ms: int,
        *,
        reschedule: bool = True,
        trigger_kind: str = _carrier.TRIGGER_SCHEDULED,
        placeholder_id: int | None = None,
        run_id: str | None = None,
        track_quota: bool = True,
        slot: dict[str, Any] | None = None,
    ) -> str:
        """写运行日志并把任务放回控制态，按结果更新失败计数/自动暂停/下次触发。

        ``reschedule=False``（手动 run-once）不动 ``next_run_at`` —— 人工触发不改变
        任务自身的节律。

        ``track_quota``（#121）：定时轮（默认 True）完全不变 —— 计 ``run_count`` /
        ``fail_count``、可能置 ``disabled`` / ``suspended``、重排 ``next_run_at``、发到期 /
        耗尽通知。**手动轮传 False**：只写 run 日志 + 清 ``running_since`` + 更新
        ``updated_at``，``status / next_run_at / run_count / fail_count / stop_reason /
        last_result / last_error / exhaustion_notified_at`` 一律保持原值（手动执行不扣
        调度额度、不因手动耗尽把任务停掉）。

        ``trigger_kind`` 落进运行日志（cron_run_log）的这一轮：轮次记录因而齐备
        「轮次标识 / 触发方式 / 起止 / 结果」四项。缺省 ``scheduled``。

        S3-b · 占位行：``placeholder_id`` 给出时**更新**该占位行（``status='running'``
        → 最终状态，并回填 ``run_id``）；缺省保持旧行为（INSERT 新行，兼容无占位的
        调用）。``run_id`` 也用于无占位路径（claim 失败时记录被取消的那个 run）。

        ``slot``（041 · #123）：槽位账（``missed_count`` / ``skipped_count`` /
        ``skip_reason`` / ``scheduled_for``）—— 落占位行 / 日志行；缺省按普通定时轮。
        """
        job_id = job["id"]
        status = str(result.get("status") or "error")
        kind = _carrier.normalize_trigger_kind(trigger_kind)
        completed_at = _fmt(_now())
        error = result.get("reason") if status not in ("ok", "skipped") else None
        rid = str(run_id or "").strip() or None
        slot_fields = slot or self._slot_metrics(job, None, bool(reschedule))

        run_count = int(job.get("run_count") or 0) + 1
        fail_count = int(job.get("fail_count") or 0)
        control = job.get("status") or "active"

        if status == "ok":
            fail_count = 0
        elif status == "skipped":
            pass
        else:  # error / failed / 任何非 ok 非 skipped
            fail_count += 1

        max_runs = job.get("max_runs")
        exhausted = max_runs is not None and run_count >= int(max_runs)
        # 时间上限（#521 §4.3 先到先停）：先算 expired —— 日期被触达的时刻（``until``）
        # 严格早于本轮完成时刻 ⇒ 是日期把它停下的；并列（``until == completed_at``）⇒
        # 次数胜（``until`` 含端点：这一秒的运算是被允许的，是次数把它停下的）。
        until = str(job.get("until") or "")
        expired_now = bool(until) and completed_at > until
        if expired_now:
            control = "disabled"
            stop_reason: str | None = _limits.STOP_EXPIRED
        elif exhausted:
            control = "disabled"
            stop_reason = _limits.STOP_MAX_RUNS
        elif status not in ("ok", "skipped") and fail_count >= self.max_consecutive_failures:
            control = "suspended"
            stop_reason = None
        else:
            stop_reason = None

        # 耗尽前提醒（#120）：剩余执行次数 ≤ 阈值、且本轮之后仍有剩余 ⇒ 通知 owner（只一次）。
        remaining = None if max_runs is None else int(max_runs) - run_count
        warn_limit = (
            remaining is not None
            and 0 < remaining <= _limits.EXHAUSTION_WARN_RUNS
            and not job.get("exhaustion_notified_at")
        )
        exhaustion_notified_at = (
            completed_at if warn_limit else job.get("exhaustion_notified_at")
        )

        next_run = job.get("next_run_at") if not reschedule else None
        applied_jitter: int | None = None
        if not next_run:
            # 041（#123）：下次触发 = 基准槽 + 确定性抖动（max_jitter_seconds=0 时逐字同旧）
            next_run, applied_jitter = _policy.next_run_with_policy(job, base=_now())
            if not reschedule:
                applied_jitter = None  # 手动轮不写 next_run / 抖动列

        # ── 执行留痕（可观测性 · §1.3 第 2 条）─────────────────────────
        # 两条触发路径（定时 / 人工 run-once）都汇到这里 ⇒ 一行覆盖全部执行。
        # 🔴 **先留痕再落库**：持久层写失败时这一行仍然在 —— 在此之前，现网唯一
        # 的痕迹就是下面那条 DB 记录，DB 写不进去就等于「什么都没发生」。
        # 🔴 留痕失败绝不影响任务自身状态：包住异常照旧往下走。
        try:
            print(
                format_run_trace(
                    job,
                    source=run_trigger_source(
                        trigger_kind,
                        slot=job.get("next_run_at"),
                        check_interval=self.check_interval,
                    ),
                    status=status,
                    duration_ms=duration_ms,
                    result=result,
                    run_id=rid,
                ),
                flush=True,
            )
        except Exception:  # noqa: BLE001 - 留痕是旁路，不许掀翻调度
            logger.exception("Cron job %s 执行留痕失败 · run trace failed", job_id)

        with _tx() as conn:
            if placeholder_id is not None:
                # S3-b：更新占位行（同一行从 running → 终态）；run_id 保持同一值
                conn.execute(
                    """UPDATE cron_run_log
                       SET status = ?, completed_at = ?, duration_ms = ?, error = ?,
                           output = ?, trigger_kind = ?, run_id = COALESCE(?, run_id),
                           missed_count = ?, skipped_count = ?, skip_reason = ?, scheduled_for = ?
                       WHERE id = ?""",
                    (status, completed_at, duration_ms, error, str(result), kind,
                     rid, int(slot_fields["missed_count"]), int(slot_fields["skipped_count"]),
                     slot_fields["skip_reason"], slot_fields["scheduled_for"],
                     int(placeholder_id)),
                )
            else:
                conn.execute(
                    """INSERT INTO cron_run_log
                       (job_id, status, started_at, completed_at, duration_ms, error, output,
                        trigger_kind, run_id, missed_count, skipped_count, skip_reason,
                        scheduled_for)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (job_id, status, started_at, completed_at, duration_ms,
                     error, str(result), kind, rid,
                     int(slot_fields["missed_count"]), int(slot_fields["skipped_count"]),
                     slot_fields["skip_reason"], slot_fields["scheduled_for"]),
                )
            if track_quota:
                conn.execute(
                    """UPDATE cron_jobs
                       SET status = ?, next_run_at = ?, last_result = ?, last_error = ?,
                           run_count = ?, fail_count = ?, running_since = NULL, updated_at = ?,
                           stop_reason = COALESCE(?, stop_reason),
                           exhaustion_notified_at = ?,
                           next_run_jitter_seconds = COALESCE(?, next_run_jitter_seconds)
                       WHERE id = ?""",
                    (control, next_run, status, error, run_count, fail_count,
                     completed_at, stop_reason, exhaustion_notified_at,
                     None if applied_jitter is None else int(applied_jitter), job_id),
                )
            else:
                # #121 手动轮：只清运行态 —— 控制态 / 额度计数 / 排期 / 最后结果一律不动
                conn.execute(
                    """UPDATE cron_jobs
                       SET running_since = NULL, updated_at = ?
                       WHERE id = ?""",
                    (completed_at, job_id),
                )

        if not track_quota:
            # 手动轮不触发任何到期 / 耗尽 / 额度通知（额度没动，也就没有状态迁移）
            if status == "ok":
                logger.info("Cron job %s manual round completed: %s (next: %s)", job_id, status, next_run)
            else:
                logger.warning("Cron job %s manual round finished with %s: %s", job_id, status, error)
            return status

        # 到期 / 额度通知（#521 §4.6 / #120）：到期停用通知挂在**状态迁移**上（原本不是
        # disabled 才发 —— 人工 run-once 对已停用任务不重复通知）；耗尽前提醒 / 耗尽
        # 通知照旧。走既有交付通道，失败只记日志：通知是旁路，不许掀翻任务自身状态。
        previously_disabled = str(job.get("status") or "") == "disabled"
        if expired_now and not previously_disabled:
            try:
                self._notify_expired(job, until=until)
            except Exception:  # noqa: BLE001 - 旁路
                logger.exception("Cron job %s 到期通知失败 · expiry notice failed", job_id)
        elif warn_limit or exhausted:
            try:
                self._notify_execution_limit(
                    job, run_count=run_count, max_runs=max_runs,
                    remaining=remaining, exhausted=exhausted,
                )
            except Exception:  # noqa: BLE001 - 旁路
                logger.exception("Cron job %s 额度通知失败 · limit notice failed", job_id)

        if status == "ok":
            logger.info("Cron job %s completed: %s (next: %s)", job_id, status, next_run)
        elif control == "suspended":
            logger.warning(
                "Cron job %s 连续失败 %d 次 → 自动暂停 · suspended after %d consecutive failures",
                job_id, fail_count, fail_count,
            )
        else:
            logger.warning("Cron job %s finished with %s: %s", job_id, status, error)
        return status

    def _notify_execution_limit(
        self,
        job: dict[str, Any],
        *,
        run_count: int,
        max_runs: Any,
        remaining: int | None,
        exhausted: bool,
    ) -> None:
        """执行额度通知（#120）：耗尽前提醒 / 耗尽停用 —— 走既有交付通道。"""
        fresh = get_job(str(job.get("id") or "")) or job
        if exhausted:
            _delivery.notify_exhausted_now(
                fresh, run_count=run_count, max_runs=max_runs, channel=self.delivery,
            )
        elif remaining is not None and 0 < remaining <= _limits.EXHAUSTION_WARN_RUNS:
            _delivery.notify_exhausting_now(
                fresh,
                remaining=remaining,
                max_runs=max_runs,
                estimated_exhaustion_at=_limits.estimated_exhaustion_at(fresh),
                channel=self.delivery,
            )

    def _notify_expired(self, job: dict[str, Any], *, until: str) -> None:
        """到期停用通知（#521 §4.6）—— 走既有交付通道（与耗尽通知同一条投递链）。"""
        fresh = get_job(str(job.get("id") or "")) or job
        _delivery.notify_expired_now(
            fresh,
            until=until,
            run_count=int(fresh.get("run_count") or 0),
            max_runs=fresh.get("max_runs"),
            channel=self.delivery,
        )

    # ── 执行体分发（§二 执行体分级）────────────────────────────

    async def _run_declared(
        self,
        job: dict[str, Any],
        *,
        trigger_kind: str = _carrier.TRIGGER_SCHEDULED,
    ) -> dict[str, Any]:
        """按任务**显式声明的参与程度**执行（§二 2.2）。

        ``script``  → 只跑确定性部分
        ``hybrid``  → 脚本段产出交接物 → 智能体接管环节归纳
        ``agent``   → 完全智能体主动执行（按归属重建环境，隔离实例）

        Story 触发（§2.3）：声明了 Story 载体的任务，执行前先定位/复用 Story 实例，
        把它的持久状态（当前阶段 / 既往结论 / 失败依据）注入智能体段；执行后把结论与
        进展写回 Story。定位失败 → 明确失败（不能用错误的上下文执行）；写回失败挂到
        结果上（不掩盖执行本身的结果）。

        **轮次触发方式**（v1.7 §二②）：本轮是**怎么被触发**的，由调用方声明 ——
        调度周期发现到期 → ``scheduled``（默认）；人工 ``run-once`` → ``manual``。
        它随写回落进这一轮的记录（执行记录任务 + 进度日志）与运行日志，供事后分辨
        「这次是定时的，还是我手动跑的」。

        静态编排（§五）：steps 声明时，智能体段由多个智能体接力完成（见
        :meth:`_run_agent_segment`）。
        """
        # 运行标记 = 本次执行的唯一身份（任务 + 第几次 + 触发时刻 + 短随机段）。
        # 必须**逐次唯一**：``per_run`` 绑定模式以它为 Story 实例的坐标，若两次执行
        # 落在同一秒（``* * * * *`` + 手动 run-once 撞车）就会复用同一条 Story，
        # 「每次执行产生一条新 Story」的契约随之失效。执行序数由 run_count 提供
        # （并发执行已被 running_since 占位排除）—— 但 #121 起**手动轮不扣 run_count**，
        # 序数在手动轮上不再单调 ⇒ 补一段随机后缀兜底，同秒两次手动执行也各自唯一。
        run_marker = (
            f"{job.get('id')}-run{int(job.get('run_count') or 0) + 1}"
            f"-{_now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        run_job = dict(job)
        run_job["run_marker"] = run_marker

        binding: _carrier.StoryBinding | None = None
        if str(job.get("story_binding") or "none") != "none":
            try:
                binding = _carrier.resolve_story(job, run_marker=run_marker)
                if binding is not None:
                    run_job["story_context"] = _carrier.build_story_context(job, binding)
                    run_job["story_binding_resolved"] = binding.to_dict()
            except _carrier.StoryUnavailable as exc:
                logger.error("Cron job %s Story 载体不可用 · carrier unavailable: %s", job.get("id"), exc)
                return {
                    "status": "error",
                    "reason": f"Story 载体不可用 · story carrier unavailable: {exc}"[:500],
                }
            except Exception as exc:  # noqa: BLE001 - Story 定位失败 → 明确失败，不静默降级
                logger.exception("Cron job %s Story 定位失败 · carrier resolve failed", job.get("id"))
                return {
                    "status": "error",
                    "reason": f"Story 定位失败 · story resolve failed: {type(exc).__name__}: {exc}"[:500],
                }

        result = await _executor.execute_declared(
            run_job,
            script_runner=self._run_script_segment,
            agent_runner=self._run_agent_segment,
        )

        if binding is not None:
            self._write_story_back(
                run_job, binding, result,
                run_marker=run_marker,
                trigger_kind=trigger_kind,
            )
        return result

    def _write_story_back(
        self,
        job: dict[str, Any],
        binding: "_carrier.StoryBinding",
        result: dict[str, Any],
        *,
        run_marker: str,
        trigger_kind: str = _carrier.TRIGGER_SCHEDULED,
    ) -> None:
        """结论与进展写回 Story（§2.3）。写回失败只挂结果，不改执行结论。

        ``trigger_kind`` 原样传到写回点（这一轮**怎么被触发**的），落到执行记录任务的
        标题前缀与进度日志抬头上（v1.7 §二②）。
        """
        status = str(result.get("status") or "error")
        blockers = [str(result.get("reason") or "")] if status != "ok" else []
        try:
            info = _carrier.write_back(
                job, binding,
                status=status,
                summary=_carrier.summarize_result(
                    result, limit=_carrier.WRITEBACK_SUMMARY_LIMIT, flatten=False
                ),
                blockers=[b for b in blockers if b],
                artifacts=_carrier.artifacts_of(result),
                run_marker=run_marker,
                trigger_kind=trigger_kind,
            )
        except _carrier.StoryUnavailable as exc:
            logger.warning(
                "Cron job %s 写回 Story 失败 · story write-back failed: %s", job.get("id"), exc
            )
            result["story"] = binding.story_id
            result["story_writeback_error"] = str(exc)[:300]
            return
        result["story"] = info.get("story_id")
        result["story_phase"] = info.get("phase_title")
        result["story_task"] = info.get("task_id")
        result["story_writeback"] = info.get("channel")
        result["trigger_kind"] = info.get("trigger_kind")

    async def _run_script_segment(self, job: dict[str, Any]) -> dict[str, Any]:
        """脚本段：确定性工作（系统维护或命令行），不引入智能体的不确定性。"""
        job_type = job.get("job_type")

        if job_type in ("script", "hybrid"):
            return await self._run_script(job)
        if job_type == "curator":
            return await self._run_curator(job)
        if job_type == "backup":
            return await self._run_backup()
        if job_type == "cleanup":
            return await self._run_cleanup()
        if job_type == "agent":
            return {
                "status": "error",
                "reason": "agent 执行体没有脚本段 · agent participation has no script segment",
            }
        return {"status": "error", "reason": f"未知执行体类型 · unknown job type: {job_type!r}"}

    async def _run_agent_segment(
        self, job: dict[str, Any], handoff: dict[str, Any] | None = None
    ) -> Any:
        """智能体接管环节：以归属智能体身份跑一次**隔离**的 agent 轮次（§三 / §四）。

        声明了 ``steps`` 的任务走**静态编排**（§五）：逐步委派到看板并等待结果，依赖由
        看板父任务关系表达，步骤间产物进下一步正文；任一步失败 → 抛出带步骤定位与 Story
        背景的失败，让失败可分析（§2.3 第 3 条）。
        """
        steps = _orchestration.parse_steps(job.get("steps"))
        if not steps:
            return await self.agent_runner(job, handoff)

        resolved = job.get("story_binding_resolved") or {}
        return await _orchestration.run_steps(
            job,
            steps,
            story_context=str(job.get("story_context") or ""),
            story_id=resolved.get("story_id"),
            handoff=handoff,
            run_marker=str(job.get("run_marker") or ""),
            timeout_seconds=float(job.get("timeout_seconds") or 600),
            poll_interval=self.delegate_poll_interval,
        )

    # ── 脚本段：命令行 ────────────────────────────────────────

    async def _run_script(self, job: dict[str, Any]) -> dict[str, Any]:
        """纯脚本执行体（§二 2.1（一））：直跑命令行，无智能体参与。

        退出码 0 = ok，非 0 = error（附 stderr 摘要）。输出落 cron_run_log。
        执行环境按**归属智能体**重建（§三 3.2）—— 脚本同样会触碰外部资源，
        「用谁的凭据、操作谁的空间」是归属的属性，不是脚本自身的属性。
        """
        command = str(job.get("command") or "").strip()
        if not command:
            return {"status": "error", "reason": "script 任务缺少 command"}

        owner = str(job.get("owner") or "")
        try:
            owner_env = _executor.load_owner_environment(owner)
        except _executor.OwnerNotFound as exc:
            # 不静默回退到调度器环境（那会用错误身份读写外部系统）
            return {
                "status": "error",
                "reason": f"归属环境不可用 · owner environment unavailable: {exc}"[:500],
            }

        env = owner_env.sandbox_env()
        env["SHEPHERD_CRON_JOB_ID"] = str(job.get("id") or "")
        env["SHEPHERD_CRON_OWNER"] = owner
        env["SHEPHERD_CRON_PARTICIPATION"] = str(job.get("participation") or "script")

        timeout = float(job.get("timeout_seconds") or 600)
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            # 独立进程组：run 租约丢失 / 超时取消时整组 SIGKILL，不留孤儿进程
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            _kill_process_tree(proc)
            try:  # 收尾：reap 进程并关闭管道（避免留下未关闭的 transport）
                await asyncio.wait_for(proc.communicate(), timeout=5)
            except Exception:
                _kill_process_tree(proc)
                await proc.wait()
            return {
                "status": "error",
                "reason": f"脚本超时 · script timeout after {timeout:g}s",
                "timeout": True,
            }
        except asyncio.CancelledError:
            # run 租约丢失 / 外层取消：先杀子进程（含其后代）并收尾，再原样抛出
            _kill_process_tree(proc)
            try:
                await asyncio.wait_for(proc.communicate(), timeout=5)
            except Exception:
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001 - 清理失败只能放弃
                    pass
            raise

        stdout = (out or b"").decode("utf-8", "replace")[:2000]
        stderr = (err or b"").decode("utf-8", "replace")[:2000]
        # 交接物命名标记：脚本段结束时刻（hybrid 的智能体段按它定位交接物）
        run_marker = f"{job.get('id')}-{_now().strftime('%Y%m%d%H%M%S')}"
        if proc.returncode == 0:
            return {
                "status": "ok",
                "exit_code": 0,
                "stdout": stdout,
                "stderr": stderr,
                "run_marker": run_marker,
                "owner": owner,
            }
        return {
            "status": "error",
            "reason": f"exit_code={proc.returncode}: {stderr[-300:] or stdout[-300:]}",
            "exit_code": proc.returncode,
            "stdout": stdout,
            "run_marker": run_marker,
        }

    async def _run_curator(self, job: dict[str, Any] | None = None) -> dict[str, Any]:
        """记忆整理（每周）：调用真实的 MemoryCurator 跑一轮。

        用户画像阶段（#537）需要 LLM callable —— 这里按本实例的 profile 配置构建
        （``LLM.from_merged_config``），构建失败只让画像阶段跳过，记忆整理照常。
        """
        from ..memory.curator import MemoryCurator
        from ..memory_backend import ImprintBackend
        from ..paths import get_memory_db_path

        db_path = get_memory_db_path()
        if not os.path.isfile(db_path):
            return {"status": "error", "reason": f"memory.db 不存在 · not found: {db_path}"}
        llm_callable = None
        try:
            llm_callable = self._curator_llm_callable()
        except Exception as exc:  # noqa: BLE001 — 无 LLM 只跳过画像，不失败
            logger.warning(
                "curator: LLM callable unavailable (%s: %s) — profile stage skipped",
                type(exc).__name__, exc,
            )
        try:
            backend = ImprintBackend(db_path=db_path)
            report = await MemoryCurator(
                backend, db_path=db_path, llm_callable=llm_callable,
            ).run_weekly()
        except Exception as exc:
            return {"status": "error", "reason": f"curator failed: {exc}"[:500]}
        if report.errors:
            return {"status": "error", "reason": f"curator errors: {report.errors}"[:500]}
        return {
            "status": "ok",
            "action": "curator_cycle",
            "actions": report.total_actions,
            "short_to_decay": report.short_to_decay,
            "decay_to_long": report.decay_to_long,
            "profile_calls": report.profile_calls,
            "profiles_built": report.profiles_built,
            "profiles_skipped": report.profiles_skipped,
            "profiles_failed": report.profiles_failed,
            "profiles_upgraded": report.profiles_upgraded,
            "profiles_downgraded": report.profiles_downgraded,
            "profile_errors": report.profile_errors[:3],
            # compaction（#538-a）：开关关 ⇒ 三项恒 0（0.8.3 输出逐字不变的定义域）
            "compaction_created": report.compaction_created,
            "compaction_updated": report.compaction_updated,
            "compaction_skipped": report.compaction_skipped,
            "compaction_errors": report.compaction_errors[:3],
            # expiration（#538-b）：默认开，只处理显式 expires_at 的行 ⇒ 无到期行时恒 0
            "archived_expired": report.archived_expired,
            "expiration_errors": report.expiration_errors[:3],
        }

    def _curator_llm_callable(self):
        """为周画像阶段构建 LLM callable；无 profile 上下文 ⇒ None（画像跳过）。"""
        profile_id = self.profile or os.environ.get("SHEPHERD_PROFILE") or ""
        if not profile_id:
            return None
        from ..config_loader import load_profile_config
        from ..core.llm import LLM

        merged = load_profile_config(profile_id)
        llm = LLM.from_merged_config(merged, profile_id)

        async def _call(messages, system=None, tools=None):
            return await llm.chat(messages, system=system, tools=tools)

        return _call

    async def _run_backup(self) -> dict[str, Any]:
        """备份 **memory.db + flow.db** 到 ``<data>/backups/``（各留最近 7 份）。

        用 SQLite backup API（WAL 安全）。runtime.db 按数据分层定位为「可随时重建」，
        不参与备份（见 docs/architecture.md 数据分层）。

        🔴 **flow.db 的备份要能证明「新表在里面」**：批次 1/2 在本库里加了 14 张
        状态完整性表（``NEW_STATE_TABLES``）。只拷贝文件不足以说明装全了 —— 备份后
        逐表核对，缺任一张就在返回值里响亮地标 ``missing_tables``（不静默）。
        """
        from ..paths import get_flow_db_path, get_memory_db_path

        results: dict[str, Any] = {"status": "ok", "dbs": {}}
        try:
            backup_dir = os.path.join(os.path.dirname(get_memory_db_path()), "backups")
            os.makedirs(backup_dir, exist_ok=True)
            timestamp = _now().strftime("%Y%m%d_%H%M%S")
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "reason": str(e)}

        memory_path = get_memory_db_path()
        if not os.path.isfile(memory_path):
            results["dbs"]["memory"] = {
                "status": "error",
                "reason": f"memory.db 不存在 · not found: {memory_path}",
            }
        else:
            try:
                dst = os.path.join(backup_dir, f"memory_{timestamp}.db")
                _backup_sqlite(memory_path, dst)
                _rotate_backups(backup_dir, "memory_*.db")
                results["dbs"]["memory"] = {"status": "ok", "path": dst, "source": memory_path}
                logger.info("Backup: memory.db → %s", dst)
            except Exception as e:  # noqa: BLE001
                results["dbs"]["memory"] = {"status": "error", "reason": str(e)}

        flow_path = get_flow_db_path()
        if not os.path.isfile(flow_path):
            # 纯 memory 内核实例可以没有 flow.db —— 这不算备份失败（只是没有可备份的）
            results["dbs"]["flow"] = {
                "status": "skipped",
                "reason": f"flow.db 不存在 · not found: {flow_path}",
            }
        else:
            try:
                dst = os.path.join(backup_dir, f"flow_{timestamp}.db")
                _backup_sqlite(flow_path, dst)
                _rotate_backups(backup_dir, "flow_*.db")
                missing = _missing_tables(dst, NEW_STATE_TABLES)
                results["dbs"]["flow"] = {
                    "status": "ok" if not missing else "incomplete",
                    "path": dst,
                    "source": flow_path,
                    "tables_checked": len(NEW_STATE_TABLES),
                    "missing_tables": list(missing),
                }
                logger.info(
                    "Backup: flow.db → %s（%d 张状态表，缺 %d）",
                    dst, len(NEW_STATE_TABLES), len(missing),
                )
            except Exception as e:  # noqa: BLE001
                results["dbs"]["flow"] = {"status": "error", "reason": str(e)}

        bad = [name for name, info in results["dbs"].items() if info.get("status") == "error"]
        incomplete = [name for name, info in results["dbs"].items() if info.get("status") == "incomplete"]
        if bad:
            results["status"] = "error"
            results["reason"] = f"备份失败: {', '.join(bad)}"
        elif incomplete:
            results["status"] = "incomplete"
            results["reason"] = (
                f"备份已成但缺状态表（迁移没跑完）: {', '.join(incomplete)}"
            )
        return results

    async def _run_cleanup(self) -> dict[str, Any]:
        """清理 30 天前已结束的会话。"""
        try:
            with _tx() as conn:
                result = conn.execute(
                    """DELETE FROM sessions
                       WHERE ended_at IS NOT NULL
                       AND ended_at < datetime('now', '-30 days', 'localtime')"""
                )
                deleted = result.rowcount
            logger.info("Cleanup: removed %d old sessions", deleted)
            return {"status": "ok", "deleted_sessions": deleted}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    # ── Profile lifecycle hooks（§三 3.3 归属智能体停用/迁移不留孤儿）──

    def on_profile_suspended(self, profile_id: str) -> None:
        """归属智能体被停用 → 其名下任务进入 suspended（控制态）+ 逐条留痕 + 状态通知。

        审计**逐任务**记录（而非只记一条归属级事件）：变更的是每一条任务的
        status，必须能按 ``cron audit <job_id>`` 查到「它为什么被暂停」（§十一 11.3）。

        通知口径（P4.2）：这里发的是**暂停通知（状态）** —— 只告知「已暂停」，
        不携带求助请求；需要人工介入的「请求输入」由 escalate 单独交付（两者混在
        一起会让状态通知被误读成求助）。
        """
        ensure_schema()
        reason = f"归属智能体 {profile_id} 被停用 · owner profile suspended"
        with _tx() as conn:
            rows = conn.execute(
                "SELECT id, status FROM cron_jobs WHERE owner = ? AND status = 'active'",
                (profile_id,),
            ).fetchall()
            conn.execute(
                "UPDATE cron_jobs SET status = 'suspended' WHERE owner = ? AND status = 'active'",
                (profile_id,),
            )
        for row in rows:
            record_job_audit(
                row["id"], changed_by="system:profile", field="status",
                old_value=row["status"], new_value="suspended", reason=reason,
            )
        if rows:
            # 暂停通知（状态）：每个归属投递一条 —— 不依赖人去看日志才发现任务停了
            try:
                from .delivery import notify_suspended_now

                notify_suspended_now(
                    {"id": f"profile:{profile_id}", "name": f"{profile_id} 名下定时任务",
                     "owner": profile_id, "delivery_target": "home"},
                    reason=f"{reason}（共 {len(rows)} 条任务）",
                    count=len(rows),
                )
            except Exception:  # noqa: BLE001 - 通知失败不影响暂停本身
                logger.exception("暂停通知投递失败 · suspend notice failed")
        logger.info("Cron jobs for profile %s → suspended (%d)", profile_id, len(rows))

    def on_profile_archived(self, profile_id: str) -> None:
        """归属智能体被归档 → 其名下任务 disabled（显式处理，不留孤儿）+ 逐条留痕。"""
        ensure_schema()
        reason = f"归属智能体 {profile_id} 被归档 · owner profile archived"
        with _tx() as conn:
            rows = conn.execute(
                "SELECT id, status FROM cron_jobs WHERE owner = ?", (profile_id,)
            ).fetchall()
            conn.execute(
                "UPDATE cron_jobs SET status = 'disabled' WHERE owner = ?", (profile_id,)
            )
        for row in rows:
            record_job_audit(
                row["id"], changed_by="system:profile", field="status",
                old_value=row["status"], new_value="disabled", reason=reason,
            )
        logger.info("Cron jobs for profile %s → disabled (%d)", profile_id, len(rows))

    def on_profile_activated(self, profile_id: str) -> None:
        """归属智能体恢复 → 其名下被停用/暂停的任务回到 active（重算下次触发）+ 逐条留痕。"""
        ensure_schema()
        now_str = _fmt(_now())
        reason = f"归属智能体 {profile_id} 恢复 · owner profile activated"
        with _tx() as conn:
            rows = conn.execute(
                """SELECT id, status, schedule FROM cron_jobs
                   WHERE owner = ? AND status IN ('suspended', 'disabled')""",
                (profile_id,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    """UPDATE cron_jobs SET status = 'active', next_run_at = ?,
                       fail_count = 0, last_error = NULL, attention_required = 0,
                       retry_closed_at = NULL, updated_at = ? WHERE id = ?""",
                    (compute_next_run(row["schedule"]), now_str, row["id"]),
                )
        for row in rows:
            record_job_audit(
                row["id"], changed_by="system:profile", field="status",
                old_value=row["status"], new_value="active", reason=reason,
            )
        logger.info("Cron jobs for profile %s → active (%d)", profile_id, len(rows))


def _age_seconds(ts: str | None) -> float:
    """本地时间字符串距今秒数（解析失败视为「非常旧」，可被清理）。"""
    if not ts:
        return float("inf")
    try:
        return (_now() - datetime.strptime(ts, _TS_FMT)).total_seconds()
    except Exception:
        return float("inf")


# ── 网关接线 · Gateway startup hook ─────────────────────────

def _default_wake_handler(record: dict[str, Any]) -> None:
    """默认唤醒处理器：唤醒已落收件箱并由调度侧投递到归属目标，这里只做可见化。

    （把结果注入归属 agent 的会话管线属宿主接线：宿主用 ``wake_handler`` 注入。）
    """
    print(
        f"[cron] wake consumed — job={record.get('job_id')} owner={record.get('owner')} "
        f"status={record.get('status')} · 结果已投递给归属智能体",
        flush=True,
    )


def start_cron_scheduler(
    profile: str | None = None,
    config: dict[str, Any] | None = None,
    *,
    check_interval: float | None = None,
    wake_handler: Any = None,
    delivery: Any = None,
):
    """随网关启动拉起调度循环（后台守护线程）。

    受 ``deployment.cron_enabled`` 开关控制（**默认开启**：未显式配置即启动；
    显式设 false 则不启动、不查询、不执行）。缺省传入（config 为 None / 空）时按
    「无配置即不启用」保守处理，返回 None —— 网关路径始终传入 config_loader 合并后的配置。
    返回线程对象；未启用则返回 None。调度器随网关进程生命周期 —— 网关停机即停止，
    不产生孤儿定时器（见 docs/design/scheduling.md §六）。

    同时拉起**唤醒消费循环**（§十 10.3）：调度侧写出唤醒记录后，归属进程按常规流程
    消费它。宿主可通过 ``wake_handler`` 注入「把结果作为一条入站消息交给 agent 管线」。
    """
    import threading

    deployment = (config or {}).get("deployment", {}) or {}
    if not deployment.get("cron_enabled", False):
        logger.info(
            "Cron scheduler disabled by config (deployment.cron_enabled=false) — 未启动 · not started"
        )
        return None

    interval = check_interval
    if interval is None:
        interval = deployment.get("cron", {}).get("check_interval", DEFAULT_CHECK_INTERVAL)

    scheduler = CronScheduler(
        check_interval=interval, profile=profile,
        delivery=delivery, wake_handler=wake_handler,
    )

    def _loop() -> None:
        try:
            asyncio.run(scheduler.run())
        except Exception:
            logger.exception("Cron scheduler thread exited unexpectedly")

    thread = threading.Thread(target=_loop, daemon=True, name="cron-scheduler")
    thread.start()

    # 唤醒消费：只认领投给本 profile 的记录（跨 profile 的唤醒由对方进程消费）
    if profile:
        poller = _delivery.CronWakePoller(
            profile,
            wake_handler or _default_wake_handler,
            interval=float(deployment.get("cron", {}).get("wake_poll_interval", 30)),
        )

        def _wake_loop() -> None:
            try:
                asyncio.run(poller.run())
            except Exception:
                logger.exception("Cron wake poller thread exited unexpectedly")

        threading.Thread(target=_wake_loop, daemon=True, name="cron-wake").start()

    print(
        f"[cron] scheduler started — profile={profile or 'default'} "
        f"check={interval}s owner={_lease_owner()}",
        flush=True,
    )
    return thread


if __name__ == "__main__":  # 手工冒烟：python -m shepherd.cron.scheduler [seconds]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _seconds = float(sys.argv[1]) if len(sys.argv) > 1 else float(DEFAULT_CHECK_INTERVAL)

    async def _smoke() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(_seconds, stop.set)
        await CronScheduler(check_interval=min(_seconds, 5)).run(stop)

    asyncio.run(_smoke())
