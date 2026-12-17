"""子智能体分支 · 环境配方与指纹（0.3.0 · S2b3）。

Design: docs/design/agent-branches.md §11
Contract: docs/contracts/api-v1.yaml（``POST /v1/agent-branches`` 的
``env_recipe_ref`` / ``/v1/agent-branches/{branchId}/env:verify`` /
``env:cleanup`` / ``AgentBranch.env_state``）

职责边界（S2b3）：

- **env_recipe 目录（服务端可读）**：由项目配置声明 —— 服务端 JSON 文件
  （``SHEPHERD_ENV_RECIPES_PATH``，缺省 ``$SHEPHERD_HOME/env-recipes.json``）：
  ``{"projects": {"<project_id>": {"recipes": {"<ref>": {...}}}}}``。API 只接
  ``env_recipe_ref``；**不接受**任何命令字符串。未知 ref / 非法结构一律 fail
  closed（``env_recipe_not_found`` / ``env_recipe_invalid``）。
- **recipe 形状（版本化 JSON）**：``version``（只支持 1）、``prepare`` /
  ``verify`` / ``cleanup`` 均为 **argv 字符串数组**（子进程 ``shell=False``，
  永不经 shell 拼接）、``timeout_seconds``（正数，上限 600）、
  ``env_allowlist``（要传给子进程并参与指纹「是否存在」判定的变量名）。
  未知字段 / 非数组 / 敏感变量名 ⇒ ``env_recipe_invalid``。
- **执行**：``cwd`` 固定为该分支的 worktree；子进程环境只传 ``PATH`` +
  ``HOME`` + 声明项（allowlist 里在父进程存在的那些）—— 密钥既不进子进程
  也不进日志 / 指纹；输出只保留截断后摘要（最多 8 KiB，内存有界）。
  ``prepare`` / ``verify`` 非零或超时 ⇒ ``env_state=failed``；``cleanup``
  失败同样记录但**绝不删除 worktree**。
- **fingerprint**：规范 JSON 摘要（键排序、紧凑分隔），含 ``base_commit`` /
  ``snapshot_commit`` / worktree ``head_commit``、``recipe_ref`` /
  ``recipe_version``、平台、运行时版本（python / node）、依赖 lockfile 摘要
  （存在才算）、声明环境变量「是否存在」（**只存 bool，不存值**）。分支创建
  时写入并只读；不含密钥值、不含完整环境。任何一项变化（改 lockfile / 提交 /
  换 recipe 版本 / 运行时变更）⇒ 重算不一致 ⇒ ``env_drift``。
- **状态机**：``baseline``（无 recipe，可 claim）/ ``pending``（有 recipe 未
  verify，不可 claim）/ ``verified``（可 claim）/ ``failed``（prepare 或
  verify 失败，不可 claim）/ ``drift``（重算指纹不一致，不可 claim）。
- **校验点**：claim / resume 前重算指纹；不一致标 ``drift`` 并拒绝（
  ``env_drift``）；``env_state`` 非 ``verified`` / ``baseline`` 拒绝。
- **re-baseline（0.3.0 · F1 · #208）**：分支提交推进了 worktree ``head_commit`` 后，
  显式重算指纹把基线推进到当前 head —— 有 recipe 先跑 ``prepare`` → ``verify``，
  成功才写 ``env_fingerprint`` / ``env_state``（``verified`` 或 ``baseline``）/
  ``env_verified_at_ms`` 并追加 ``branch.env_rebaselined`` 事件；失败 **fail
  closed**（不写回、不降级为 baseline）。``env:verify`` 仍是只校验不推进；
  ``/rework`` 会在创建新 run 前自动执行同一 rebaseline（失败 409 ``env_drift``
  且不创建 run）。

不做：handoff / 验收证据（S2d）、merge / rebase / discard 清理 worktree（S2e）。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd import paths
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace

# ── 稳定错误码（与 flow/commands.py / api/errors.py 同一字面量）──────────────

CODE_ENV_RECIPE_NOT_FOUND = "env_recipe_not_found"
CODE_ENV_RECIPE_INVALID = "env_recipe_invalid"
CODE_ENV_NOT_VERIFIED = "env_not_verified"
CODE_ENV_FAILED = "env_failed"
CODE_ENV_DRIFT = "env_drift"
CODE_ENV_FINGERPRINT_FAILED = "env_fingerprint_failed"
CODE_ENV_REBASELINE_NOT_ALLOWED = "env_rebaseline_not_allowed"
CODE_ENV_REBASELINE_NOT_APPLICABLE = "env_rebaseline_not_applicable"
CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"
CODE_AGENT_RUN_NOT_FOUND = "agent_run_not_found"
CODE_VERSION_CONFLICT = "version_conflict"

#: 0.3.0 · F1 · rebaseline 事件（``agent_events``，挂 branch 当前 / 最新 run）。
EVENT_BRANCH_ENV_REBASELINED = "branch.env_rebaselined"
#: 允许 rebaseline 的分支状态：非终态且「需要返工」（由 rework 推进，或显式修复）。
REBASELINE_ALLOWED_STATES: tuple[str, ...] = ("changes_requested", "conflicted")
#: 授权控制器允许的权限字面量（复用 discard/merge 的 grant 约定 + rebaseline 自身）。
_REBASELINE_SCOPE_NAMES = frozenset(
    {
        "rebaseline",
        "merge",
        "discard",
        "*",
        "agent_branch.rebaseline",
        "agent_branch:rebaseline",
        "agent_branch.env",
        "agent_branch:env",
        "agent_branch.merge",
        "agent_branch:merge",
    }
)
#: 控制器角色（被 grant 授权时可 rebaseline）。
_REBASELINE_CONTROLLER_ROLES = frozenset({"merger", "controller"})

# ── 状态（与 045 / 044 DDL 的 CHECK 同真源；改一处要改两处）──────────────────

ENV_STATE_BASELINE = "baseline"
ENV_STATE_PENDING = "pending"
ENV_STATE_VERIFIED = "verified"
ENV_STATE_FAILED = "failed"
ENV_STATE_DRIFT = "drift"
ENV_STATES: tuple[str, ...] = store.ENV_STATES
#: 允许 claim / resume 的环境状态（``pending`` / ``failed`` / ``drift`` 一律拒绝）。
CLAIMABLE_ENV_STATES: frozenset[str] = frozenset({ENV_STATE_BASELINE, ENV_STATE_VERIFIED})

# ── 策略常量 ──────────────────────────────────────────────────────────────

#: recipe 只支持的结构版本（版本化 JSON；其它值 fail closed）。
RECIPE_SCHEMA_VERSION = 1
#: 指纹 schema 版本（写进指纹 payload；改结构要升版本）。
FINGERPRINT_SCHEMA_VERSION = 1
#: recipe 目录环境变量（覆盖缺省 ``$SHEPHERD_HOME/env-recipes.json``）。
ENV_RECIPES_ENV_VAR = "SHEPHERD_ENV_RECIPES_PATH"
ENV_RECIPES_FILENAME = "env-recipes.json"
#: 单个步骤的缺省超时 / 上限（秒）。
DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_TIMEOUT_SECONDS = 600.0
#: 子进程输出摘要上限（字节；超出截断，只保留摘要，不在内存里堆全量输出）。
OUTPUT_CAP_BYTES = 8 * 1024
#: 运行时版本探测超时（秒）。
RUNTIME_PROBE_TIMEOUT_SECONDS = 5.0
#: 依赖 lockfile 候选（worktree 根下存在才计入指纹）。
LOCKFILE_NAMES: tuple[str, ...] = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
    "composer.lock",
)
#: recipe 根允许出现的键（未知键 fail closed，避免拼错静默失效）。
RECIPE_KEYS: frozenset[str] = frozenset(
    {"version", "prepare", "verify", "cleanup", "timeout_seconds", "env_allowlist"}
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: 敏感环境变量名（禁止进 allowlist —— 宁可 fail closed 也不把密钥递给子进程）。
_SECRET_ENV_RE = re.compile(
    r"(SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|API_KEY|_KEY$)", re.IGNORECASE
)
_BLOCKED_ENV_PREFIXES: tuple[str, ...] = ("SHEPHERD_", "LARK_", "FEISHU_")
#: 步骤执行顺序（cleanup 只单独执行）。
PREPARE_VERIFY_STEPS: tuple[str, ...] = ("prepare", "verify")
CLEANUP_STEP: str = "cleanup"


@dataclass(frozen=True)
class EnvError(ValueError):
    """env 判定失败（``code`` 稳定；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _fail(code: str, message: str = "", **details: Any) -> NoReturn:
    raise EnvError(code, message or code, dict(details))


