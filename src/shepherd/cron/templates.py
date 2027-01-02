"""可移植 cron 模板 —— 版本化导出 / 导入、批量提案、本地接管（0.10.0 · #124）。

为什么需要：周期任务跨安装 / 跨 profile 迁移时，「把定义抄一遍」既容易带走本机绑定
（owner / delivery_target / 运行态），也容易把凭据随 command / prompt 抄出去。这里把
可移植部分收成一个**版本化声明式文件**（`cron-template-bundle`，`schema_version: 1`），
其余全部留给本地显式选择。

三条不变式（Design: docs/design/scheduling.md §10.8）:

1. **导出只含可移植字段白名单** —— 归属 / 投递目标 / 运行态 / 审批 / 运行历史结构上排除；
   `command` / `prompt` / `steps[].body` 等字符串再做敏感扫描，命中即拒绝（不提供覆盖开关）。
   导出物**视同公开级别**。
2. **提案与任务彻底分表** —— `distribute` 只 INSERT `cron_template_proposals`；
   不写 `cron_jobs`、不触发调度。缺依赖时提案保持 `proposed`，补齐后重新预览 / 接管。
3. **接管只能由本地人类 CLI 显式执行** —— `adopt` 必须显式给 owner / delivery_target /
   assignee 映射，最终走 `scheduler.create_job` 既有闸门（不直写 `cron_jobs`、不沿用源 owner）。
   agent 侧 cron 工具不暴露本模块任何动作；SelfGuard 拦 `shepherd cron template adopt`。

预览错误码（blocking · `ok=False`，稳定）:

    bundle_invalid / format_unsupported / schema_unsupported
    template_id_invalid / template_required / template_ambiguous / template_not_found
    revision_mismatch / definition_invalid / non_portable_field / duplicate_template
    sensitive_content_detected
    owner_missing / owner_invalid / owner_not_found
    delivery_target_required / delivery_target_not_allowed
    skill_missing / flow_missing / story_declaration_invalid
    step_limit_exceeded / step_invalid / assignee_unresolved
    policy_invalid / max_runs_invalid / timeout_invalid
    + `preflight.validate_job` 的其余稳定码（schedule_invalid / command_not_found / …）

接管结论（`adopt_*` 的 `status`）:

    adopted / already_adopted / orphaned_application / revision_conflict / rejected

警告码（不阻断）:

    non_portable_path（绝对路径） + preflight 的提醒（credentials_absent 等）
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from typing import Any

from . import orchestration as _orchestration
from . import policy as _policy
from . import redact as _redact
from .cross_owner import is_valid_owner
from .executor import OwnerNotFound, load_owner_environment
from .redact import redact_secrets
from . import storage as _storage
from .storage import CronError

#: bundle 文件形态与版本（导入必须逐字匹配；不兼容版本直接拒）。
BUNDLE_FORMAT = "cron-template-bundle"
SCHEMA_VERSION = 1

#: 模板 id 形如 kebab-case 的小写名字（4–64 字符）。
TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{3,63}$")

#: `revision` = ``sha256(canonical_json(definition))[:16]``。
REVISION_LEN = 16

#: 可移植字段白名单（**导出只写这些**；导入出现名单外的键即 `non_portable_field`）。
PORTABLE_FIELDS: tuple[str, ...] = (
    "name", "schedule", "job_type", "participation",
    "agent_segment", "handoff_format", "prompt", "command", "skills",
    "flow", "story_binding", "story_window", "steps", "reaction",
    "wake_budget_per_hour", "max_runs", "timeout_seconds",
    # 041（#123）：调度策略字段 —— 随模板一起迁移（不含派生列 next_run_jitter_seconds）
    "misfire_policy", "max_lateness_seconds", "overlap_policy",
    "max_jitter_seconds", "resource_locks",
)

#: 结构上**永不**进入模板的列（本地绑定 / 运行态 / 审批 / 历史）—— 只用于文档与报错提示。
NON_PORTABLE_FIELDS: tuple[str, ...] = (
    "id", "owner", "created_by", "delivery_target", "origin", "status",
    "next_run_at", "next_run_jitter_seconds", "last_run_at", "last_result",
    "last_error", "run_count", "base_max_runs", "running_since", "fail_count",
    "retry_closed_at", "attention_required", "created_at", "updated_at",
    "until", "base_until", "stop_reason", "exhaustion_notified_at",
)

#: `steps[]` 只保留这四个字段（与 ``cron/orchestration.py::STEP_FIELDS`` 同集）。
STEP_FIELDS: tuple[str, ...] = _orchestration.STEP_FIELDS

#: 提案 / 接管记录的状态取值。
PROPOSAL_STATUSES: tuple[str, ...] = ("proposed", "adopted")
APPLICATION_STATUSES: tuple[str, ...] = ("pending", "active", "orphaned", "superseded")

#: `preflight.validate_job` 里由本模块**先行**判过的码（不重复报）。
_PF_OWN_CODES = frozenset(
    {
        "owner_missing", "owner_not_found", "skill_not_found",
        "delivery_target_unresolved", "delivery_target_not_allowed",
        "misfire_policy_invalid", "max_lateness_invalid",
        "overlap_policy_invalid", "max_jitter_invalid", "resource_locks_invalid",
    }
)

#: 策略字段拒绝码 → 字段名（与 ``cron/preflight.py::_POLICY_FIELD_BY_CODE`` 同集）。
_POLICY_FIELD_BY_CODE = {
    "misfire_policy_invalid": "misfire_policy",
    "max_lateness_invalid": "max_lateness_seconds",
    "overlap_policy_invalid": "overlap_policy",
    "max_jitter_invalid": "max_jitter_seconds",
    "resource_locks_invalid": "resource_locks",
}

_TS_FMT = "%Y-%m-%d %H:%M:%S"


class TemplateError(CronError):
    """模板导出 / 分发被拒（携带稳定错误码与条目；CLI 据此给退出码 2）。"""

    def __init__(self, code: str, message: str, *, errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = code
        self.errors = errors or [{"code": code, "field": "", "message": message}]


# ── 纯函数：规范化 / 摘要 / 白名单 ────────────────────────────────────────


def canonical_json(value: Any) -> str:
    """规范化 JSON —— 摘要的唯一输入口径（键排序、无多余空白、不转义非 ASCII）。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_revision(definition: dict[str, Any]) -> str:
    """``revision`` = ``sha256(canonical_json(definition))[:16]``（同内容 ⇒ 同修订）。"""
    digest = hashlib.sha256(canonical_json(definition).encode("utf-8")).hexdigest()
    return digest[:REVISION_LEN]


