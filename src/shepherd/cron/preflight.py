"""cron 预检 —— ``validate`` / ``dry_run`` / ``run_once`` 的**唯一**预检源（0.10.0 · #121）。

为什么需要：任务登记完之后，智能体与人都需要一个「不产生副作用地先问一句」的通道 ——
缺的技能、不存在的命令、解析不了的表达式、没配的 home_channel、未授权的投递目标，
都应当在**执行之前**被明确指出来，而不是等到某个深夜的调度里静默失败。

三条不变式（Design: docs/design/scheduling.md「预检、dry_run 与受控 run-once」）:

1. **只读** —— 不写任何库、不弹审批、不跑子进程、不加载模型、不发送消息；
2. **不回显凭据** —— 只给存在性 / 解析结果（布尔、名字、解析出的目标），
   任何 message 都过 :func:`shepherd.cron.redact.redact_secrets`；
3. **稳定错误码** —— 每条判定有固定 ``code``（下表），调用方（工具层 / 测试）按码断言。

错误码（blocking · ``ok=False``）:

    owner_missing / owner_not_found
    home_missing
    schedule_invalid
    job_type_invalid / participation_invalid
    command_missing / prompt_missing / agent_segment_missing / handoff_format_missing
    skill_not_found
    command_not_found
    delivery_target_unresolved / delivery_target_not_allowed
    max_runs_invalid / timeout_invalid / until_invalid（仅 draft）

警告码（不阻断 · 仍 ``ok=True``）:

    credentials_absent / command_not_fully_verified / delivery_disabled / cron_disabled

Design: docs/design/scheduling.md §九（「预检、dry_run 与受控 run-once」）
"""

from __future__ import annotations

import os
import shlex
import shutil
from datetime import datetime
from typing import Any

from ..config_loader import DEFAULT_CONFIG
from ..config_schema import CONFIG_SCHEMA
from . import delivery as _delivery
from . import time_bounds as _time_bounds
from .executor import OwnerNotFound, load_owner_environment
from .redact import REDACTED as REDACTED_PLACEHOLDER, redact_secrets

#: 草稿候选的约定 id（工具层构造 draft 时写入；``_draft=True`` 亦可）。
DRAFT_ID = "draft"

#: 执行体 / 参与程度白名单（与 ``cron.executor.PARTICIPATION_MODES`` 同集）。
JOB_TYPES = ("script", "hybrid", "agent")
HANDOFF_FORMATS = ("json", "text")

#: ``next_runs`` 连算的次数（「接下来 3 次触发」）。
NEXT_RUNS_COUNT = 3

#: 单次超时上限（与工具层边界 4 同口径）。
TIMEOUT_LIMIT = 1800

#: 消息 / 命令文本的脱敏截断上限。
MESSAGE_LIMIT = 300

#: ``tools.cron.max_runs_limit``（与 cron_tool 同键、同 schema 取值域）。
CRON_MAX_RUNS_LIMIT_KEY = "tools.cron.max_runs_limit"

#: 策略拒绝码 → 错误条目里的字段名（041 · #123）—— 校验失败时指回具体字段。
_POLICY_FIELD_BY_CODE = {
    "misfire_policy_invalid": "misfire_policy",
    "max_lateness_invalid": "max_lateness_seconds",
    "overlap_policy_invalid": "overlap_policy",
    "max_jitter_invalid": "max_jitter_seconds",
    "resource_locks_invalid": "resource_locks",
}

#: shell 元字符 —— 出现即视为「无法静态证明」的复合命令（只给 warning，**绝不执行**）。
_SHELL_META_CHARS = frozenset("|&;<>()$`\\\n")

#: 只存在于 shell 内建、不是可执行文件的命令名（静态解析会把它们判「找不到」，
#: 那是误判 —— 一律归入「无法静态证明」的 warning）。
_SHELL_BUILTINS = frozenset(
    {
        "cd", "export", "unset", "set", "source", ".", "eval", "exec", "alias",
        "unalias", "shift", "trap", "umask", "local", "declare", "typeset", "readonly",
        "exit", "return", "break", "continue", "wait", "read", ":", "!",
    }
)


# ── 条目构造 · Entry builders ────────────────────────────────────────────