# ═══════════════════════════════════════════════════════════════════════
# env_recipe：目录加载 / 结构校验 / 解析
# ═══════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class EnvRecipe:
    """服务端声明的环境配方（全部 argv 数组，永不经 shell）。"""

    ref: str
    version: int
    prepare: tuple[str, ...]
    verify: tuple[str, ...]
    cleanup: tuple[str, ...]
    timeout_seconds: float
    env_allowlist: tuple[str, ...]

    def argv_for(self, step: str) -> tuple[str, ...]:
        if step == "prepare":
            return self.prepare
        if step == "verify":
            return self.verify
        if step == "cleanup":
            return self.cleanup
        _fail(CODE_ENV_RECIPE_INVALID, f"未知 recipe 步骤: {step}", step=step)


def default_recipes_path() -> str:
    """recipe 目录缺省路径（``SHEPHERD_ENV_RECIPES_PATH`` > ``$SHEPHERD_HOME``）。"""
    override = os.environ.get(ENV_RECIPES_ENV_VAR, "").strip()
    if override:
        return override
    return os.path.join(paths.get_shepherd_home(), ENV_RECIPES_FILENAME)


def _parse_argv(ref: str, name: str, raw: Any, *, allow_empty: bool = False) -> tuple[str, ...]:
    """校验 argv 数组：字符串数组、无 NUL、argv[0] 非空（``allow_empty`` 允许空表）。"""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"recipe.{name} 必须是 argv 字符串数组（禁止单个命令字符串）",
            recipe_ref=ref,
            field=name,
        )
    items: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str):
            _fail(
                CODE_ENV_RECIPE_INVALID,
                f"recipe.{name} 的第 {index} 项不是字符串",
                recipe_ref=ref,
                field=name,
                index=index,
            )
        if "\x00" in item:
            _fail(
                CODE_ENV_RECIPE_INVALID,
                f"recipe.{name} 含 NUL 字节",
                recipe_ref=ref,
                field=name,
                index=index,
            )
        items.append(item)
    if allow_empty and not items:
        return ()
    if not items or not items[0].strip():
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"recipe.{name} 不能为空（argv[0] 必须是非空程序名）",
            recipe_ref=ref,
            field=name,
        )
    return tuple(items)


def _parse_env_allowlist(ref: str, raw: Any) -> tuple[str, ...]:
    """声明变量名白名单：只允许普通变量名，禁止敏感 / 框架内部前缀。"""
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        _fail(
            CODE_ENV_RECIPE_INVALID,
            "recipe.env_allowlist 必须是字符串数组",
            recipe_ref=ref,
            field="env_allowlist",
        )
    names: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not _ENV_NAME_RE.match(item):
            _fail(
                CODE_ENV_RECIPE_INVALID,
                "recipe.env_allowlist 含非法变量名",
                recipe_ref=ref,
                field="env_allowlist",
            )
        if item.startswith(_BLOCKED_ENV_PREFIXES) or _SECRET_ENV_RE.search(item):
            _fail(
                CODE_ENV_RECIPE_INVALID,
                "recipe.env_allowlist 不得声明密钥 / 框架凭据类变量",
                recipe_ref=ref,
                field="env_allowlist",
                name=item,
            )
        names.add(item)
    return tuple(sorted(names))


def _parse_timeout(ref: str, raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _fail(
            CODE_ENV_RECIPE_INVALID,
            "recipe.timeout_seconds 必须是正数",
            recipe_ref=ref,
            field="timeout_seconds",
        )
    value = float(raw)
    if not (0 < value <= MAX_TIMEOUT_SECONDS):
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"recipe.timeout_seconds 必须在 (0, {MAX_TIMEOUT_SECONDS:g}] 秒内",
            recipe_ref=ref,
            field="timeout_seconds",
        )
    return value