def normalize_template_id(raw: str | None) -> str | None:
    """规范化 ``template_id``；不合法返回 None（不做模糊修正）。"""
    text = str(raw or "").strip().lower()
    if not text:
        return None
    if TEMPLATE_ID_RE.match(text) is None:
        return None
    return text


def _default_template_id_for_job(job_id: str) -> str:
    """缺省 ``template_id``：``job-<job_id>``（非法字符折成 ``-``，并截断到 64）。"""
    slug = re.sub(r"[^a-z0-9._-]+", "-", str(job_id or "").strip().lower()).strip("-")
    slug = slug or "unnamed"
    return f"job-{slug}"[:64].rstrip("-_.")


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _step_items(raw: Any) -> list[dict[str, Any]]:
    """把 ``steps``（JSON 串 / 列表）收成白名单形态的步骤列表（只留四个字段）。"""
    out: list[dict[str, Any]] = []
    for step in _orchestration.parse_steps(raw):
        item: dict[str, Any] = {
            "title": _clean_text(step.get("title")),
            "assignee": _clean_text(step.get("assignee")),
        }
        body = _clean_text(step.get("body"))
        if body:
            item["body"] = body
        if step.get("timeout_seconds") is not None:
            try:
                item["timeout_seconds"] = int(step["timeout_seconds"])
            except (TypeError, ValueError):
                pass
        out.append(item)
    return out


def build_definition_from_job(job: dict[str, Any]) -> dict[str, Any]:
    """从 ``cron_jobs`` 行构造**可移植定义**（只含白名单字段；空值省略）。

    ``reaction`` / ``story_binding`` / 调度策略等有默认值的字段**总是写出**——它们是
    定义的组成部分，省略会让「默认值变了」变成静默行为变化；其余可空字段（prompt /
    command / skills / flow / steps / max_runs …）为空即省略（＝未声明）。
    """
    definition: dict[str, Any] = {
        "name": _clean_text(job.get("name")),
        "schedule": _clean_text(job.get("schedule")),
        "job_type": _clean_text(job.get("job_type")),
        "participation": _clean_text(job.get("participation") or job.get("job_type")),
        "story_binding": _clean_text(job.get("story_binding")) or "none",
        "reaction": _clean_text(job.get("reaction")) or "on_failure",
    }
    for key in ("agent_segment", "handoff_format", "prompt", "command", "skills", "flow", "story_window"):
        text = _clean_text(job.get(key))
        if text:
            definition[key] = text
    steps = _step_items(job.get("steps"))
    if steps:
        definition["steps"] = steps
    budget = job.get("wake_budget_per_hour")
    if budget is not None:
        definition["wake_budget_per_hour"] = int(budget)
    max_runs = job.get("max_runs")
    if max_runs is not None:
        definition["max_runs"] = int(max_runs)
    timeout = job.get("timeout_seconds")
    if timeout is not None:
        definition["timeout_seconds"] = int(timeout)
    effective = _policy.effective_policy(job)
    definition["misfire_policy"] = effective["misfire_policy"]
    if effective["max_lateness_seconds"] is not None:
        definition["max_lateness_seconds"] = int(effective["max_lateness_seconds"])
    definition["overlap_policy"] = effective["overlap_policy"]
    definition["max_jitter_seconds"] = int(effective["max_jitter_seconds"])
    if effective["resource_locks"]:
        definition["resource_locks"] = list(effective["resource_locks"])
    return definition


def build_bundle_from_job(
    job: dict[str, Any],
    *,
    template_id: str | None = None,
    exported_by: str | None = None,
) -> dict[str, Any]:
    """导出一条任务 → ``cron-template-bundle``（**纯函数**，不碰 DB、不脱敏）。

    Raises:
        TemplateError: ``template_id`` 非法 / 敏感扫描命中（`sensitive_content_detected`）。
    """
    resolved_id = template_id if template_id is not None else _default_template_id_for_job(
        str(job.get("id") or "")
    )
    norm_id = normalize_template_id(resolved_id)
    if norm_id is None:
        raise TemplateError(
            "template_id_invalid",
            f"模板 id 非法：{resolved_id!r}（需 4–64 位小写字母/数字与 . _ -，且以字母或数字开头）",
        )
    definition = build_definition_from_job(job)
    scan = scan_sensitive(definition)
    if scan["errors"]:
        raise TemplateError(
            scan["errors"][0]["code"],
            "导出被拒：模板内容命中疑似凭据（不提供覆盖开关；请先移除凭据再导出）",
            errors=scan["errors"],
        )
    bundle: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "exported_at": _fmt(_storage._now()),
        "templates": [
            {
                "template_id": norm_id,
                "revision": compute_revision(definition),
                "definition": definition,
            }
        ],
    }
    if exported_by:
        bundle["exported_by"] = exported_by
    return bundle


# ── 敏感扫描 ────────────────────────────────────────────────────────────