def _err(code: str, field: str, message: str) -> dict[str, Any]:
    return {"code": code, "field": field, "message": message}


def _warn(code: str, field: str, message: str) -> dict[str, Any]:
    return {"code": code, "field": field, "message": message}


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _provided(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


# ── 解析辅助 · Resolution helpers ────────────────────────────────────────


def _max_runs_limit(owner: str) -> int:
    """当前生效的 ``tools.cron.max_runs_limit``（配置层坏 ⇒ 退回内置默认）。"""
    spec = CONFIG_SCHEMA[CRON_MAX_RUNS_LIMIT_KEY]
    lo = int(spec.min or 1)
    hi = int(spec.max or 10000)
    default = int(DEFAULT_CONFIG["tools"]["cron"]["max_runs_limit"])
    try:
        from .. import config_loader

        raw = config_loader.load_config_value(CRON_MAX_RUNS_LIMIT_KEY, agent=owner or "")
    except Exception:  # noqa: BLE001 - 配置层整体不可读 ⇒ 退回默认（与 cron_tool 同口径）
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < lo or raw > hi:
        return default
    return raw


def _next_runs(
    schedule: str,
    count: int = NEXT_RUNS_COUNT,
    *,
    job_id: str = "",
    max_jitter: int = 0,
) -> list[str]:
    """按表达式连算接下来 ``count`` 次触发（解析失败 ⇒ 空列表）。

    041（#123）：每槽加上**确定性抖动**（``jitter_offset(job_id, 基准槽, max_jitter)``）——
    ``max_jitter=0`` 时逐字等于旧实现；下一槽的基准仍取**未抖动**槽位（保持槽位对齐）。
    """
    from . import policy as _policy
    from . import storage as _storage
    from .scheduler import CronError, compute_next_run

    out: list[str] = []
    base = _storage._now()
    for _ in range(count):
        try:
            slot = compute_next_run(schedule, base=base)
        except CronError:
            return []
        offset = _policy.jitter_offset(str(job_id or ""), slot, int(max_jitter or 0))
        out.append(_policy.shift_slot(slot, offset) if offset else slot)
        try:
            base = datetime.strptime(slot, _storage._TS_FMT)
        except (TypeError, ValueError):
            return out
    return out


def _analyze_command(command: str, path: str) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """command 的**静态**解析 —— 只查 PATH / 可执行位，绝不执行。

    Returns: ``(resolved_command, error_entry|None, warning_entry|None)``
    """
    text = (command or "").strip()
    info: dict[str, Any] = {"text": text, "executable": "", "verified": False}
    if not text:
        return info, None, None

    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        return (
            info,
            None,
            _warn(
                "command_not_fully_verified",
                "command",
                "命令无法被静态拆分（引号不闭合等）：未验证可执行文件是否存在，运行前请自查 · "
                "command could not be statically parsed",
            ),
        )

    if not tokens:
        info["text"] = ""
        return info, None, None

    first = tokens[0]
    composite = any(ch in _SHELL_META_CHARS for ch in text)
    assignment_prefix = "=" in first
    builtin = first in _SHELL_BUILTINS
    if composite or assignment_prefix or builtin:
        info["executable"] = first
        return (
            info,
            None,
            _warn(
                "command_not_fully_verified",
                "command",
                f"命令含管道 / 重定向 / shell 内建 / 变量展开等无法静态证明的语法（首词 {first!r}）："
                "只做静态解析、不执行，也不验证可执行文件是否存在",
            ),
        )

    if "/" in first:
        resolved = first if (os.path.isfile(first) and os.access(first, os.X_OK)) else ""
    else:
        resolved = shutil.which(first, path=path) or ""
    info["executable"] = resolved
    if not resolved:
        return (
            info,
            _err(
                "command_not_found",
                "command",
                f"命令在归属环境的 PATH 中找不到可执行文件：{first!r}",
            ),
            None,
        )
    info["verified"] = True
    return info, None, None


def _check_draft_bounds(job: dict[str, Any], owner: str, errors: list[dict[str, Any]]) -> None:
    """draft 专属的数值 / 时间边界（与 create 的范围口径一致）。"""
    limit = _max_runs_limit(owner)
    max_runs = job.get("max_runs")
    runs = _as_int(max_runs)
    if runs is None or runs < 1 or runs > limit:
        errors.append(
            _err(
                "max_runs_invalid",
                "max_runs",
                f"最大执行次数非法：{max_runs!r}（需为正整数且不超过 {limit}）",
            )
        )
    timeout = _as_int(job.get("timeout_seconds"))
    if timeout is None or timeout <= 0 or timeout > TIMEOUT_LIMIT:
        errors.append(
            _err(
                "timeout_invalid",
                "timeout_seconds",
                f"单次超时非法：{job.get('timeout_seconds')!r}（需为正整数且不超过 {TIMEOUT_LIMIT}）",
            )
        )
    until = job.get("until")
    if _provided(until):
        try:
            normalized = _time_bounds.normalize_until(until)
            if normalized is not None:
                _time_bounds.ensure_future(normalized)
        except _time_bounds.UntilError as exc:
            errors.append(_err("until_invalid", "until", str(exc)))


def is_draft(job: dict[str, Any]) -> bool:
    """这份候选是不是**未落库**的草稿（按约定 id / 显式标记判断）。"""
    return bool(job.get("_draft")) or str(job.get("id") or "").strip() == DRAFT_ID


# ── 对外入口 · Public API ────────────────────────────────────────────────


def _redact(text: Any, secrets: tuple[str, ...] = ()) -> str:
    """脱敏 + 截断；并把归属 profile.env 里的**凭据值**（出现即）替换为占位符。

    #121 验收：返回 JSON 不得包含 profile.env 中的任何值 —— 形态脱敏（``redact_secrets``）
    认不出裸值，所以再按已知凭据值做一次字面替换（值越长越先替换）。
    """
    out = redact_secrets(text, MESSAGE_LIMIT)
    for value in secrets:
        if value and len(value) >= 6 and value in out:
            out = out.replace(value, REDACTED_PLACEHOLDER)
    return out


def validate_job(job: dict[str, Any], *, caller_owner: str | None = None) -> dict[str, Any]:
    """对一条任务（现有行或草稿）做**只读**预检。

    Args:
        job: 任务 dict（``cron_jobs`` 行，或工具层按 create 字段构造的 draft 候选）。
        caller_owner: 调用者 profile —— 仅在 ``job["owner"]`` 缺失时兜底解析。

    Returns:
        ``{"ok": bool, "errors": [...], "warnings": [...], "resolved": {...},
        "unsupported": []}``；``ok`` 为 True ⇔ 没有任何 blocking error。
        所有 message / 命令文本均已过 :func:`redact_secrets`（≤300 字符）。
    """
    data = dict(job or {})
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    resolved: dict[str, Any] = {
        "owner": "",
        "job_type": "",
        "participation": "",
        "skills": [],
        "command": {"text": "", "executable": "", "verified": False},
        "delivery_target": "",
        "delivery_target_resolved": "",
        "next_runs": [],
        "cron_enabled": None,
        "home_exists": False,
        "credentials_loaded": False,
        # 041（#123）：生效调度策略（show / list / validate / dry_run 永远读它）
        "effective_policy": {},
    }

    # ① 归属环境（owner / profile / home / 凭据 / 技能目录）
    owner = str(data.get("owner") or caller_owner or "").strip()
    resolved["owner"] = owner
    owner_env = None
    if not owner:
        errors.append(_err("owner_missing", "owner", "任务未声明归属智能体 · job has no owner"))
    else:
        try:
            owner_env = load_owner_environment(owner)
        except OwnerNotFound:
            errors.append(
                _err("owner_not_found", "owner", f"归属智能体不存在 · owner profile not found: {owner}")
            )
        except Exception as exc:  # noqa: BLE001 - 加载失败同样是「归属不可用」
            errors.append(
                _err(
                    "owner_not_found",
                    "owner",
                    f"归属智能体无法加载 · cannot load owner profile {owner}: {type(exc).__name__}",
                )
            )

    if owner_env is not None:
        home = owner_env.home or ""
        home_ok = bool(home) and os.path.isdir(home) and os.access(home, os.R_OK | os.X_OK)
        resolved["home_exists"] = home_ok
        if not home_ok:
            errors.append(
                _err(
                    "home_missing",
                    "owner",
                    f"归属 {owner} 的 home 目录不存在或不可读（脚本段 HOME 的落点）",
                )
            )
        resolved["credentials_loaded"] = bool(owner_env.credentials)
        if not owner_env.credentials:
            warnings.append(
                _warn(
                    "credentials_absent",
                    "owner",
                    f"归属 {owner} 未配置 profile.env 凭据（任务若不需要凭据可忽略）",
                )
            )
        deployment = owner_env.config.get("deployment") or {}
        cron_enabled = deployment.get("cron_enabled", True) is not False
        resolved["cron_enabled"] = bool(cron_enabled)
        if not cron_enabled:
            warnings.append(
                _warn(
                    "cron_disabled",
                    "deployment",
                    f"归属 {owner} 配置 deployment.cron_enabled=false：调度器不会自动运行本任务"
                    "（手动 run_once 仍可执行）",
                )
            )

    # ② 执行体 / 参与程度 / 必填字段
    job_type = str(data.get("job_type") or "").strip().lower()
    resolved["job_type"] = job_type
    if job_type not in JOB_TYPES:
        errors.append(
            _err(
                "job_type_invalid",
                "job_type",
                f"执行体类型非法：{job_type or '-'}（可选：{'/'.join(JOB_TYPES)}）",
            )
        )
    participation = str(data.get("participation") or job_type or "").strip().lower()
    resolved["participation"] = participation
    if participation not in JOB_TYPES:
        errors.append(
            _err(
                "participation_invalid",
                "participation",
                f"参与程度非法：{participation or '-'}（可选：{'/'.join(JOB_TYPES)}）",
            )
        )

    if participation in ("script", "hybrid") and not str(data.get("command") or "").strip():
        errors.append(
            _err("command_missing", "command", f"{participation} 任务必须声明 command（脚本段命令）")
        )
    if participation == "hybrid":
        handoff = str(data.get("handoff_format") or "").strip().lower()
        if handoff not in HANDOFF_FORMATS:
            errors.append(
                _err(
                    "handoff_format_missing",
                    "handoff_format",
                    f"hybrid 任务必须声明 handoff_format（可选：{'/'.join(HANDOFF_FORMATS)}）",
                )
            )
    if participation in ("hybrid", "agent") and not str(data.get("agent_segment") or "").strip():
        errors.append(
            _err(
                "agent_segment_missing",
                "agent_segment",
                f"{participation} 任务必须声明 agent_segment（智能体接管环节）",
            )
        )
    if participation == "agent" and not str(data.get("prompt") or "").strip():
        errors.append(_err("prompt_missing", "prompt", "agent 任务必须声明 prompt（智能体段提示词）"))

    # ③ 调度表达式 + 接下来 3 次触发
    schedule = str(data.get("schedule") or "").strip()
    schedule_ok = False
    if not schedule:
        errors.append(_err("schedule_invalid", "schedule", "调度表达式为空 · empty schedule expression"))
    else:
        try:
            from .scheduler import CronError, validate_schedule

            validate_schedule(schedule)
            schedule_ok = True
        except Exception as exc:  # noqa: BLE001 - CronError 及其它解析错误都按非法处理
            errors.append(_err("schedule_invalid", "schedule", f"调度表达式非法：{exc}"))
    if schedule_ok:
        # 041（#123）：生效策略（枚举 / 范围 / 锁名先校验）→ ``next_runs`` 含确定性抖动
        from . import policy as _policy

        try:
            _policy.normalize_policy_fields(
                misfire_policy=data.get("misfire_policy"),
                max_lateness_seconds=data.get("max_lateness_seconds"),
                overlap_policy=data.get("overlap_policy"),
                max_jitter_seconds=data.get("max_jitter_seconds"),
                resource_locks=(
                    data.get("resource_locks")
                    if data.get("resource_locks") not in (None, "") else None
                ),
            )
        except _policy.PolicyError as exc:
            field = _POLICY_FIELD_BY_CODE.get(exc.code, "misfire_policy")
            errors.append(_err(exc.code, field, str(exc)))
        effective = _policy.effective_policy(data)
        resolved["effective_policy"] = effective
        resolved["next_runs"] = _next_runs(
            schedule,
            job_id=str(data.get("id") or ""),
            max_jitter=int(effective.get("max_jitter_seconds") or 0),
        )

    # ④ 技能名解析（只报技能名，不带路径）
    skill_dirs = list(owner_env.skill_dirs) if owner_env is not None else []
    for name in [s.strip() for s in str(data.get("skills") or "").split(",") if s.strip()]:
        found = any(os.path.isfile(os.path.join(d, name, "SKILL.md")) for d in skill_dirs)
        resolved["skills"].append({"name": name, "found": found})
        if not found:
            errors.append(
                _err(
                    "skill_not_found",
                    "skills",
                    f"技能不存在：{name}（归属 {owner or '-'} 的技能目录里找不到）",
                )
            )

    # ⑤ command 静态解析（绝不执行）
    command_text = str(data.get("command") or "").strip()
    if command_text:
        path_env = ""
        if owner_env is not None:
            try:
                path_env = str(owner_env.sandbox_env().get("PATH") or "")
            except Exception:  # noqa: BLE001 - 取不到 PATH 就退回进程 PATH
                path_env = ""
        path_env = path_env or os.environ.get("PATH") or os.defpath
        info, cmd_err, cmd_warn = _analyze_command(command_text, path_env)
        resolved["command"] = info
        if cmd_err is not None:
            errors.append(cmd_err)
        if cmd_warn is not None:
            warnings.append(cmd_warn)

    # ⑥ 投递目标（reaction=never 时不解析，只给 warning）
    reaction = str(data.get("reaction") or "on_failure").strip().lower() or "on_failure"
    if reaction == "never":
        warnings.append(
            _warn("delivery_disabled", "reaction", "反应策略为 never：不投递结果，也不校验投递目标")
        )
    elif owner_env is not None:
        declared = str(data.get("delivery_target") or "home").strip() or "home"
        target, why = _delivery.resolve_delivery_target({**data, "owner": owner, "delivery_target": declared})
        if not target:
            errors.append(
                _err("delivery_target_unresolved", "delivery_target", f"投递目标无法解析：{why}")
            )
        else:
            try:
                resolved["delivery_target"] = _delivery.validate_delivery_target(owner, declared)
            except Exception as exc:  # noqa: BLE001 - CronError「未授权 / 非法目标」
                errors.append(_err("delivery_target_not_allowed", "delivery_target", str(exc)))
            else:
                # 具体投递落点（chat_id / flute agent 名）—— 只给解析结果，不是凭据
                resolved["delivery_target_resolved"] = target

    # ⑦ draft 的数值 / 时间边界
    if is_draft(data):
        _check_draft_bounds(data, owner, errors)

    # ⑧ 脱敏（message 与命令文本）：不得回显任何 env / 凭据值
    #    形态脱敏（redact_secrets）+ 已知凭据值字面替换（profile.env 里的值）
    secrets = tuple(
        sorted(
            {str(v) for v in (owner_env.credentials.values() if owner_env is not None else [])
             if len(str(v)) >= 6},
            key=len,
            reverse=True,
        )
    )
    for bucket in (errors, warnings):
        for item in bucket:
            item["message"] = _redact(item["message"], secrets)
    resolved["command"]["text"] = _redact(resolved["command"]["text"], secrets)

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "resolved": resolved,
        "unsupported": [],
    }


def unsupported_segments(participation: str) -> list[dict[str, str]]:
    """dry_run 的**固定** unsupported 列表 —— 任何执行段都是 ``static_only``。

    调度器无法保证任意 shell 命令或模型回合没有外部副作用，所以 dry_run 只给静态计划：
    ``script`` 任务 → script 段；``hybrid`` → script + agent；``agent`` → agent 段。
    """
    mode = (participation or "").strip().lower()
    if mode == "hybrid":
        steps = ["script", "agent"]
    elif mode == "agent":
        steps = ["agent"]
    else:
        steps = ["script"]
    return [{"step": step, "reason": "dry_run_static_only"} for step in steps]


__all__ = [
    "DRAFT_ID",
    "HANDOFF_FORMATS",
    "JOB_TYPES",
    "MESSAGE_LIMIT",
    "NEXT_RUNS_COUNT",
    "TIMEOUT_LIMIT",
    "is_draft",
    "unsupported_segments",
    "validate_job",
]