def parse_recipe(ref: str, raw: Any) -> EnvRecipe:
    """解析并校验单个 recipe（非法结构一律 fail closed）。"""
    if not isinstance(raw, Mapping):
        _fail(CODE_ENV_RECIPE_INVALID, "recipe 必须是 JSON 对象", recipe_ref=ref)
    unknown = sorted({str(key) for key in raw} - RECIPE_KEYS)
    if unknown:
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"recipe 含未知字段: {unknown[0]}",
            recipe_ref=ref,
            field=unknown[0],
        )
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != RECIPE_SCHEMA_VERSION:
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"recipe.version 必须是受支持的整数版本（{RECIPE_SCHEMA_VERSION}）",
            recipe_ref=ref,
            field="version",
        )
    prepare = _parse_argv(ref, "prepare", raw.get("prepare"))
    verify = _parse_argv(ref, "verify", raw.get("verify"))
    cleanup = _parse_argv(ref, "cleanup", raw.get("cleanup", []), allow_empty=True)
    timeout = _parse_timeout(ref, raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
    allowlist = _parse_env_allowlist(ref, raw.get("env_allowlist"))
    return EnvRecipe(
        ref=str(ref),
        version=int(version),
        prepare=prepare,
        verify=verify,
        cleanup=cleanup,
        timeout_seconds=timeout,
        env_allowlist=allowlist,
    )


def load_recipe_catalog(recipes_path: str | None = None) -> dict[str, dict[str, EnvRecipe]]:
    """读服务端 recipe 目录：``{project_id: {ref: EnvRecipe}}``。

    文件不存在 ⇒ 空目录（「没声明任何 recipe」）；文件存在但无法解析 / 任一条
    recipe 非法 ⇒ fail closed（``env_recipe_invalid``，不静默跳过坏配置）。
    """
    path = str(recipes_path or default_recipes_path())
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as exc:
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"env recipe 配置无法解析: {type(exc).__name__}",
            recipes_path=path,
        )
    if not isinstance(document, Mapping):
        _fail(CODE_ENV_RECIPE_INVALID, "env recipe 配置顶层必须是对象", recipes_path=path)
    unknown_top = sorted({str(key) for key in document} - {"projects"})
    if unknown_top:
        _fail(
            CODE_ENV_RECIPE_INVALID,
            f"env recipe 配置含未知顶层字段: {unknown_top[0]}",
            recipes_path=path,
            field=unknown_top[0],
        )
    projects_raw = document.get("projects", {})
    if projects_raw is None:
        projects_raw = {}
    if not isinstance(projects_raw, Mapping):
        _fail(CODE_ENV_RECIPE_INVALID, "env recipe 配置的 projects 必须是对象", recipes_path=path)
    out: dict[str, dict[str, EnvRecipe]] = {}
    for project_id, project_conf in projects_raw.items():
        pid = str(project_id or "").strip()
        if not pid or not isinstance(project_conf, Mapping):
            _fail(CODE_ENV_RECIPE_INVALID, "env recipe 配置的项目条目非法", project_id=pid)
        unknown_project = sorted({str(key) for key in project_conf} - {"recipes"})
        if unknown_project:
            _fail(
                CODE_ENV_RECIPE_INVALID,
                f"项目 recipe 配置含未知字段: {unknown_project[0]}",
                project_id=pid,
                field=unknown_project[0],
            )
        recipes_raw = project_conf.get("recipes", {})
        if recipes_raw is None:
            recipes_raw = {}
        if not isinstance(recipes_raw, Mapping):
            _fail(
                CODE_ENV_RECIPE_INVALID,
                "项目 recipe 配置的 recipes 必须是对象",
                project_id=pid,
            )
        bucket: dict[str, EnvRecipe] = {}
        for ref, raw_recipe in recipes_raw.items():
            ref_s = str(ref or "").strip()
            if not ref_s or len(ref_s) > 128:
                _fail(
                    CODE_ENV_RECIPE_INVALID,
                    "recipe ref 必须是非空字符串（≤128 字符）",
                    project_id=pid,
                )
            bucket[ref_s] = parse_recipe(ref_s, raw_recipe)
        out[pid] = bucket
    return out


def resolve_recipe(
    project_id: Any, ref: Any, *, recipes_path: str | None = None
) -> EnvRecipe | None:
    """按 ``(project_id, ref)`` 取 recipe；空 ref ⇒ ``None``（无 recipe 分支）。

    未知 ref / 非本项目声明 ⇒ ``env_recipe_not_found``（fail closed）。
    """
    ref_s = "" if ref is None else str(ref).strip()
    if not ref_s:
        return None
    if len(ref_s) > 128 or "\x00" in ref_s:
        _fail(CODE_ENV_RECIPE_NOT_FOUND, "未知 env_recipe_ref", recipe_ref=ref_s[:128])
    pid = str(project_id or "").strip()
    catalog = load_recipe_catalog(recipes_path)
    recipe = (catalog.get(pid) or {}).get(ref_s)
    if recipe is None:
        _fail(
            CODE_ENV_RECIPE_NOT_FOUND,
            f"未知 env_recipe_ref: {ref_s}",
            recipe_ref=ref_s,
            project_id=pid,
        )
    return recipe


def branch_recipe(
    branch: Mapping[str, Any], *, recipes_path: str | None = None
) -> tuple[EnvRecipe | None, EnvError | None]:
    """分支冻结的 ``env_recipe_ref`` → recipe；解析问题（未知 ref / 坏配置）返回
    错误而不是抛 —— 调用方按 ``env_drift`` fail closed 处理。
    """
    ref = str(branch.get("env_recipe_ref") or "").strip()
    if not ref:
        return None, None
    try:
        return resolve_recipe(branch.get("project_id"), ref, recipes_path=recipes_path), None
    except EnvError as exc:
        return None, exc


# ═══════════════════════════════════════════════════════════════════════
# 子进程执行：环境白名单 / argv（shell=False）/ 输出截断 / 超时
# ═══════════════════════════════════════════════════════════════════════


def _safe_env_name(name: str) -> bool:
    """allowlist 变量名二次防线（直接构造 EnvRecipe 也挡得住敏感变量）。"""
    return (
        bool(_ENV_NAME_RE.match(name))
        and not name.startswith(_BLOCKED_ENV_PREFIXES)
        and not _SECRET_ENV_RE.search(name)
    )


def build_child_env(
    allowlist: Iterable[str], *, parent: Mapping[str, str] | None = None
) -> dict[str, str]:
    """子进程环境：只传 ``PATH`` / ``HOME`` + 声明项（父进程存在才传值）。

    未声明的一律不传（密钥 / 框架凭据不会漏到子进程）。
    """
    source: Mapping[str, str] = os.environ if parent is None else parent
    env: dict[str, str] = {}
    for base in ("PATH", "HOME"):
        value = source.get(base)
        if value is not None:
            env[base] = str(value)
    for name in sorted({str(item) for item in allowlist}):
        if not _safe_env_name(name):
            continue
        value = source.get(name)
        if value is not None:
            env[name] = str(value)
    return env


def env_presence(
    allowlist: Iterable[str], *, parent: Mapping[str, str] | None = None
) -> dict[str, bool]:
    """声明变量「是否存在」——**只记 bool，绝不记值**。"""
    source: Mapping[str, str] = os.environ if parent is None else parent
    return {name: (name in source) for name in sorted({str(item) for item in allowlist})}


@dataclass(frozen=True)
class StepRun:
    """单步执行结果（只含状态与摘要；不保存原始输出文本）。"""

    step: str
    status: str  # ok / failed / timeout / error / skipped
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    output_bytes: int = 0
    output_truncated: bool = False
    output_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "status": self.status,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "output_bytes": self.output_bytes,
            "output_truncated": self.output_truncated,
        }