def _definition_strings(definition: dict[str, Any]) -> list[tuple[str, str]]:
    """按白名单顺序枚举定义里的字符串（`(字段路径, 值)`）—— 只给路径，不回显值。"""
    out: list[tuple[str, str]] = []
    for key in PORTABLE_FIELDS:
        if key not in definition:
            continue
        value = definition[key]
        if isinstance(value, str):
            out.append((key, value))
        elif key == "steps" and isinstance(value, list):
            for idx, step in enumerate(value):
                if not isinstance(step, dict):
                    continue
                for field in STEP_FIELDS:
                    if isinstance(step.get(field), str):
                        out.append((f"steps[{idx}].{field}", str(step[field])))
    return out


def scan_sensitive(definition: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """扫描定义里的疑似凭据与不可移植路径。

    Returns:
        ``{"errors": [...], "warnings": [...]}``；错误条目**只有字段路径**、不回显命中值。
        （命中判定复用 ``cron/redact.py`` 的同一组密钥模式；绝对路径只给 warning。）
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for path, text in _definition_strings(definition):
        if _redact.has_secret(text):
            errors.append(
                {
                    "code": "sensitive_content_detected",
                    "field": path,
                    "message": f"字段 {path} 命中疑似凭据形态（值不回显）· possible credential in {path}",
                }
            )
        elif _redact.has_home_path(text):
            warnings.append(
                {
                    "code": "non_portable_path",
                    "field": path,
                    "message": f"字段 {path} 含宿主绝对路径（仅提醒，不改写）· host absolute path in {path}",
                }
            )
    return {"errors": errors, "warnings": warnings}


# ── bundle 校验 ─────────────────────────────────────────────────────────


def _err(code: str, field: str, message: str) -> dict[str, Any]:
    return {"code": code, "field": field, "message": message}


def validate_bundle(bundle: Any) -> dict[str, Any]:
    """校验 bundle 形态 / schema 版本 / 模板 id / 修订号 / 白名单字段。

    Returns:
        ``{"ok": bool, "errors": [...], "templates": [规范化模板 dict, ...]}``；
        每个模板 ``{"template_id", "revision", "definition"}``。
    """
    errors: list[dict[str, Any]] = []
    templates: list[dict[str, Any]] = []
    if not isinstance(bundle, dict):
        errors.append(_err("bundle_invalid", "", "模板文件不是 JSON 对象 · bundle must be an object"))
        return {"ok": False, "errors": errors, "templates": []}
    if bundle.get("format") != BUNDLE_FORMAT:
        errors.append(
            _err(
                "format_unsupported",
                "format",
                f"不是 cron 模板文件 · unsupported format: {bundle.get('format')!r} "
                f"(expect {BUNDLE_FORMAT!r})",
            )
        )
    version = bundle.get("schema_version")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        errors.append(
            _err(
                "schema_unsupported",
                "schema_version",
                f"不支持的模板 schema 版本 · unsupported schema_version: {version!r} "
                f"(expect {SCHEMA_VERSION})",
            )
        )
    raw_templates = bundle.get("templates")
    if not isinstance(raw_templates, list) or not raw_templates:
        errors.append(
            _err("bundle_invalid", "templates", "模板文件不含任何模板 · templates must be a non-empty array")
        )
        return {"ok": False, "errors": errors, "templates": []}

    seen: set[tuple[str, str]] = set()
    for idx, raw in enumerate(raw_templates):
        where = f"templates[{idx}]"
        if not isinstance(raw, dict):
            errors.append(_err("bundle_invalid", where, f"{where} 不是对象 · template must be an object"))
            continue
        tid = normalize_template_id(raw.get("template_id"))
        if tid is None:
            errors.append(
                _err(
                    "template_id_invalid",
                    f"{where}.template_id",
                    f"模板 id 非法：{raw.get('template_id')!r}（4–64 位小写字母/数字与 . _ -）",
                )
            )
            continue
        revision = str(raw.get("revision") or "").strip()
        definition = raw.get("definition")
        if not isinstance(definition, dict):
            errors.append(
                _err("definition_invalid", f"{where}.definition", "definition 必须是对象 · definition must be an object")
            )
            continue
        unknown = sorted(k for k in definition if k not in PORTABLE_FIELDS)
        if unknown:
            errors.append(
                _err(
                    "non_portable_field",
                    f"{where}.definition",
                    "定义含非可移植字段 · non-portable field(s): " + ", ".join(unknown),
                )
            )
            continue
        computed = compute_revision(definition)
        if not revision:
            errors.append(
                _err(
                    "revision_mismatch",
                    f"{where}.revision",
                    f"缺少 revision（应为 {computed}）· revision is required",
                )
            )
            continue
        if revision != computed:
            errors.append(
                _err(
                    "revision_mismatch",
                    f"{where}.revision",
                    f"revision 与定义内容不一致（声明 {revision}，重算 {computed}）· revision_mismatch",
                )
            )
            continue
        key = (tid, revision)
        if key in seen:
            errors.append(
                _err(
                    "duplicate_template",
                    f"{where}.template_id",
                    f"同一模板修订重复出现：{tid}@{revision} · duplicate (template_id, revision)",
                )
            )
            continue
        seen.add(key)
        templates.append({"template_id": tid, "revision": revision, "definition": definition})
    return {"ok": not errors, "errors": errors, "templates": templates}


def _select_template(
    templates: list[dict[str, Any]], template_id: str | None
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """从 bundle 里选一条模板；多模板未指定 / 指定不存在都给稳定错误码。"""
    if template_id is not None:
        want = normalize_template_id(template_id)
        if want is None:
            return None, [
                _err("template_id_invalid", "template_id", f"模板 id 非法：{template_id!r}")
            ]
        for item in templates:
            if item["template_id"] == want:
                return item, []
        return None, [
            _err("template_not_found", "template_id", f"模板不存在：{want} · template not found")
        ]
    if len(templates) == 1:
        return templates[0], []
    return None, [
        _err(
            "template_required",
            "template_id",
            "模板文件含多条模板，需显式指定 --template-id · multiple templates: pass --template-id",
        )
    ]


# ── 预览（只读 · 零副作用）──────────────────────────────────────────────


def _resolve_steps(
    raw_steps: Any, map_assignee: dict[str, str] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """解析步骤：字段白名单 / 上限 / assignee 本地映射解析。

    Returns: ``(映射后的步骤列表, errors)``；未映射且本地无同名 profile ⇒ ``assignee_unresolved``。
    """
    errors: list[dict[str, Any]] = []
    mapping = {str(k): str(v) for k, v in (map_assignee or {}).items()}
    if raw_steps in (None, "", []):
        return [], errors
    if not isinstance(raw_steps, list):
        return [], [_err("step_invalid", "steps", "steps 必须是数组 · steps must be an array")]
    if len(raw_steps) > _orchestration.MAX_STEPS:
        errors.append(
            _err(
                "step_limit_exceeded",
                "steps",
                f"编排步骤过多（{len(raw_steps)} > 上限 {_orchestration.MAX_STEPS}）· too many steps",
            )
        )
        return [], errors
    resolved: list[dict[str, Any]] = []
    for idx, step in enumerate(raw_steps):
        where = f"steps[{idx}]"
        if not isinstance(step, dict):
            errors.append(_err("step_invalid", where, f"{where} 不是对象 · step must be an object"))
            continue
        unknown = sorted(k for k in step if k not in STEP_FIELDS)
        if unknown:
            errors.append(
                _err(
                    "step_invalid",
                    where,
                    f"{where} 含未知字段 · unknown step field(s): {', '.join(unknown)}",
                )
            )
            continue
        title = _clean_text(step.get("title"))
        assignee = _clean_text(step.get("assignee"))
        if not title:
            errors.append(_err("step_invalid", f"{where}.title", f"{where} 缺少标题 · step requires a title"))
            continue
        if not assignee:
            errors.append(
                _err("step_invalid", f"{where}.assignee", f"{where} 缺少承接者 · step requires an assignee")
            )
            continue
        local = mapping.get(assignee, assignee)
        if not _profile_exists(local):
            errors.append(
                _err(
                    "assignee_unresolved",
                    f"{where}.assignee",
                    f"{where} 的承接者无法在本地解析：{assignee}"
                    + (f" → {local}" if local != assignee else "")
                    + "（用 --map-assignee 映射到本地 profile）",
                )
            )
            continue
        item: dict[str, Any] = {"title": title, "assignee": local}
        body = _clean_text(step.get("body"))
        if body:
            item["body"] = body
        if step.get("timeout_seconds") is not None:
            try:
                seconds = int(step["timeout_seconds"])
            except (TypeError, ValueError):
                errors.append(
                    _err("step_invalid", f"{where}.timeout_seconds", f"{where} 超时非法 · timeout invalid")
                )
                continue
            if seconds <= 0:
                errors.append(
                    _err("step_invalid", f"{where}.timeout_seconds", f"{where} 超时必须为正 · timeout must be > 0")
                )
                continue
            item["timeout_seconds"] = seconds
        resolved.append(item)
    return resolved, errors


def _profile_exists(profile_id: str) -> bool:
    """本地是否存在该 profile（只看 ``profile.yaml``，读不到即不存在）。"""
    name = str(profile_id or "").strip()
    if not name or not is_valid_owner(name):
        return False
    from ..paths import get_profile_config_path

    return os.path.isfile(get_profile_config_path(name))


def _candidate_job(
    definition: dict[str, Any],
    steps: list[dict[str, Any]],
    *,
    owner: str,
    delivery_target: str,
) -> dict[str, Any]:
    """模板定义 + 本地显式选择 → ``preflight.validate_job`` 的候选（**非草稿**口径）。"""
    candidate = {k: definition[k] for k in PORTABLE_FIELDS if k in definition}
    candidate.update(
        {
            "owner": owner,
            "delivery_target": delivery_target,
            "steps": steps or None,
        }
    )
    return candidate


def preview_template(
    template: dict[str, Any],
    *,
    owner: str,
    delivery_target: str = "",
    map_assignee: dict[str, str] | None = None,
) -> dict[str, Any]:
    """对一条模板做**只读**预检（零副作用：不写库、不建任务、不弹审批）。

    Returns:
        ``{"ok", "errors", "warnings", "resolved"}``；``ok=True`` ⇔ 无阻断项。
    """
    definition = template["definition"]
    template_id = template["template_id"]
    revision = template["revision"]
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    resolved: dict[str, Any] = {
        "template_id": template_id,
        "revision": revision,
        "owner": "",
        "delivery_target": "",
        "skills": [],
        "steps": [],
        "next_runs": [],
        "effective_policy": {},
    }

    scan = scan_sensitive(definition)
    errors.extend(scan["errors"])
    warnings.extend(scan["warnings"])

    # ① 归属（显式 --owner，绝不沿用源 owner）
    owner_text = _clean_text(owner)
    owner_env = None
    if not owner_text:
        errors.append(_err("owner_missing", "owner", "必须显式指定归属 · --owner is required"))
    elif not is_valid_owner(owner_text):
        errors.append(_err("owner_invalid", "owner", f"归属名非法：{owner_text!r} · invalid owner name"))
    else:
        resolved["owner"] = owner_text
        try:
            owner_env = load_owner_environment(owner_text)
        except OwnerNotFound:
            errors.append(
                _err("owner_not_found", "owner", f"归属profile不存在 · owner profile not found: {owner_text}")
            )
        except Exception as exc:  # noqa: BLE001 - 加载失败同样是「归属不可用」
            errors.append(
                _err(
                    "owner_not_found",
                    "owner",
                    f"归属档案无法加载 · cannot load owner profile {owner_text}: {type(exc).__name__}",
                )
            )

    # ② 投递目标（必须显式给出，不默认 home）
    target = _clean_text(delivery_target)
    if not target:
        errors.append(
            _err(
                "delivery_target_required",
                "delivery_target",
                "必须显式指定投递目标（不默认 home）· --delivery-target is required",
            )
        )
    elif owner_env is not None:
        from .delivery import validate_delivery_target

        try:
            resolved["delivery_target"] = validate_delivery_target(owner_text, target)
        except CronError as exc:
            errors.append(_err("delivery_target_not_allowed", "delivery_target", str(exc)))

    # ③ 技能解析（按归属技能目录；只报名字）
    skill_names = [s.strip() for s in str(definition.get("skills") or "").split(",") if s.strip()]
    skill_dirs = list(owner_env.skill_dirs) if owner_env is not None else []
    for name in skill_names:
        found = any(os.path.isfile(os.path.join(d, name, "SKILL.md")) for d in skill_dirs)
        resolved["skills"].append({"name": name, "found": found})
        if owner_env is not None and not found:
            errors.append(
                _err(
                    "skill_missing",
                    "skills",
                    f"技能不存在：{name}（归属 {owner_text} 的技能目录里找不到）· skill missing",
                )
            )

    # ④ Flow / Story 声明自洽（复用权威校验）
    participation = _clean_text(definition.get("participation") or definition.get("job_type"))
    flow = _clean_text(definition.get("flow")) or None
    flow_missing = False
    if flow:
        try:
            from ..flow.templates import resolve_flow_phases

            phases = resolve_flow_phases(flow)
        except Exception:  # noqa: BLE001 - 模板解析整体不可用 ⇒ 按缺模板处理
            phases = []
        if not phases:
            flow_missing = True
            errors.append(
                _err("flow_missing", "flow", f"Flow 模板不存在（无阶段模板）：{flow} · flow missing")
            )
    try:
        from .issue_carrier import validate_story_declaration

        validate_story_declaration(
            participation=participation,
            flow=flow,
            story_binding=definition.get("story_binding"),
            story_window=definition.get("story_window"),
        )
    except CronError as exc:
        if not flow_missing:
            errors.append(_err("story_declaration_invalid", "flow", str(exc)))

    # ⑤ 步骤（字段白名单 / 上限 / assignee 本地解析）
    mapped_steps, step_errors = _resolve_steps(definition.get("steps"), map_assignee)
    errors.extend(step_errors)
    resolved["steps"] = mapped_steps
    if mapped_steps and not step_errors:
        try:
            _orchestration.validate_steps(mapped_steps, participation=participation)
        except CronError as exc:
            errors.append(_err("step_invalid", "steps", str(exc)))

    # ⑥ 策略字段（独立于 schedule 先校验一遍，避免坏 schedule 吞掉策略拒绝码）
    try:
        _policy.normalize_policy_fields(
            misfire_policy=definition.get("misfire_policy"),
            max_lateness_seconds=definition.get("max_lateness_seconds"),
            overlap_policy=definition.get("overlap_policy"),
            max_jitter_seconds=definition.get("max_jitter_seconds"),
            resource_locks=definition.get("resource_locks") if definition.get("resource_locks") not in (None, "", []) else None,
        )
    except _policy.PolicyError as exc:
        errors.append(
            _err("policy_invalid", _POLICY_FIELD_BY_CODE.get(exc.code, "misfire_policy"), str(exc))
        )

    # ⑦ 数值边界（max_runs / timeout 必须为正；不套 agent 工具的 max_runs 上限）
    timeout = definition.get("timeout_seconds", 600)
    try:
        timeout_int = int(timeout)
    except (TypeError, ValueError):
        timeout_int = -1
    if timeout_int <= 0:
        errors.append(
            _err("timeout_invalid", "timeout_seconds", f"单次超时非法：{timeout!r}（需为正整数）")
        )
    if "max_runs" in definition:
        raw_runs = definition.get("max_runs")
        try:
            runs_int = int(raw_runs)
        except (TypeError, ValueError):
            runs_int = -1
        if isinstance(raw_runs, bool) or runs_int < 1:
            errors.append(
                _err("max_runs_invalid", "max_runs", f"最大执行次数非法：{raw_runs!r}（需为正整数）")
            )

    # ⑧ 复用 preflight（skills / command / schedule / delivery / policy / next_runs）
    if owner_env is not None:
        from .preflight import validate_job

        candidate = _candidate_job(definition, mapped_steps, owner=owner_text, delivery_target=target)
        pf = validate_job(candidate, caller_owner=owner_text)
        for item in pf["errors"]:
            if item.get("code") in _PF_OWN_CODES:
                continue
            errors.append(item)
        warnings.extend(pf["warnings"])
        resolved["next_runs"] = pf["resolved"].get("next_runs") or []
        resolved["effective_policy"] = pf["resolved"].get("effective_policy") or {}

    # ⑨ 脱敏（所有 message）
    for item in errors + warnings:
        item["message"] = redact_secrets(item.get("message"), 0)

    return {"ok": not errors, "errors": errors, "warnings": warnings, "resolved": resolved}


def preview_bundle(
    bundle: Any,
    *,
    owner: str,
    delivery_target: str = "",
    map_assignee: dict[str, str] | None = None,
    template_id: str | None = None,
) -> dict[str, Any]:
    """校验 bundle → 选模板 → 预览；bundle 层错误直接并入 ``errors``。"""
    checked = validate_bundle(bundle)
    base: dict[str, Any] = {
        "ok": False,
        "errors": list(checked["errors"]),
        "warnings": [],
        "template_id": "",
        "revision": "",
        "resolved": {},
    }
    if not checked["templates"]:
        return base
    selected, select_errors = _select_template(checked["templates"], template_id)
    if selected is None:
        base["errors"].extend(select_errors)
        return base
    result = preview_template(
        selected, owner=owner, delivery_target=delivery_target, map_assignee=map_assignee
    )
    base.update(
        {
            "ok": bool(result["ok"]) and not base["errors"],
            "errors": base["errors"] + result["errors"],
            "warnings": base["warnings"] + result["warnings"],
            "template_id": selected["template_id"],
            "revision": selected["revision"],
            "resolved": result["resolved"],
        }
    )
    return base


# ── 分发（只写提案，不碰 cron_jobs）───────────────────────────────────────


def batch_id_for_templates(templates: list[dict[str, Any]]) -> str:
    """缺省批次号：``batch-<sha256(canonical templates)[:12]>``（同一 bundle 重发幂等）。"""
    ordered = sorted(templates, key=lambda t: (t["template_id"], t["revision"]))
    payload = [{"template_id": t["template_id"], "revision": t["revision"]} for t in ordered]
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return f"batch-{digest[:12]}"


def distribute_bundle(
    bundle: Any,
    recipients: list[str],
    *,
    batch_id: str | None = None,
    note: str | None = None,
    proposed_by: str = "cli:unknown",
    template_id: str | None = None,
) -> dict[str, Any]:
    """把 bundle 以**提案**形式写给一组接收归属（幂等；**不建任务、不触发调度**）。

    Raises:
        TemplateError: bundle 非法 / 敏感命中 / 接收方非法 —— 全部在写库之前拦下。
    """
    checked = validate_bundle(bundle)
    if not checked["ok"]:
        raise TemplateError(
            checked["errors"][0]["code"], "模板文件校验失败", errors=checked["errors"]
        )
    if template_id is None:
        # 未指定模板 ⇒ 分发 bundle 内全部模板（批量分发）；指定了才单选一条。
        templates = list(checked["templates"])
    else:
        selected, select_errors = _select_template(checked["templates"], template_id)
        if selected is None:
            raise TemplateError(select_errors[0]["code"], "无法选择模板", errors=select_errors)
        templates = [selected]

    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for item in templates:
        scan = scan_sensitive(item["definition"])
        errors.extend(scan["errors"])
        warnings.extend(scan["warnings"])
    if errors:
        raise TemplateError(errors[0]["code"], "模板内容命中疑似凭据，拒绝分发", errors=errors)

    owner_names: list[str] = []
    seen: set[str] = set()
    bad: list[dict[str, Any]] = []
    for raw in recipients or []:
        name = _clean_text(raw)
        if not is_valid_owner(name):
            bad.append(_err("owner_invalid", "to", f"接收归属名非法：{raw!r} · invalid owner name"))
            continue
        if name in seen:
            continue
        seen.add(name)
        owner_names.append(name)
    if bad:
        raise TemplateError(bad[0]["code"], "接收方名单非法", errors=bad)
    if not owner_names:
        raise TemplateError("owner_missing", "至少需要一个接收归属 · --to is required")

    bid = _clean_text(batch_id) or batch_id_for_templates(templates)
    _storage.ensure_schema()
    created = 0
    existing = 0
    now_str = _fmt(_storage._now())
    with _storage._tx() as conn:
        for recipient in owner_names:
            for item in templates:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO cron_template_proposals
                       (batch_id, template_id, revision, definition_json, recipient_owner,
                        status, proposed_by, proposed_at, note)
                       VALUES (?, ?, ?, ?, ?, 'proposed', ?, ?, ?)""",
                    (
                        bid,
                        item["template_id"],
                        item["revision"],
                        canonical_json(item["definition"]),
                        recipient,
                        proposed_by,
                        now_str,
                        note,
                    ),
                )
                if cur.rowcount:
                    created += 1
                else:
                    existing += 1
    return {
        "ok": True,
        "batch_id": bid,
        "created": created,
        "existing": existing,
        "recipients": owner_names,
        "templates": [
            {"template_id": t["template_id"], "revision": t["revision"]} for t in templates
        ],
        "warnings": warnings,
    }