def _summarize_output(out_file: Any, err_file: Any) -> tuple[int, bool, str]:
    """读取（最多 ``OUTPUT_CAP_BYTES`` 字节的）输出摘要：字节数 / 是否截断 / sha256。"""
    digest = hashlib.sha256()
    kept = 0
    total = 0
    truncated = False
    for handle in (out_file, err_file):
        handle.seek(0, os.SEEK_END)
        size = int(handle.tell())
        total += size
        handle.seek(0)
        chunk = handle.read(OUTPUT_CAP_BYTES)
        if len(chunk) < size:
            truncated = True
        digest.update(chunk)
        kept += len(chunk)
    del kept
    return total, truncated, digest.hexdigest()


def run_step(
    step: str,
    argv: Sequence[str],
    *,
    worktree: str,
    timeout_seconds: float,
    child_env: Mapping[str, str],
) -> StepRun:
    """执行一步 argv：``shell=False``，cwd=worktree，超时即杀，输出截断摘要。"""
    started = time.monotonic()
    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        timed_out = False
        exit_code: int | None = None
        status = "ok"
        try:
            completed = subprocess.run(
                [str(item) for item in argv],
                cwd=str(worktree),
                env=dict(child_env),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=out_file,
                stderr=err_file,
                timeout=float(timeout_seconds),
                check=False,
            )
            exit_code = int(completed.returncode)
            if exit_code != 0:
                status = "failed"
        except subprocess.TimeoutExpired:
            timed_out = True
            status = "timeout"
        except (OSError, subprocess.SubprocessError):
            status = "error"
        duration_ms = int((time.monotonic() - started) * 1000)
        total_bytes, truncated, digest = _summarize_output(out_file, err_file)
    return StepRun(
        step=step,
        status=status,
        exit_code=exit_code,
        timed_out=timed_out,
        duration_ms=duration_ms,
        output_bytes=total_bytes,
        output_truncated=truncated,
        output_digest=digest,
    )


def run_recipe_steps(
    recipe: EnvRecipe,
    *,
    worktree: str,
    steps: Sequence[str] = PREPARE_VERIFY_STEPS,
    parent_env: Mapping[str, str] | None = None,
) -> tuple[list[StepRun], bool]:
    """顺序执行步骤；首个非 ok（failed / timeout / error）即停（fail closed）。"""
    child_env = build_child_env(recipe.env_allowlist, parent=parent_env)
    results: list[StepRun] = []
    ok = True
    for name in steps:
        argv = recipe.argv_for(name)
        if name == CLEANUP_STEP and not argv:
            results.append(
                StepRun(
                    step=name,
                    status="skipped",
                    exit_code=None,
                    timed_out=False,
                    duration_ms=0,
                )
            )
            continue
        outcome = run_step(
            name,
            argv,
            worktree=worktree,
            timeout_seconds=recipe.timeout_seconds,
            child_env=child_env,
        )
        results.append(outcome)
        if outcome.status != "ok":
            ok = False
            break
    return results, ok


def steps_summary(results: Sequence[StepRun]) -> str:
    """一行状态摘要（给响应 / 审计用；不含输出正文）。"""
    if not results:
        return "no steps"
    return "; ".join(
        f"{item.step}={item.status}"
        + (f"(exit={item.exit_code})" if item.exit_code not in (None, 0) else "")
        for item in results
    )


# ═══════════════════════════════════════════════════════════════════════
# fingerprint：规范 JSON 摘要（确定性 / 无密钥）
# ═══════════════════════════════════════════════════════════════════════


def canonical_json(payload: Mapping[str, Any]) -> str:
    """规范 JSON：键排序、紧凑分隔、不转义非 ASCII（同输入同字节）。"""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_lockfiles(worktree: str) -> dict[str, str]:
    """worktree 根下存在的依赖 lockfile → sha256（存在才算；不跟随符号链接）。"""
    out: dict[str, str] = {}
    for name in LOCKFILE_NAMES:
        candidate = os.path.join(worktree, name)
        if not os.path.isfile(candidate) or os.path.islink(candidate):
            continue
        try:
            out[name] = _file_digest(candidate)
        except OSError as exc:
            _fail(
                CODE_ENV_FINGERPRINT_FAILED,
                f"读取 lockfile 失败: {name}",
                lockfile=name,
                reason=type(exc).__name__,
            )
    return out


def _probe_binary_version(binary: str, flag: str) -> str:
    """探测某个运行时二进制版本（不在 ⇒ 空串）。只传 PATH/HOME，绝不传密钥。"""
    try:
        completed = subprocess.run(
            [binary, flag],
            cwd=None,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", ""),
            },
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=RUNTIME_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    text = (completed.stdout or completed.stderr or "").strip()
    return text[:64]


def detect_runtimes() -> dict[str, str]:
    """平台运行时版本（python / node）；缺哪个记空串（确定性：同机同结果）。"""
    return {
        "node": _probe_binary_version("node", "--version"),
        "python": platform.python_version(),
    }


def compute_fingerprint(
    *,
    base_commit: str,
    snapshot_commit: str,
    worktree: str,
    recipe: EnvRecipe | None = None,
    parent_env: Mapping[str, str] | None = None,
    runtime_probe: Any | None = None,
) -> dict[str, Any]:
    """按当前 worktree / recipe / 运行时算环境指纹（含 ``digest``）。

    确定性：键排序规范 JSON + sha256；同输入重复调用 digest 完全一致。
    """
    tree = str(worktree or "")
    if not tree or not os.path.isdir(tree):
        _fail(
            CODE_ENV_FINGERPRINT_FAILED,
            "分支 worktree 不存在，无法计算环境指纹",
            workspace_ref=tree,
        )
    head = workspace.current_head(tree)
    if not head:
        _fail(
            CODE_ENV_FINGERPRINT_FAILED,
            "无法读取 worktree HEAD，无法计算环境指纹",
            workspace_ref=tree,
        )
    runtimes = runtime_probe() if runtime_probe is not None else detect_runtimes()
    payload: dict[str, Any] = {
        "schema_version": FINGERPRINT_SCHEMA_VERSION,
        "base_commit": str(base_commit or ""),
        "snapshot_commit": str(snapshot_commit or ""),
        "head_commit": head,
        "recipe_ref": recipe.ref if recipe is not None else "",
        "recipe_version": int(recipe.version) if recipe is not None else 0,
        "platform": f"{sys.platform}-{platform.machine()}",
        "runtimes": {str(key): str(value) for key, value in sorted(dict(runtimes).items())},
        "lockfiles": collect_lockfiles(tree),
        "env_present": env_presence(
            recipe.env_allowlist if recipe is not None else (), parent=parent_env
        ),
    }
    digest = _sha256_hex(canonical_json(payload).encode("utf-8"))
    return {**payload, "digest": digest}


def fingerprint_digest(fingerprint: Mapping[str, Any] | None) -> str:
    """已存指纹的摘要：优先 ``digest`` 字段；缺则按 payload 现算（坏数据 ⇒ 空串）。"""
    if not isinstance(fingerprint, Mapping) or not fingerprint:
        return ""
    stored = str(fingerprint.get("digest") or "")
    if stored:
        return stored
    payload = {key: value for key, value in fingerprint.items() if key != "digest"}
    if not payload:
        return ""
    return _sha256_hex(canonical_json(payload).encode("utf-8"))