def list_proposals(
    owner: str, *, status: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """列出某归属的提案（只读）。"""
    _storage.ensure_schema()
    sql = "SELECT * FROM cron_template_proposals WHERE recipient_owner = ?"
    params: list[Any] = [_clean_text(owner)]
    if status:
        sql += " AND status = ?"
        params.append(_clean_text(status))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    with _storage._tx() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]


def get_proposal(proposal_id: int) -> dict[str, Any] | None:
    """读一条提案（不存在 → None）。"""
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute(
            "SELECT * FROM cron_template_proposals WHERE id = ?", (int(proposal_id),)
        ).fetchone()
    return dict(row) if row else None


def _proposal_bundle(row: dict[str, Any]) -> dict[str, Any]:
    """把一条提案行还原成单模板 bundle（走同一套校验 / 预览 / 接管路径）。"""
    try:
        definition = json.loads(row.get("definition_json") or "{}")
    except (TypeError, ValueError):
        definition = {}
    return {
        "format": BUNDLE_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "templates": [
            {
                "template_id": row.get("template_id"),
                "revision": row.get("revision"),
                "definition": definition,
            }
        ],
    }


def preview_proposal(
    proposal_id: int,
    *,
    owner: str,
    delivery_target: str = "",
    map_assignee: dict[str, str] | None = None,
) -> dict[str, Any]:
    """对一条提案做只读预览（提案不存在 ⇒ ``proposal_not_found``）。"""
    row = get_proposal(proposal_id)
    if row is None:
        return {
            "ok": False,
            "errors": [_err("proposal_not_found", "proposal", f"提案不存在：{proposal_id}")],
            "warnings": [],
            "template_id": "",
            "revision": "",
            "resolved": {},
        }
    return preview_bundle(
        _proposal_bundle(row),
        owner=owner,
        delivery_target=delivery_target,
        map_assignee=map_assignee,
    )