def fingerprint_matches(
    stored: Mapping[str, Any] | None, recomputed: Mapping[str, Any]
) -> bool:
    """指纹是否一致（空 / 坏存的指纹一律不算匹配 —— fail closed）。"""
    return bool(recomputed.get("digest")) and fingerprint_digest(stored) == str(
        recomputed.get("digest")
    )


# ═══════════════════════════════════════════════════════════════════════
# 生命周期：env:verify / env:cleanup / claim-resume 闸门
# ═══════════════════════════════════════════════════════════════════════


def find_visible_branch(conn: Any, branch_id: Any, viewer_uid: Any) -> dict[str, Any] | None:
    """owner 可见分支（不可见与不存在同路 ⇒ ``None``；给命令层做项目级鉴权用）。"""
    return store.get_visible_branch(conn, str(branch_id or ""), str(viewer_uid or ""))


def _visible_branch(
    conn: Any, branch_id: Any, viewer_uid: Any
) -> dict[str, Any]:
    branch = store.get_visible_branch(conn, str(branch_id or ""), str(viewer_uid or ""))
    if branch is None:
        _fail(
            CODE_AGENT_BRANCH_NOT_FOUND,
            f"branch={branch_id} 不存在或不可见",
            branch_id=str(branch_id or ""),
        )
    return branch


def _update_env(
    conn: Any,
    branch: Mapping[str, Any],
    *,
    now_ms: int,
    **fields: Any,
) -> dict[str, Any]:
    """写 env 列（CAS 基于读到的 version；冲突 ⇒ ``version_conflict``）。"""
    try:
        return store.update_branch(
            conn,
            str(branch["branch_id"]),
            expected_version=int(branch["version"]),
            now_ms=int(now_ms),
            commit=False,
            **fields,
        )
    except store.VersionConflict as exc:
        _fail(
            CODE_VERSION_CONFLICT,
            f"branch={branch['branch_id']} 已被并发修改",
            branch_id=str(branch["branch_id"]),
            reason=type(exc).__name__,
        )


def _recompute(
    branch: Mapping[str, Any], recipe: EnvRecipe | None
) -> dict[str, Any]:
    """按分支冻结的 base/snapshot + 当前 worktree 重算指纹。"""
    return compute_fingerprint(
        base_commit=str(branch.get("base_commit") or ""),
        snapshot_commit=str(branch.get("base_snapshot_commit") or ""),
        worktree=str(branch.get("workspace_ref") or ""),
        recipe=recipe,
    )


def _verify_result(
    branch_id: str,
    *,
    env_state: str,
    env_verified_at_ms: int | None,
    env_recipe_ref: str,
    fingerprint_matches_flag: bool,
    fingerprint_digest_value: str,
    steps: Sequence[StepRun] = (),
    summary: str,
) -> dict[str, Any]:
    return {
        "branch_id": branch_id,
        "env_state": env_state,
        "env_verified_at_ms": env_verified_at_ms,
        "env_recipe_ref": env_recipe_ref,
        "fingerprint_digest": fingerprint_digest_value,
        "fingerprint_matches": bool(fingerprint_matches_flag),
        "steps": [item.to_dict() for item in steps],
        "summary": summary,
    }


def verify_branch_env(
    conn: Any,
    *,
    viewer_uid: str,
    branch_id: str,
    now_ms: int,
    recipes_path: str | None = None,
    parent_env: Mapping[str, str] | None = None,
    runtime_probe: Any | None = None,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/env:verify`` 的主体。

    重算指纹（不一致 ⇒ ``drift``）；无 recipe ⇒ 确认 ``baseline``；有 recipe ⇒
    ``prepare`` → ``verify``（成功 ``verified``，非零 / 超时 ``failed``）。
    不 commit：调用方 ``flow/commands.py`` 持事务。
    """
    branch = _visible_branch(conn, branch_id, viewer_uid)
    bid = str(branch["branch_id"])
    ref = str(branch.get("env_recipe_ref") or "")
    stored = branch.get("env_fingerprint") or {}
    recipe, problem = branch_recipe(branch, recipes_path=recipes_path)

    recomputed: dict[str, Any] | None = None
    drift_reason = ""
    drift_message = ""
    if problem is not None:
        drift_reason, drift_message = "recipe_unavailable", problem.message or problem.code
    else:
        try:
            recomputed = _recompute(branch, recipe)
        except EnvError as exc:
            drift_reason, drift_message = "fingerprint_failed", exc.message or exc.code

    if drift_reason:
        updated = _update_env(
            conn,
            branch,
            now_ms=now_ms,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=None,
        )
        return _verify_result(
            bid,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=updated.get("env_verified_at_ms"),
            env_recipe_ref=ref,
            fingerprint_matches_flag=False,
            fingerprint_digest_value=fingerprint_digest(stored),
            summary=f"env drift ({drift_reason}): {drift_message}",
        )

    assert recomputed is not None
    digest = str(recomputed["digest"])
    stored_digest = fingerprint_digest(stored)

    # 老分支（045 之前创建）没有指纹：无 recipe ⇒ 回填 baseline；有 recipe ⇒ 不敢猜，drift。
    if not stored_digest:
        if recipe is None:
            updated = _update_env(
                conn,
                branch,
                now_ms=now_ms,
                env_fingerprint=recomputed,
                env_state=ENV_STATE_BASELINE,
                env_verified_at_ms=now_ms,
            )
            return _verify_result(
                bid,
                env_state=ENV_STATE_BASELINE,
                env_verified_at_ms=updated.get("env_verified_at_ms"),
                env_recipe_ref=ref,
                fingerprint_matches_flag=True,
                fingerprint_digest_value=digest,
                summary="baseline fingerprint recorded (no recipe declared)",
            )
        updated = _update_env(
            conn,
            branch,
            now_ms=now_ms,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=None,
        )
        return _verify_result(
            bid,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=updated.get("env_verified_at_ms"),
            env_recipe_ref=ref,
            fingerprint_matches_flag=False,
            fingerprint_digest_value=stored_digest,
            summary="env drift (fingerprint_missing): branch has env_recipe_ref but no baseline",
        )

    if stored_digest != digest:
        updated = _update_env(
            conn,
            branch,
            now_ms=now_ms,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=None,
        )
        return _verify_result(
            bid,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=updated.get("env_verified_at_ms"),
            env_recipe_ref=ref,
            fingerprint_matches_flag=False,
            fingerprint_digest_value=stored_digest,
            summary="env drift (fingerprint_mismatch): worktree / lockfile / recipe changed",
        )

    if recipe is None:
        updated = _update_env(
            conn,
            branch,
            now_ms=now_ms,
            env_state=ENV_STATE_BASELINE,
            env_verified_at_ms=now_ms,
        )
        return _verify_result(
            bid,
            env_state=ENV_STATE_BASELINE,
            env_verified_at_ms=updated.get("env_verified_at_ms"),
            env_recipe_ref=ref,
            fingerprint_matches_flag=True,
            fingerprint_digest_value=digest,
            summary="baseline fingerprint verified (no recipe declared)",
        )

    results, ok = run_recipe_steps(
        recipe,
        worktree=str(branch.get("workspace_ref") or ""),
        steps=PREPARE_VERIFY_STEPS,
        parent_env=parent_env,
    )
    if ok:
        updated = _update_env(
            conn,
            branch,
            now_ms=now_ms,
            env_state=ENV_STATE_VERIFIED,
            env_verified_at_ms=now_ms,
        )
        state = ENV_STATE_VERIFIED
    else:
        updated = _update_env(
            conn,
            branch,
            now_ms=now_ms,
            env_state=ENV_STATE_FAILED,
            env_verified_at_ms=None,
        )
        state = ENV_STATE_FAILED
    return _verify_result(
        bid,
        env_state=state,
        env_verified_at_ms=updated.get("env_verified_at_ms"),
        env_recipe_ref=ref,
        fingerprint_matches_flag=True,
        fingerprint_digest_value=digest,
        steps=results,
        summary=f"env recipe {ref}: {steps_summary(results)}",
    )


def cleanup_branch_env(
    conn: Any,
    *,
    viewer_uid: str,
    branch_id: str,
    now_ms: int,
    recipes_path: str | None = None,
    parent_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/env:cleanup`` 的主体。

    执行 recipe 的 ``cleanup``（argv 数组，shell=False）。**绝不删除 worktree**
    （worktree 由后续 discard 流程处理）。成功 ⇒ ``pending``（需重新 verify）；
    失败 / 超时 / 出错 ⇒ ``failed`` 并记录；无 recipe / 无 cleanup ⇒ ``skipped``。
    """
    branch = _visible_branch(conn, branch_id, viewer_uid)
    bid = str(branch["branch_id"])
    ref = str(branch.get("env_recipe_ref") or "")
    recipe, problem = branch_recipe(branch, recipes_path=recipes_path)
    if problem is not None:
        _fail(problem.code, problem.message or problem.code, **dict(problem.details or {}))
    if recipe is None or not recipe.cleanup:
        return {
            "branch_id": bid,
            "env_state": str(branch.get("env_state") or ENV_STATE_BASELINE),
            "env_verified_at_ms": branch.get("env_verified_at_ms"),
            "env_recipe_ref": ref,
            "cleanup_status": "skipped",
            "steps": [],
            "summary": "no env cleanup declared" if recipe is None else "recipe has no cleanup",
        }
    results, ok = run_recipe_steps(
        recipe,
        worktree=str(branch.get("workspace_ref") or ""),
        steps=(CLEANUP_STEP,),
        parent_env=parent_env,
    )
    cleanup_status = results[0].status if results else "skipped"
    if ok:
        updated = _update_env(
            conn, branch, now_ms=now_ms, env_state=ENV_STATE_PENDING, env_verified_at_ms=None
        )
    else:
        updated = _update_env(
            conn, branch, now_ms=now_ms, env_state=ENV_STATE_FAILED, env_verified_at_ms=None
        )
    return {
        "branch_id": bid,
        "env_state": str(updated.get("env_state") or ""),
        "env_verified_at_ms": updated.get("env_verified_at_ms"),
        "env_recipe_ref": ref,
        "cleanup_status": cleanup_status,
        "steps": [item.to_dict() for item in results],
        "summary": f"env cleanup: {steps_summary(results)}",
    }


# ═══════════════════════════════════════════════════════════════════════
# re-baseline（0.3.0 · F1 · #208）：把冻结指纹推进到当前 worktree head
# ═══════════════════════════════════════════════════════════════════════


def grant_allows_rebaseline(grant: Any) -> bool:
    """acceptance ``grant_json`` 是否授予 rebaseline / 控制器权限。"""
    if not isinstance(grant, Mapping):
        return False
    if grant.get("rebaseline") is True or grant.get("merge") is True:
        return True
    if grant.get("discard") is True:
        return True
    for key in ("permissions", "scopes", "grants"):
        value = grant.get(key)
        if isinstance(value, (list, tuple)) and any(
            str(item or "").strip().lower() in _REBASELINE_SCOPE_NAMES for item in value
        ):
            return True
    return False


def _rebaseline_run_visible(
    run: Mapping[str, Any], viewer_uid: str, branch_id: str
) -> bool:
    uid = str(viewer_uid or "")
    if uid and uid in (
        str(run.get("owner_uid") or ""),
        str(run.get("created_by_uid") or ""),
    ):
        return True
    return str(run.get("branch_id") or "") == str(branch_id)


def parent_run_ids(conn: Any, branch: Mapping[str, Any]) -> set[str]:
    """父 run 集合：``created_by_run_id`` + 分支各 run 的 ``parent_run_id``。

    ``agent_branch_discard`` 与 rebaseline 共用同一判定（避免两处复制漂移）。
    """
    parent_ids: set[str] = set()
    created_by = str(branch.get("created_by_run_id") or "").strip()
    if created_by:
        parent_ids.add(created_by)
    branch_id_s = str(branch.get("branch_id") or "")
    candidates = [str(branch.get("current_run_id") or "").strip()]
    candidates.extend(
        str(item.get("run_id") or "").strip()
        for item in store.list_runs(conn, branch_id=branch_id_s, limit=200)
    )
    for candidate in candidates:
        if not candidate:
            continue
        candidate_run = store.get_run(conn, candidate)
        if candidate_run is None:
            continue
        parent = str(candidate_run.get("parent_run_id") or "").strip()
        if parent:
            parent_ids.add(parent)
    return parent_ids


def authorize_rebaseline(
    conn: Any,
    *,
    viewer_uid: str,
    branch: Mapping[str, Any],
    actor_run_id: str = "",
) -> dict[str, Any] | None:
    """rebaseline 主体判定：仅 owner（缺省）/ 父 run / 授权控制器。

    - 不给 ``actor_run_id`` ⇒ 视为分支 owner 动作（owner 隔离已在可见性层完成）；
    - 给 ``actor_run_id`` ⇒ run 必须可见；**producer run 与任意 child run 一律 403**
      （不允许执行者自行绕过）；父 run（``created_by_run_id`` / 各 run 的
      ``parent_run_id``）与被验收任务 ``grant_json`` 授权的控制器放行。
    """
    branch_id_s = str(branch.get("branch_id") or "")
    actor = str(actor_run_id or "").strip()
    if not actor:
        return None
    run = store.get_run(conn, actor)
    if run is None or not _rebaseline_run_visible(run, str(viewer_uid or ""), branch_id_s):
        _fail(
            CODE_AGENT_RUN_NOT_FOUND,
            f"run={actor} 不存在或不可见",
            run_id=actor,
            branch_id=branch_id_s,
        )
    # 延迟 import：acceptance → agent_run_lifecycle → agent_branch_env 有环。
    from shepherd.flow import agent_branch_acceptance as acceptance_mod

    producers = acceptance_mod.producer_run_ids(conn, dict(branch))
    if actor in producers:
        _fail(
            CODE_ENV_REBASELINE_NOT_ALLOWED,
            "producer run 不能自行 rebaseline（需 owner / 父 run / 授权控制器）",
            branch_id=branch_id_s,
            actor_run_id=actor,
            reason="producer_run",
        )
    if actor in parent_run_ids(conn, branch):
        return run
    acceptances = store.list_acceptances(conn, branch_id=branch_id_s)
    any_grant = any(
        grant_allows_rebaseline(item.get("grant") or {}) for item in acceptances
    )
    role = str(run.get("role") or "").strip()
    if role in _REBASELINE_CONTROLLER_ROLES and any_grant:
        return run
    for item in acceptances:
        if (
            str(item.get("assignee_kind") or "") == "agent"
            and str(item.get("assignee_ref") or "") == actor
            and grant_allows_rebaseline(item.get("grant") or {})
        ):
            return run
    _fail(
        CODE_ENV_REBASELINE_NOT_ALLOWED,
        "该 run 没有 rebaseline 权限（需要父 run，或 role=merger/controller 且被 grant 授权）",
        branch_id=branch_id_s,
        actor_run_id=actor,
        role=role,
        reason="not_authorized",
    )


@dataclass(frozen=True)
class RebaselinePlan:
    """一次 rebaseline 的计算结果（**未写库**；失败已在计算阶段 fail closed）。"""

    recipe: EnvRecipe | None
    steps: tuple[StepRun, ...]
    fingerprint: dict[str, Any]
    recipe_ref: str


def compute_rebaseline_plan(
    branch: Mapping[str, Any],
    *,
    recipes_path: str | None = None,
    parent_env: Mapping[str, str] | None = None,
    runtime_probe: Any | None = None,
) -> RebaselinePlan:
    """按当前 worktree 计算 rebaseline：有 recipe ⇒ prepare → verify；无 recipe ⇒
    baseline 校验（worktree + HEAD + lockfile 可读）。任一失败 ⇒ 抛错（不写回）。"""
    recipe, problem = branch_recipe(branch, recipes_path=recipes_path)
    if problem is not None:
        _fail(
            CODE_ENV_DRIFT,
            f"env recipe 不可解析（{problem.code}），无法 rebaseline",
            branch_id=str(branch.get("branch_id") or ""),
            reason="recipe_unavailable",
            recipe_code=problem.code,
        )
    worktree = str(branch.get("workspace_ref") or "")
    steps: list[StepRun] = []
    if recipe is not None:
        steps, ok = run_recipe_steps(
            recipe,
            worktree=worktree,
            steps=PREPARE_VERIFY_STEPS,
            parent_env=parent_env,
        )
        if not ok:
            _fail(
                CODE_ENV_FAILED,
                f"env rebaseline 失败: {steps_summary(steps)}",
                branch_id=str(branch.get("branch_id") or ""),
                reason="steps_failed",
                env_recipe_ref=recipe.ref,
                steps=[item.to_dict() for item in steps],
            )
    try:
        fingerprint = compute_fingerprint(
            base_commit=str(branch.get("base_commit") or ""),
            snapshot_commit=str(branch.get("base_snapshot_commit") or ""),
            worktree=worktree,
            recipe=recipe,
            parent_env=parent_env,
            runtime_probe=runtime_probe,
        )
    except EnvError as exc:
        _fail(
            CODE_ENV_DRIFT,
            f"env rebaseline 指纹重算失败（{exc.code}）",
            branch_id=str(branch.get("branch_id") or ""),
            reason="fingerprint_failed",
            fingerprint_code=exc.code,
        )
    return RebaselinePlan(
        recipe=recipe,
        steps=tuple(steps),
        fingerprint=dict(fingerprint),
        recipe_ref=str(recipe.ref) if recipe is not None else "",
    )


def apply_rebaseline_plan(
    conn: Any,
    branch: Mapping[str, Any],
    plan: RebaselinePlan,
    *,
    now_ms: int,
    actor_uid: str = "",
    actor_run_id: str = "",
    reason: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """把 rebaseline 结果落库：指纹 / 状态 / 验证时间 + ``branch.env_rebaselined`` 事件。

    不 commit（调用方事务）。``branch`` 必须是当前最新行（CAS 用它的 version）。
    """
    bid = str(branch.get("branch_id") or "")
    previous_state = str(branch.get("env_state") or ENV_STATE_BASELINE)
    new_state = (
        ENV_STATE_VERIFIED if plan.recipe is not None else ENV_STATE_BASELINE
    )
    stamp = int(now_ms)
    updated = _update_env(
        conn,
        branch,
        now_ms=stamp,
        env_fingerprint=dict(plan.fingerprint),
        env_state=new_state,
        env_verified_at_ms=stamp,
    )
    summary = (
        f"env rebaseline {plan.recipe_ref}: {steps_summary(plan.steps)}"
        if plan.recipe is not None
        else "baseline fingerprint re-baselined (no recipe declared)"
    )
    run_id = str(updated.get("current_run_id") or "").strip()
    if not run_id:
        runs = store.list_runs(conn, branch_id=bid, limit=1)
        if runs:
            run_id = str(runs[0].get("run_id") or "")
    if run_id:
        store.append_event(
            conn,
            run_id,
            EVENT_BRANCH_ENV_REBASELINED,
            actor_uid=str(actor_uid or ""),
            payload={
                "branch_id": bid,
                "head_commit": str(plan.fingerprint.get("head_commit") or ""),
                "env_state": new_state,
                "previous_env_state": previous_state,
                "env_recipe_ref": plan.recipe_ref,
                "fingerprint_digest": str(plan.fingerprint.get("digest") or ""),
                "steps": [item.to_dict() for item in plan.steps],
                "summary": summary,
                "reason": str(reason or ""),
                "actor_uid": str(actor_uid or ""),
                "actor_run_id": str(actor_run_id or ""),
                "request_id": str(request_id or ""),
            },
            now_ms=stamp,
            commit=False,
        )
    return {
        "branch": updated,
        "outcome": {
            "branch_id": bid,
            "env_state": new_state,
            "env_verified_at_ms": updated.get("env_verified_at_ms"),
            "env_recipe_ref": str(updated.get("env_recipe_ref") or ""),
            "fingerprint_digest": str(plan.fingerprint.get("digest") or ""),
            "fingerprint_matches": True,
            "steps": [item.to_dict() for item in plan.steps],
            "summary": summary,
            "head_commit": str(plan.fingerprint.get("head_commit") or ""),
            "previous_env_state": previous_state,
            "rebaselined": True,
        },
    }


def rebaseline_branch_env(
    conn: Any,
    *,
    viewer_uid: str,
    branch_id: str,
    now_ms: int,
    recipes_path: str | None = None,
    parent_env: Mapping[str, str] | None = None,
    runtime_probe: Any | None = None,
    actor_run_id: str = "",
    reason: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/env:rebaseline`` 的主体。

    owner 隔离（不可见 / 不存在 ⇒ 404 ``agent_branch_not_found``）；权限同
    :func:`authorize_rebaseline`（403 ``env_rebaseline_not_allowed``）；只允许
    ``changes_requested`` / ``conflicted``（非终态、需要返工）的分支，否则 409
    ``env_rebaseline_not_applicable``。成功 ⇒ 重新计算当前 head 的指纹并持久化。
    **失败一律 fail closed**：不写指纹、不改状态、不降级为 baseline。
    """
    branch = _visible_branch(conn, branch_id, viewer_uid)
    bid = str(branch["branch_id"])
    authorize_rebaseline(
        conn, viewer_uid=str(viewer_uid or ""), branch=branch, actor_run_id=actor_run_id
    )
    state = str(branch.get("state") or "")
    if state not in REBASELINE_ALLOWED_STATES:
        _fail(
            CODE_ENV_REBASELINE_NOT_APPLICABLE,
            f"branch={bid} 状态为 {state}，只有 {' / '.join(REBASELINE_ALLOWED_STATES)} 才能 rebaseline",
            branch_id=bid,
            state=state,
        )
    plan = compute_rebaseline_plan(
        branch,
        recipes_path=recipes_path,
        parent_env=parent_env,
        runtime_probe=runtime_probe,
    )
    applied = apply_rebaseline_plan(
        conn,
        branch,
        plan,
        now_ms=int(now_ms),
        actor_uid=str(viewer_uid or ""),
        actor_run_id=str(actor_run_id or ""),
        reason=str(reason or ""),
        request_id=str(request_id or ""),
    )
    return dict(applied["outcome"])


def _mark_drift(conn: Any, branch: Mapping[str, Any], *, now_ms: int) -> None:
    """尽力把 ``drift`` 落库（CAS 冲突则忽略 —— 拒绝本身就是 fail closed）。"""
    try:
        store.update_branch(
            conn,
            str(branch["branch_id"]),
            expected_version=int(branch["version"]),
            now_ms=int(now_ms),
            commit=False,
            env_state=ENV_STATE_DRIFT,
            env_verified_at_ms=None,
        )
    except store.StoreError:
        pass


def ensure_claimable(
    conn: Any,
    run: Mapping[str, Any],
    *,
    now_ms: int,
    recipes_path: str | None = None,
    parent_env: Mapping[str, str] | None = None,
    runtime_probe: Any | None = None,
) -> None:
    """claim / resume 前的环境闸门（在调用方事务内，不 commit）。

    - 无 ``branch_id``（非工程 run）⇒ 不检查；
    - ``env_state`` 非 ``baseline`` / ``verified`` ⇒ 拒绝（``env_not_verified`` /
      ``env_failed`` / ``env_drift``）；
    - 重算指纹与冻结指纹不一致 ⇒ 标 ``drift`` 并拒绝 ``env_drift``；
    - 老分支（无指纹）且无 recipe ⇒ 回填 baseline 指纹（仅此一次）。
    """
    branch_id = str(run.get("branch_id") or "").strip()
    if not branch_id:
        return
    branch = store.get_branch(conn, branch_id)
    if branch is None:
        _fail(
            CODE_AGENT_BRANCH_NOT_FOUND,
            f"branch={branch_id} 不存在",
            branch_id=branch_id,
        )
    state = str(branch.get("env_state") or ENV_STATE_BASELINE)
    if state not in CLAIMABLE_ENV_STATES:
        code = {
            ENV_STATE_PENDING: CODE_ENV_NOT_VERIFIED,
            ENV_STATE_FAILED: CODE_ENV_FAILED,
            ENV_STATE_DRIFT: CODE_ENV_DRIFT,
        }.get(state, CODE_ENV_NOT_VERIFIED)
        _fail(
            code,
            f"branch={branch_id} 环境状态 {state} 不可 claim / resume",
            branch_id=branch_id,
            env_state=state,
        )
    recipe, problem = branch_recipe(branch, recipes_path=recipes_path)
    if problem is not None:
        _mark_drift(conn, branch, now_ms=now_ms)
        _fail(
            CODE_ENV_DRIFT,
            f"branch={branch_id} env recipe 不可解析",
            branch_id=branch_id,
            env_state=ENV_STATE_DRIFT,
            reason="recipe_unavailable",
        )
    try:
        recomputed = _recompute(branch, recipe)
    except EnvError as exc:
        _mark_drift(conn, branch, now_ms=now_ms)
        _fail(
            CODE_ENV_DRIFT,
            f"branch={branch_id} 环境指纹无法重算",
            branch_id=branch_id,
            env_state=ENV_STATE_DRIFT,
            reason=str(exc.code),
        )
    stored = branch.get("env_fingerprint") or {}
    stored_digest = fingerprint_digest(stored)
    if not stored_digest:
        if recipe is None:
            try:
                store.update_branch(
                    conn,
                    branch_id,
                    expected_version=int(branch["version"]),
                    now_ms=int(now_ms),
                    commit=False,
                    env_fingerprint=recomputed,
                    env_state=ENV_STATE_BASELINE,
                    env_verified_at_ms=int(now_ms),
                )
            except store.VersionConflict:
                _fail(
                    CODE_ENV_DRIFT,
                    f"branch={branch_id} 已被并发修改",
                    branch_id=branch_id,
                    env_state=ENV_STATE_DRIFT,
                    reason="branch_version_conflict",
                )
            return
        _mark_drift(conn, branch, now_ms=now_ms)
        _fail(
            CODE_ENV_DRIFT,
            f"branch={branch_id} 有 env_recipe_ref 但没有基线指纹",
            branch_id=branch_id,
            env_state=ENV_STATE_DRIFT,
            reason="fingerprint_missing",
        )
    if stored_digest != str(recomputed["digest"]):
        _mark_drift(conn, branch, now_ms=now_ms)
        _fail(
            CODE_ENV_DRIFT,
            f"branch={branch_id} 环境指纹与冻结值不一致（drift）",
            branch_id=branch_id,
            env_state=ENV_STATE_DRIFT,
            reason="fingerprint_mismatch",
            expected_digest=stored_digest,
            actual_digest=str(recomputed["digest"]),
        )