# ── 接管（adopt · 人类 CLI 专用）────────────────────────────────────────


def _fmt(ts: datetime) -> str:
    return ts.strftime(_TS_FMT)


def _application_rows(template_id: str, owner: str) -> list[dict[str, Any]]:
    _storage.ensure_schema()
    with _storage._tx() as conn:
        rows = conn.execute(
            "SELECT * FROM cron_template_applications WHERE template_id = ? AND owner = ? ORDER BY id",
            (template_id, owner),
        ).fetchall()
    return [dict(r) for r in rows]


def _application_by_job(job_id: str) -> dict[str, Any] | None:
    if not job_id:
        return None
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute(
            "SELECT * FROM cron_template_applications WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
    return dict(row) if row else None


def _insert_pending_application(
    *, template_id: str, revision: str, owner: str, job_id: str, applied_by: str,
    source_batch_id: str | None, existing_id: int | None,
) -> int:
    """占唯一键：新记录 INSERT；同修订的孤儿 / 旧记录原位 UPDATE 回 ``pending``。"""
    now_str = _fmt(_storage._now())
    with _storage._tx() as conn:
        if existing_id is not None:
            conn.execute(
                """UPDATE cron_template_applications
                   SET job_id = ?, status = 'pending', applied_by = ?, applied_at = ?,
                       source_batch_id = COALESCE(?, source_batch_id)
                   WHERE id = ?""",
                (job_id, applied_by, now_str, source_batch_id, int(existing_id)),
            )
            return int(existing_id)
        cur = conn.execute(
            """INSERT INTO cron_template_applications
               (template_id, revision, owner, job_id, status, applied_by, applied_at, source_batch_id)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)""",
            (template_id, revision, owner, job_id, applied_by, now_str, source_batch_id),
        )
        return int(cur.lastrowid or 0)


def _delete_application(row_id: int) -> None:
    with _storage._tx() as conn:
        conn.execute("DELETE FROM cron_template_applications WHERE id = ?", (int(row_id),))


def _set_application_status(row_id: int, status: str) -> None:
    with _storage._tx() as conn:
        conn.execute(
            "UPDATE cron_template_applications SET status = ?, applied_at = ? WHERE id = ?",
            (status, _fmt(_storage._now()), int(row_id)),
        )


def _build_create_kwargs(
    definition: dict[str, Any],
    steps: list[dict[str, Any]],
    *,
    owner: str,
    delivery_target: str,
    applied_by: str,
) -> dict[str, Any]:
    """模板定义 + 本地显式映射 → ``scheduler.create_job`` 的关键字参数。"""
    return {
        "name": definition.get("name", ""),
        "schedule": definition.get("schedule", ""),
        "job_type": definition.get("job_type", ""),
        "owner": owner,
        "created_by": applied_by,
        "participation": definition.get("participation"),
        "agent_segment": definition.get("agent_segment"),
        "handoff_format": definition.get("handoff_format"),
        "delivery_target": delivery_target,
        "reaction": definition.get("reaction") or "on_failure",
        "wake_budget_per_hour": definition.get("wake_budget_per_hour"),
        "command": definition.get("command"),
        "prompt": definition.get("prompt"),
        "skills": definition.get("skills"),
        "flow": definition.get("flow"),
        "story_binding": definition.get("story_binding"),
        "story_window": definition.get("story_window"),
        "steps": steps or None,
        "max_runs": definition.get("max_runs"),
        "timeout_seconds": definition.get("timeout_seconds", 600),
        "misfire_policy": definition.get("misfire_policy"),
        "max_lateness_seconds": definition.get("max_lateness_seconds"),
        "overlap_policy": definition.get("overlap_policy"),
        "max_jitter_seconds": definition.get("max_jitter_seconds"),
        "resource_locks": definition.get("resource_locks"),
    }


def adopt_bundle(
    bundle: Any,
    *,
    owner: str,
    delivery_target: str,
    map_assignee: dict[str, str] | None = None,
    recreate: bool = False,
    applied_by: str = "cli:unknown",
    template_id: str | None = None,
    proposal_id: int | None = None,
    source_batch_id: str | None = None,
) -> dict[str, Any]:
    """显式接管一条模板（**人类 CLI 专用**）。

    流程：重跑预览（不信任上次预览）→ 幂等 / 冲突判定 → pending 占位 →
    ``create_job(job_id=…)``（既有归属 / 投递 / 策略门禁）→ application ``active`` +
    审计 ``field=template``；创建失败删除 pending 行。**不直写 ``cron_jobs``**。

    Returns:
        ``{"status": "adopted"|"already_adopted"|"orphaned_application"|
        "revision_conflict"|"rejected", "job_id", "template_id", "revision",
        "errors", "warnings", "resolved"}``
    """
    preview = preview_bundle(
        bundle,
        owner=owner,
        delivery_target=delivery_target,
        map_assignee=map_assignee,
        template_id=template_id,
    )
    out: dict[str, Any] = {
        "status": "rejected",
        "job_id": "",
        "template_id": preview.get("template_id") or "",
        "revision": preview.get("revision") or "",
        "errors": preview["errors"],
        "warnings": preview["warnings"],
        "resolved": preview.get("resolved") or {},
    }
    if not preview["ok"]:
        return out

    checked = validate_bundle(bundle)
    selected, select_errors = _select_template(checked["templates"], template_id)
    if selected is None:
        out["errors"] = select_errors
        return out
    definition = selected["definition"]
    tid = selected["template_id"]
    rev = selected["revision"]
    steps = list(out["resolved"].get("steps") or [])

    _storage.ensure_schema()
    rows = _application_rows(tid, owner)
    same = next((r for r in rows if r["revision"] == rev), None)
    others = [r for r in rows if r["revision"] != rev]

    from . import scheduler as _scheduler

    if same is not None:
        job = _scheduler.get_job(same["job_id"]) if same.get("job_id") else None
        if job is not None and same.get("status") in ("active", "pending", "orphaned"):
            if same["status"] != "active":  # 记录与任务实际状态不一致 ⇒ 自愈为 active
                _set_application_status(int(same["id"]), "active")
            out.update({"status": "already_adopted", "job_id": job["id"], "errors": []})
            return out
        if job is None and same.get("status") in ("active", "pending", "orphaned"):
            if not recreate:
                if same["status"] != "orphaned":
                    _set_application_status(int(same["id"]), "orphaned")
                out.update(
                    {
                        "status": "orphaned_application",
                        "job_id": str(same.get("job_id") or ""),
                        "errors": [
                            _err(
                                "orphaned_application",
                                "job_id",
                                f"接管记录存在但任务已不存在（{same.get('job_id')}）："
                                "加 --recreate 才用同一修订重建",
                            )
                        ],
                    }
                )
                return out

    # 同 template_id 的其他修订：旧任务仍 active ⇒ 冲突（不自动覆盖）
    supersedable: list[dict[str, Any]] = []
    for row in others:
        if row.get("status") not in ("active", "pending"):
            continue
        old_job = _scheduler.get_job(row["job_id"]) if row.get("job_id") else None
        if old_job is not None and str(old_job.get("status")) == "active":
            out.update(
                {
                    "status": "revision_conflict",
                    "job_id": str(row.get("job_id") or ""),
                    "errors": [
                        _err(
                            "revision_conflict",
                            "template_id",
                            f"同一模板的旧修订仍在使用：{tid}@{row['revision']} "
                            f"(job {row.get('job_id')}) —— 先停用 / 删除旧任务再接管新修订",
                        )
                    ],
                    "conflicting_revision": row["revision"],
                    "conflicting_job_id": row.get("job_id"),
                }
            )
            return out
        supersedable.append(row)

    reuse_id = int(same["id"]) if same is not None else None
    if recreate and same is not None and same.get("job_id"):
        job_id = str(same["job_id"])
    else:
        job_id = f"job-{uuid.uuid4().hex[:8]}"

    try:
        row_id = _insert_pending_application(
            template_id=tid,
            revision=rev,
            owner=owner,
            job_id=job_id,
            applied_by=applied_by,
            source_batch_id=source_batch_id,
            existing_id=reuse_id,
        )
    except Exception as exc:  # noqa: BLE001 - 唯一键冲突等：不静默
        out["errors"] = [_err("application_reserve_failed", "application", str(exc))]
        return out

    kwargs = _build_create_kwargs(
        definition, steps, owner=owner, delivery_target=delivery_target, applied_by=applied_by
    )
    try:
        job = _scheduler.create_job(job_id=job_id, **kwargs)
    except Exception as exc:  # noqa: BLE001 - CronError 及其它：删掉 pending 占位
        _delete_application(row_id)
        out["errors"] = [_err("create_failed", "", str(exc))]
        return out

    _set_application_status(row_id, "active")
    for row in supersedable:
        _set_application_status(int(row["id"]), "superseded")
    if proposal_id is not None:
        resolved_at = _fmt(_storage._now())
        with _storage._tx() as conn:
            conn.execute(
                """UPDATE cron_template_proposals
                   SET status = 'adopted', resolved_at = ?, resolved_job_id = ?
                   WHERE id = ? AND status = 'proposed'""",
                (resolved_at, job_id, int(proposal_id)),
            )
    _storage.record_job_audit(
        job_id,
        changed_by=applied_by,
        field="template",
        new_value=f"{tid}@{rev}",
        reason="adopted via cli",
    )
    out.update({"status": "adopted", "job_id": job_id, "job": job, "errors": []})
    return out


def adopt_proposal(
    proposal_id: int,
    *,
    owner: str,
    delivery_target: str,
    map_assignee: dict[str, str] | None = None,
    recreate: bool = False,
    applied_by: str = "cli:unknown",
) -> dict[str, Any]:
    """从一条提案接管（经同一套预览 / 冲突 / 审计路径）。"""
    row = get_proposal(proposal_id)
    if row is None:
        return {
            "status": "rejected",
            "job_id": "",
            "template_id": "",
            "revision": "",
            "errors": [_err("proposal_not_found", "proposal", f"提案不存在：{proposal_id}")],
            "warnings": [],
            "resolved": {},
        }
    return adopt_bundle(
        _proposal_bundle(row),
        owner=owner,
        delivery_target=delivery_target,
        map_assignee=map_assignee,
        recreate=recreate,
        applied_by=applied_by,
        proposal_id=int(proposal_id),
        source_batch_id=row.get("batch_id"),
    )


__all__ = [
    "APPLICATION_STATUSES",
    "BUNDLE_FORMAT",
    "NON_PORTABLE_FIELDS",
    "PORTABLE_FIELDS",
    "PROPOSAL_STATUSES",
    "REVISION_LEN",
    "SCHEMA_VERSION",
    "TEMPLATE_ID_RE",
    "TemplateError",
    "adopt_bundle",
    "adopt_proposal",
    "batch_id_for_templates",
    "build_bundle_from_job",
    "build_definition_from_job",
    "canonical_json",
    "compute_revision",
    "distribute_bundle",
    "get_proposal",
    "list_proposals",
    "normalize_template_id",
    "preview_bundle",
    "preview_proposal",
    "preview_template",
    "scan_sensitive",
    "validate_bundle",
]
