"""内核工具钩子 · Shepherd-native tool hooks (pre_tool_call / post_tool_call).

Why this module exists
---------------------
Shepherd agents run inside this kernel, not inside Hermes. Hermes' shell hooks
(``deploy/hermes-hooks``) never fire for a Shepherd profile, so the kernel needs
its own event layer: a **guard** before a tool call and an **audit tap** after it.

Two-layer configuration (the security boundary)
-----------------------------------------------
``profile.yaml`` (and any other agent-writable config file) may pick hooks, but
it may **never** define a command::

    hooks:                       # $SHEPHERD_HOME/profiles/<id>/profile.yaml
      enabled: true
      pre_tool_call:
        - id: prod-db-guard      # id must exist in the admin registry
          matcher: "terminal"    # optional Python regex (re.fullmatch)
      post_tool_call:
        - id: tool-audit

The commands live in an **administrator-maintained registry**::

    # $SHEPHERD_HOME/hooks/registry.yaml
    version: 1
    hooks:
      prod-db-guard:
        event: pre_tool_call
        command: ["/opt/shepherd/hooks/bin/prod-db-guard"]
        timeout_ms: 5000
        fail_closed: true

Rationale: ``profile.yaml`` can be rewritten by the agent's own file tools. If a
profile could declare ``command: /any/script``, any write access to the profile
would become arbitrary code execution after the next gateway restart. That is a
privilege escalation, not a feature — so the kernel refuses ``command`` /
``timeout_ms`` / ``fail_closed`` inside the profile block (``HookConfigError``).

Deployment requirements (enforced, not advisory)
-----------------------------------------------
The registry file, the ``hooks/`` directory, the ``hooks/bin/`` directory and
every ``command[0]`` must be **owned by a trusted administrator uid** (default
``0`` / root) and must not be **group- or world-writable**. Anything the agent
user can own is something it can rewrite, so a registry the agent can replace is
arbitrary code execution on the next run. A non-root deployment can nominate its
own administrator via ``SHEPHERD_HOOKS_ADMIN_UID`` — that value comes from the
deployment (systemd ``Environment=``), never from a profile.

Execution semantics
-------------------
* ``pre_tool_call``  — ordered; the first ``block`` stops the chain and the tool
  is **not** executed. Failures follow ``fail_closed`` (default **true** for
  pre-hooks: a crashed guard must not silently open the gate).
* ``post_tool_call`` — every hook runs, output is ignored, failures are
  **fail open** (an audit tap can never change the tool result).

Hooks are run with ``asyncio.create_subprocess_exec`` (no shell), a whitelisted
environment, bounded stdout/stderr, and a hard timeout that kills the whole
process group. They are **guard rails, not a sandbox**: the hook process runs as
the gateway user and can still read whatever that user can read.

Design: docs/design/agent-hooks.md
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

from ..paths import get_hooks_dir, get_workspace_path

# ── 事件 · Events ─────────────────────────────────────────────────────

PRE_TOOL_CALL = "pre_tool_call"
POST_TOOL_CALL = "post_tool_call"

#: 第一版只做工具事件；``agent_start`` / ``agent_end`` / ``subagent_stop`` 留待
#: 子智能体生命周期落地后再加（设计 §3 非目标）。
ALLOWED_EVENTS: tuple[str, ...] = (PRE_TOOL_CALL, POST_TOOL_CALL)

# ── 配置边界 · Limits & shapes ────────────────────────────────────────

REGISTRY_FILENAME = "registry.yaml"
BIN_DIRNAME = "bin"
REGISTRY_VERSION = 1

#: 受信任管理员 uid 的环境变量 · Deployment-side override for the trusted uid.
ADMIN_UID_ENV = "SHEPHERD_HOOKS_ADMIN_UID"
#: 默认只信任 root · The default trusted administrator is root.
DEFAULT_ADMIN_UID = 0

MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 30_000
DEFAULT_TIMEOUT_MS = 5_000

#: 输出上限 · Output caps (a hook that spews must not eat memory).
MAX_STDOUT_BYTES = 64 * 1024
MAX_STDERR_BYTES = 4 * 1024
#: 回给模型的阻断文案上限 · Max block message handed to the model.
MAX_BLOCK_MESSAGE_CHARS = 500
#: 审计里的文案摘要上限 · Max message preview kept in the audit row.
MAX_MESSAGE_PREVIEW_CHARS = 200

#: registry 条目允许的键 · Allowed registry keys (typos must fail loudly).
_REGISTRY_KEYS = frozenset({"event", "description", "command", "timeout_ms", "fail_closed"})
#: profile ``hooks:`` 块允许的键 · Allowed profile-level keys.
_PROFILE_KEYS = frozenset({"enabled", PRE_TOOL_CALL, POST_TOOL_CALL})
#: profile 单条选择允许的键 —— **只有 id / matcher** · id + matcher only.
_PROFILE_ENTRY_KEYS = frozenset({"id", "matcher"})

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")

#: 子进程环境白名单（设计 §7.2）—— 不传模型 API Key / 飞书 Token / 库路径。
_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "SHEPHERD_PROFILE",
    "SHEPHERD_HOOK_ID",
    "SHEPHERD_HOOK_EVENT",
)


class HookConfigError(ValueError):
    """Hook 配置非法 · Invalid hook configuration.

    启动即失败、绝不静默降级 —— 「以为有守卫、实际没有」比没有守卫更危险。
    """


def trusted_admin_uid() -> int:
    """受信任的管理员 uid · Uid allowed to own the hook surface.

    默认 ``0``（root）。非 root 部署可把 ``SHEPHERD_HOOKS_ADMIN_UID`` 设为拥有
    ``hooks/`` 的 uid。该值只能来自**部署侧**（systemd ``Environment=`` 等），
    绝不能来自 Profile —— 否则智能体只要写自己的 Profile 就能「自封为管理员」。
    """
    raw = os.environ.get(ADMIN_UID_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_ADMIN_UID
    text = raw.strip()
    if not text.isdigit():
        raise HookConfigError(
            f"{ADMIN_UID_ENV} must be a non-negative integer uid, got {raw!r}"
        )
    return int(text)


# ── 数据结构 · Data model ─────────────────────────────────────────────


@dataclass(frozen=True)
class HookSpec:
    """注册表里的一条 Hook（命令真源）· One administrator-registered hook."""

    id: str
    event: str
    command: tuple[str, ...]
    timeout_ms: int
    fail_closed: bool
    description: str = ""


@dataclass(frozen=True)
class HookSelection:
    """Profile 里的一次选择（**不含命令**）· A profile-side hook selection."""

    hook_id: str
    matcher: str | None = None
    pattern: re.Pattern[str] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class HookBinding:
    """选择 + 注册表命令 = 可执行绑定 · Selection resolved against the registry."""

    spec: HookSpec
    matcher: str | None = None
    pattern: re.Pattern[str] | None = field(default=None, repr=False, compare=False)

    def matches(self, tool_name: str) -> bool:
        """``re.fullmatch`` —— 无 matcher 表示匹配所有工具."""
        if self.pattern is None:
            return True
        return self.pattern.fullmatch(tool_name) is not None


@dataclass(frozen=True)
class HookPlan:
    """一次 run 的完整钩子计划 · Resolved hook plan for one agent run."""

    enabled: bool = False
    pre: tuple[HookBinding, ...] = ()
    post: tuple[HookBinding, ...] = ()

    def describe(self) -> str:
        def _fmt(items: tuple[HookBinding, ...]) -> str:
            if not items:
                return "-"
            return ",".join(
                f"{b.spec.id}" + (f"*{b.matcher}" if b.matcher else "") for b in items
            )

        return f"pre={_fmt(self.pre)} post={_fmt(self.post)}"


@dataclass(frozen=True)
class HookDecision:
    """pre_tool_call 的裁决 · Outcome of a pre-hook chain.

    ``action`` 只有 ``allow`` / ``block``；``status`` 用于审计区分「正常放行」与
    「失败后按 fail_open 放行」（前者 ok，后者 timeout / non_zero_exit / ...）。
    """

    action: str
    message: str = ""
    hook_id: str = ""
    status: str = "ok"
    error_type: str = ""


@dataclass
class HookRun:
    """一次子进程执行的原始结果 · Raw result of one hook subprocess."""

    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: float
    status: str = "ok"  # ok | timeout | spawn_error
    error_type: str = ""


# ── 路径解析 · Paths ──────────────────────────────────────────────────


def default_registry_path() -> str:
    """注册表默认路径 · ``$SHEPHERD_HOME/hooks/registry.yaml``."""
    return os.path.join(get_hooks_dir(), REGISTRY_FILENAME)


def bin_dir_for(registry_path: str) -> str:
    """注册表旁的 ``hooks/bin`` —— 命令必须落在这里 · Command root for a registry."""
    return os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(registry_path)), BIN_DIRNAME))


# ── 注册表解析与校验 · Registry parsing & validation ───────────────────


def _is_within(path: str, root: str) -> bool:
    """``path`` 是否在 ``root`` 之内（都已 realpath）· Containment check."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # 不同驱动器 / 空路径
        return False


def _permission_violation(mode: int) -> str:
    """写权限违规描述 · Which write bit makes a path untrustworthy."""
    if mode & stat.S_IWOTH:
        return "world-writable"
    if mode & stat.S_IWGRP:
        return "group-writable"
    return ""


def _check_trusted(
    path: str,
    what: str,
    *,
    trusted_uid: int,
    reg_path: str,
    must_be_dir: bool = False,
) -> os.stat_result:
    """校验归属与写权限 · Reject agent-owned / group- or world-writable surfaces.

    「智能体自己能写的文件，就是智能体能改的文件」：注册表/脚本/所在目录只要是
    运行用户（或同组用户）可写，就等于把任意命令执行交给了智能体。因此这里要求
    属主 = 受信任管理员 uid，且 group/world 写位全部为 0。
    """
    try:
        st = os.stat(path)
    except OSError as exc:
        raise HookConfigError(f"{what} unreadable: {path}: {exc} ({reg_path})") from exc
    if must_be_dir and not stat.S_ISDIR(st.st_mode):
        raise HookConfigError(f"{what} is not a directory: {path} ({reg_path})")
    violation = _permission_violation(st.st_mode)
    if violation:
        raise HookConfigError(
            f"{what} is {violation}: {path} — an untrusted user could rewrite it "
            f"and register or replace arbitrary commands ({reg_path})"
        )
    if st.st_uid != trusted_uid:
        raise HookConfigError(
            f"{what} is owned by uid {st.st_uid}, not the trusted administrator uid "
            f"{trusted_uid}: {path} — a file the agent can own is a file the agent can "
            f"rewrite ({reg_path}); deploy hooks as root:root or set {ADMIN_UID_ENV}"
        )
    return st


def load_hook_registry(
    path: str | None = None, *, trusted_uid: int | None = None
) -> dict[str, HookSpec]:
    """读取并校验管理员注册表 · Load + validate the admin hook registry.

    Args:
        path: 注册表路径（默认 ``$SHEPHERD_HOME/hooks/registry.yaml``）。
        trusted_uid: 受信任属主 uid（默认取 ``SHEPHERD_HOOKS_ADMIN_UID``，再默认 root）。

    Raises:
        HookConfigError: 文件缺失 / 版本不符 / 字段非法 / 命令越界 /
            归属或权限不可信（group/world-writable、属主非受信任管理员）。
    """
    uid = trusted_admin_uid() if trusted_uid is None else int(trusted_uid)
    reg_path = os.path.abspath(path or default_registry_path())
    if not os.path.isfile(reg_path):
        raise HookConfigError(
            f"hook registry not found: {reg_path} "
            "(hooks.enabled=true requires an administrator-maintained registry)"
        )
    _check_trusted(reg_path, "hook registry", trusted_uid=uid, reg_path=reg_path)

    # 目录同样要可信：属主能删/换目录里的文件，所以「文件是 root 的」不够。
    hooks_dir = os.path.realpath(os.path.dirname(reg_path))
    bin_dir = bin_dir_for(reg_path)
    _check_trusted(
        hooks_dir, "hooks directory", trusted_uid=uid, reg_path=reg_path, must_be_dir=True
    )
    if os.path.lexists(bin_dir):
        _check_trusted(
            bin_dir,
            "hooks/bin directory",
            trusted_uid=uid,
            reg_path=reg_path,
            must_be_dir=True,
        )

    try:
        with open(reg_path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        raise HookConfigError(f"hook registry unreadable/ill-formed: {reg_path}: {exc}") from exc

    if not isinstance(raw, Mapping):
        raise HookConfigError(f"hook registry must be a mapping: {reg_path}")
    unknown_top = set(raw) - {"version", "hooks"}
    if unknown_top:
        raise HookConfigError(f"hook registry: unknown top-level keys {sorted(unknown_top)}")
    version = raw.get("version")
    if version != REGISTRY_VERSION:
        raise HookConfigError(
            f"hook registry version must be {REGISTRY_VERSION}, got {version!r}: {reg_path}"
        )

    hooks = raw.get("hooks")
    if not isinstance(hooks, Mapping) or not hooks:
        raise HookConfigError(f"hook registry declares no hooks: {reg_path}")

    bin_dir = bin_dir_for(reg_path)
    specs: dict[str, HookSpec] = {}
    for hook_id, body in hooks.items():
        specs[str(hook_id)] = _parse_spec(
            str(hook_id), body, bin_dir, reg_path, trusted_uid=uid
        )
    return specs


def _parse_spec(
    hook_id: str, body: Any, bin_dir: str, reg_path: str, *, trusted_uid: int = DEFAULT_ADMIN_UID
) -> HookSpec:
    """校验一条注册表条目 · Validate one registry entry."""
    where = f"hook registry entry '{hook_id}'"
    if not _ID_RE.fullmatch(hook_id):
        raise HookConfigError(f"{where}: id must match {_ID_RE.pattern} ({reg_path})")
    if not isinstance(body, Mapping):
        raise HookConfigError(f"{where}: must be a mapping ({reg_path})")

    unknown = set(body) - _REGISTRY_KEYS
    if unknown:
        raise HookConfigError(f"{where}: unknown keys {sorted(unknown)} ({reg_path})")

    event = body.get("event")
    if event not in ALLOWED_EVENTS:
        raise HookConfigError(
            f"{where}: event must be one of {list(ALLOWED_EVENTS)}, got {event!r} ({reg_path})"
        )

    command = body.get("command")
    if not isinstance(command, (list, tuple)) or not command:
        raise HookConfigError(
            f"{where}: command must be a non-empty **array** (no shell string) ({reg_path})"
        )
    parts: list[str] = []
    for index, part in enumerate(command):
        if not isinstance(part, str) or not part:
            raise HookConfigError(
                f"{where}: command[{index}] must be a non-empty string ({reg_path})"
            )
        if "\x00" in part:
            raise HookConfigError(f"{where}: command[{index}] contains a NUL byte ({reg_path})")
        parts.append(part)

    executable = parts[0]
    if not os.path.isabs(executable):
        raise HookConfigError(
            f"{where}: command[0] must be an absolute path — no $VAR, no PATH lookup "
            f"({executable!r}) ({reg_path})"
        )
    real = os.path.realpath(executable)
    if not _is_within(real, bin_dir) or real == bin_dir:
        raise HookConfigError(
            f"{where}: command[0] resolves to {real!r}, outside {bin_dir} "
            "(symlink escape is rejected) ({reg_path})"
        )
    if not os.path.isfile(real):
        raise HookConfigError(f"{where}: command[0] does not exist: {real} ({reg_path})")
    if not os.access(real, os.X_OK):
        raise HookConfigError(f"{where}: command[0] is not executable: {real} ({reg_path})")
    _check_trusted(
        real,
        f"{where}: command[0]",
        trusted_uid=trusted_uid,
        reg_path=reg_path,
    )

    timeout_ms = body.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
        raise HookConfigError(f"{where}: timeout_ms must be an integer ({reg_path})")
    if not (MIN_TIMEOUT_MS <= timeout_ms <= MAX_TIMEOUT_MS):
        raise HookConfigError(
            f"{where}: timeout_ms must be within [{MIN_TIMEOUT_MS}, {MAX_TIMEOUT_MS}], "
            f"got {timeout_ms} ({reg_path})"
        )

    fail_closed = body.get("fail_closed", event == PRE_TOOL_CALL)
    if not isinstance(fail_closed, bool):
        raise HookConfigError(f"{where}: fail_closed must be a boolean ({reg_path})")
    # post_tool_call 永远 fail open（设计 §7.3）：审计失败绝不能反向影响工具结果。
    if event == POST_TOOL_CALL:
        fail_closed = False

    description = body.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise HookConfigError(f"{where}: description must be a string ({reg_path})")

    return HookSpec(
        id=hook_id,
        event=str(event),
        command=tuple(parts),
        timeout_ms=int(timeout_ms),
        fail_closed=bool(fail_closed),
        description=description,
    )


# ── Profile 选择解析 · Profile-side plan resolution ───────────────────


def _parse_selections(raw: Any, event: str) -> tuple[HookSelection, ...]:
    """解析 profile 的一个事件段 · Parse one ``hooks.<event>`` list."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise HookConfigError(f"hooks.{event} must be a list of {{id, matcher}} entries")

    selections: list[HookSelection] = []
    for index, entry in enumerate(raw):
        where = f"hooks.{event}[{index}]"
        if not isinstance(entry, Mapping):
            raise HookConfigError(f"{where} must be a mapping with an 'id'")
        extra = set(entry) - _PROFILE_ENTRY_KEYS
        if extra:
            raise HookConfigError(
                f"{where}: a profile may only select a hook (id / matcher); "
                f"it must not define {sorted(extra)} — command / timeout_ms / "
                "fail_closed belong to the administrator registry"
            )
        hook_id = entry.get("id")
        if not isinstance(hook_id, str) or not _ID_RE.fullmatch(hook_id):
            raise HookConfigError(f"{where}.id must match {_ID_RE.pattern}, got {hook_id!r}")

        matcher = entry.get("matcher")
        pattern: re.Pattern[str] | None = None
        if matcher is not None:
            if not isinstance(matcher, str) or not matcher:
                raise HookConfigError(f"{where}.matcher must be a non-empty string")
            try:
                pattern = re.compile(matcher)
            except re.error as exc:
                raise HookConfigError(f"{where}.matcher is not a valid regex: {exc}") from exc
        selections.append(HookSelection(hook_id=hook_id, matcher=matcher, pattern=pattern))
    return tuple(selections)


def resolve_hook_plan(
    config: Mapping[str, Any] | None,
    *,
    registry: Mapping[str, HookSpec] | None = None,
    registry_path: str | None = None,
    trusted_uid: int | None = None,
) -> HookPlan:
    """把合并后的配置解析成一次 run 的钩子计划 · Resolve a run's hook plan.

    Args:
        config: 合并后的 Profile 配置（``load_profile_config`` 的产物）。
        registry: 已解析的注册表（测试注入用）；``None`` 时按默认路径加载。
        registry_path: 注册表路径覆盖（默认 ``$SHEPHERD_HOME/hooks/registry.yaml``）。
        trusted_uid: 受信任属主 uid 覆盖（默认 ``SHEPHERD_HOOKS_ADMIN_UID`` / root）。

    Raises:
        HookConfigError: Profile 写了不该写的键 / id 未注册 / 事件不匹配 / 注册表非法。
    """
    block = (config or {}).get("hooks")
    if block is None:
        return HookPlan()

    if not isinstance(block, Mapping):
        raise HookConfigError("hooks must be a mapping")
    unknown = set(block) - _PROFILE_KEYS
    if unknown:
        raise HookConfigError(f"hooks: unknown keys {sorted(unknown)}")

    enabled = block.get("enabled", False)
    if not isinstance(enabled, bool):
        raise HookConfigError("hooks.enabled must be a boolean")

    pre_selections = _parse_selections(block.get(PRE_TOOL_CALL), PRE_TOOL_CALL)
    post_selections = _parse_selections(block.get(POST_TOOL_CALL), POST_TOOL_CALL)

    if not enabled:
        # 关闭 = 回到接线前（不加载注册表、不校验可执行文件）。
        return HookPlan()
    if not pre_selections and not post_selections:
        return HookPlan()

    specs = (
        registry
        if registry is not None
        else load_hook_registry(registry_path, trusted_uid=trusted_uid)
    )

    pre = _bind(pre_selections, specs, PRE_TOOL_CALL)
    post = _bind(post_selections, specs, POST_TOOL_CALL)
    return HookPlan(enabled=True, pre=pre, post=post)


def _bind(
    selections: tuple[HookSelection, ...],
    specs: Mapping[str, HookSpec],
    event: str,
) -> tuple[HookBinding, ...]:
    """把选择绑定到注册表命令 · Bind selections to registry commands."""
    bindings: list[HookBinding] = []
    for selection in selections:
        spec = specs.get(selection.hook_id)
        if spec is None:
            raise HookConfigError(
                f"hooks.{event}: hook '{selection.hook_id}' is not in the registry "
                f"(known: {sorted(specs)})"
            )
        if spec.event != event:
            raise HookConfigError(
                f"hooks.{event}: hook '{selection.hook_id}' is registered for "
                f"{spec.event}, not {event}"
            )
        bindings.append(
            HookBinding(spec=spec, matcher=selection.matcher, pattern=selection.pattern)
        )
    return tuple(bindings)


# ── 决策解析 · Decision parsing (pure, unit-testable) ─────────────────


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…(+{len(text) - limit} chars)"


def _fail_decision(
    *, fail_closed: bool, hook_id: str, status: str, error_type: str, detail: str
) -> HookDecision:
    """失败路径的统一裁决 · One decision shape for every failure mode."""
    reason = f"{status}{':' + error_type if error_type else ''}"
    detail = _truncate((detail or "").strip(), 200)
    if fail_closed:
        message = (
            f"hook failed ({reason}) — blocked by fail_closed policy"
            + (f": {detail}" if detail else "")
        )
        return HookDecision(
            action="block",
            message=_truncate(message, MAX_BLOCK_MESSAGE_CHARS),
            hook_id=hook_id,
            status=status,
            error_type=error_type,
        )
    message = f"hook failed ({reason}) — allowed by fail_open policy"
    return HookDecision(
        action="allow",
        message=_truncate(message, MAX_BLOCK_MESSAGE_CHARS),
        hook_id=hook_id,
        status=status,
        error_type=error_type,
    )


def parse_hook_decision(
    *,
    exit_code: int | None,
    stdout: str,
    fail_closed: bool,
    hook_id: str = "",
    status: str = "ok",
    error_type: str = "",
) -> HookDecision:
    """把子进程结果翻译成 allow / block · Translate a hook run into a decision.

    规则（设计 §6.1）:

    * ``status != "ok"``（超时 / 起不来）⇒ 失败路径（``fail_closed`` 决定放行或阻断）
    * ``exit 0`` + 空输出 / ``{}`` ⇒ allow
    * ``exit 0`` + ``{"action": "allow"|"block", "message": ...}`` ⇒ 对应裁决
    * ``exit 0`` + ``{"decision": "block", "reason": ...}``（Hermes 兼容）⇒ block
    * ``exit 2`` ⇒ block
    * 其它退出码 / 非法 JSON / 未知字段 ⇒ 失败路径
    """
    if status != "ok" or exit_code is None:
        return _fail_decision(
            fail_closed=fail_closed,
            hook_id=hook_id,
            status=status if status != "ok" else "non_zero_exit",
            error_type=error_type,
            detail=stdout,
        )

    if exit_code == 2:
        message = _extract_message(stdout)
        if message:
            return HookDecision(action="block", message=message, hook_id=hook_id)
        return HookDecision(
            action="block",
            message="blocked by hook (exit 2)",
            hook_id=hook_id,
        )

    if exit_code != 0:
        return _fail_decision(
            fail_closed=fail_closed,
            hook_id=hook_id,
            status="non_zero_exit",
            error_type=f"exit_{exit_code}",
            detail=stdout,
        )

    text = (stdout or "").strip()
    if not text:
        return HookDecision(action="allow", hook_id=hook_id)

    action, message = _parse_json_decision(text)
    if action is None:
        return _fail_decision(
            fail_closed=fail_closed,
            hook_id=hook_id,
            status="invalid_output",
            error_type="invalid_json",
            detail=text,
        )
    if action == "block":
        return HookDecision(
            action="block",
            message=_truncate(message or "blocked by hook", MAX_BLOCK_MESSAGE_CHARS),
            hook_id=hook_id,
        )
    return HookDecision(action="allow", message=message, hook_id=hook_id)


def _extract_message(text: str) -> str:
    """从任意 JSON 输出里取 message / reason（exit 2 用）· Best-effort message."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("message", data.get("reason", "")) or "")


def _parse_json_decision(text: str) -> tuple[str | None, str]:
    """解析 Hook 的 JSON 输出 ⇒ ``(action, message)``；非法返回 ``(None, "")``."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None, ""
    if not isinstance(data, dict):
        return None, ""

    if "action" in data:
        action = data.get("action")
        if action not in ("allow", "block"):
            return None, ""
        message = data.get("message", data.get("reason", ""))
        return str(action), str(message or "")

    if "decision" in data:
        decision = data.get("decision")
        message = str(data.get("reason", data.get("message", "")) or "")
        if decision in ("allow", "approve"):
            return "allow", message
        if decision == "block":
            return "block", message
        return None, ""

    # ``{}`` 以及只有附加字段的对象 ⇒ 放行（Hermes 的 ``{}`` 即 allow）
    return "allow", ""


# ── 摘要 · Digests (never log raw args/results) ──────────────────────


def digest_value(value: Any) -> str:
    """参数/结果摘要 · Stable sha256 digest of a value (never the raw value)."""
    if isinstance(value, str):
        payload = value
    else:
        try:
            payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):  # pragma: no cover - 兜底不可序列化
            payload = repr(value)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


# ── 执行器 · Runner ───────────────────────────────────────────────────


class HookRunner:
    """一次 agent run 的 Hook 执行器 · Per-run hook runner.

    构造即校验（``from_profile_config``）—— 配置错误要在 run 起点炸掉，而不是
    在第一次工具调用时静默放行。
    """

    def __init__(
        self,
        plan: HookPlan,
        *,
        profile: str = "",
        session_id: str = "",
        cwd: str | None = None,
        audit_logger: Any = None,
    ) -> None:
        self.plan = plan
        self.profile = profile or ""
        self.session_id = session_id or ""
        self.cwd = cwd
        self._audit = audit_logger

    # -- 构造 · factories ------------------------------------------------

    @classmethod
    def from_profile_config(
        cls,
        *,
        profile: str = "",
        config: Mapping[str, Any] | None = None,
        session_id: str = "",
        audit_logger: Any = None,
        registry: Mapping[str, HookSpec] | None = None,
        registry_path: str | None = None,
        trusted_uid: int | None = None,
    ) -> "HookRunner":
        """按 Profile 配置构造执行器 · Build the runner from merged config.

        Raises:
            HookConfigError: 配置非法（``hooks.enabled=true`` 时**不静默降级**）。
        """
        plan = resolve_hook_plan(
            config,
            registry=registry,
            registry_path=registry_path,
            trusted_uid=trusted_uid,
        )
        runner = cls(
            plan,
            profile=profile,
            session_id=session_id,
            cwd=_resolve_hook_cwd(profile, config),
            audit_logger=audit_logger,
        )
        if runner.enabled:
            print(
                f"[hooks] 🪝 profile={runner.profile or '-'} {plan.describe()} "
                f"cwd={runner.cwd or '-'}",
                flush=True,
            )
        return runner

    # -- 状态 · state ----------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self.plan.enabled and (self.plan.pre or self.plan.post))

    # -- 事件 · events ---------------------------------------------------

    async def pre_tool_call(
        self,
        *,
        tool_name: str,
        tool_input: Mapping[str, Any] | None,
        turn: int = 0,
        call_id: str = "",
    ) -> HookDecision:
        """工具执行前守卫 · Guard before ``registry.execute``.

        Never raises: 任何内部异常都按该 Hook 的 ``fail_closed`` 语义翻译成裁决。
        """
        if not self.enabled or not self.plan.pre:
            return HookDecision(action="allow")

        args_digest = digest_value(dict(tool_input or {}))
        for binding in self.plan.pre:
            if not binding.matches(tool_name):
                continue
            spec = binding.spec
            payload = {
                "event": PRE_TOOL_CALL,
                "profile": self.profile,
                "session_id": self.session_id,
                "call_id": call_id,
                "turn": turn,
                "cwd": self.cwd or "",
                "tool_name": tool_name,
                "tool_input": dict(tool_input or {}),
            }
            try:
                run = await self._run(spec, payload)
            except Exception as exc:  # noqa: BLE001 - 执行器自身异常也必须裁决，不能抛出
                run = HookRun(
                    exit_code=None,
                    stdout="",
                    stderr=str(exc),
                    duration_ms=0.0,
                    status="spawn_error",
                    error_type=type(exc).__name__,
                )

            decision = parse_hook_decision(
                exit_code=run.exit_code,
                stdout=run.stdout,
                fail_closed=spec.fail_closed,
                hook_id=spec.id,
                status=run.status,
                error_type=run.error_type,
            )
            self._audit_hook(
                hook_id=spec.id,
                event=PRE_TOOL_CALL,
                tool_name=tool_name,
                decision=decision.action,
                run=run,
                args_digest=args_digest,
                message=decision.message,
            )
            if decision.action == "block":
                return decision
        return HookDecision(action="allow")

    async def post_tool_call(
        self,
        *,
        tool_name: str,
        tool_input: Mapping[str, Any] | None,
        result: Any = "",
        duration_ms: float = 0.0,
        status: str = "ok",
        error_type: str = "",
        turn: int = 0,
        call_id: str = "",
    ) -> None:
        """工具执行后审计 · Observation tap after ``registry.execute``.

        返回值被忽略，失败**永远 fail open**：任何异常都只打印告警，绝不改变
        工具结果，也绝不中断循环。
        """
        if not self.enabled or not self.plan.post:
            return

        payload_base = {
            "event": POST_TOOL_CALL,
            "profile": self.profile,
            "session_id": self.session_id,
            "call_id": call_id,
            "turn": turn,
            "cwd": self.cwd or "",
            "tool_name": tool_name,
            "status": status,
            "duration_ms": round(float(duration_ms), 3),
            "args_digest": digest_value(dict(tool_input or {})),
            "result_digest": digest_value(result),
            "error_type": error_type,
        }
        for binding in self.plan.post:
            if not binding.matches(tool_name):
                continue
            try:
                run = await self._run(binding.spec, payload_base)
            except Exception as exc:  # noqa: BLE001 - 审计失败绝不冒泡
                run = HookRun(
                    exit_code=None,
                    stdout="",
                    stderr=str(exc),
                    duration_ms=0.0,
                    status="spawn_error",
                    error_type=type(exc).__name__,
                )
            try:
                self._audit_hook(
                    hook_id=binding.spec.id,
                    event=POST_TOOL_CALL,
                    tool_name=tool_name,
                    decision="",
                    run=run,
                    args_digest=payload_base["args_digest"],
                    result_digest=payload_base["result_digest"],
                    message="",
                )
            except Exception as exc:  # pragma: no cover - 审计层兜底
                print(f"[hooks] ⚠️ post hook audit failed: {exc}", flush=True)

    # -- 子进程 · subprocess --------------------------------------------

    async def _run(self, spec: HookSpec, payload: Mapping[str, Any]) -> HookRun:
        """执行一个 Hook 子进程 · Run one hook, bounded and group-killed."""
        env = {key: os.environ[key] for key in _ENV_ALLOWLIST if key in os.environ}
        env["SHEPHERD_PROFILE"] = self.profile
        env["SHEPHERD_HOOK_ID"] = spec.id
        env["SHEPHERD_HOOK_EVENT"] = spec.event
        data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")

        started = time.time()
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "start_new_session": True,
            "env": env,
        }
        if self.cwd and os.path.isdir(self.cwd):
            kwargs["cwd"] = self.cwd

        try:
            process = await asyncio.create_subprocess_exec(*spec.command, **kwargs)
        except OSError as exc:
            return HookRun(
                exit_code=None,
                stdout="",
                stderr=str(exc),
                duration_ms=(time.time() - started) * 1000,
                status="spawn_error",
                error_type=type(exc).__name__,
            )

        box: dict[str, bytes] = {}
        try:
            await asyncio.wait_for(
                self._pump(process, data, box), timeout=spec.timeout_ms / 1000.0
            )
        except (asyncio.TimeoutError, TimeoutError):
            await self._kill_group(process)
            return HookRun(
                exit_code=None,
                stdout="",
                stderr="",
                duration_ms=(time.time() - started) * 1000,
                status="timeout",
                error_type="timeout",
            )
        except Exception as exc:  # noqa: BLE001 - 读管道失败同样按 spawn 级失败处理
            await self._kill_group(process)
            return HookRun(
                exit_code=None,
                stdout="",
                stderr=str(exc),
                duration_ms=(time.time() - started) * 1000,
                status="spawn_error",
                error_type=type(exc).__name__,
            )

        return HookRun(
            exit_code=process.returncode,
            stdout=box.get("out", b"").decode("utf-8", "replace"),
            stderr=box.get("err", b"").decode("utf-8", "replace"),
            duration_ms=(time.time() - started) * 1000,
        )

    async def _pump(self, process: Any, data: bytes, box: dict[str, bytes]) -> None:
        """写 stdin + 有界读 stdout/stderr + 等退出 · Pump and collect bounded output."""
        out_task = asyncio.ensure_future(_read_bounded(process.stdout, MAX_STDOUT_BYTES))
        err_task = asyncio.ensure_future(_read_bounded(process.stderr, MAX_STDERR_BYTES))
        try:
            try:
                if data:
                    process.stdin.write(data)
                    await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            try:
                process.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            await process.wait()
            box["out"] = await out_task
            box["err"] = await err_task
        finally:
            for task in (out_task, err_task):
                if not task.done():
                    task.cancel()

    @staticmethod
    async def _kill_group(process: Any) -> None:
        """杀掉**整个进程组**（不只父进程）· Kill the whole process group."""
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:  # pragma: no cover
                    pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except (asyncio.TimeoutError, TimeoutError):  # pragma: no cover - 极端卡死
            pass

    # -- 审计 · audit ----------------------------------------------------

    def _audit_hook(
        self,
        *,
        hook_id: str,
        event: str,
        tool_name: str,
        decision: str,
        run: HookRun,
        args_digest: str = "",
        result_digest: str = "",
        message: str = "",
    ) -> None:
        """写 ``hook_audit`` —— 只写元数据与摘要，绝不写参数/结果原文."""
        if self._audit is None:
            return
        preview = _truncate((message or "").strip(), MAX_MESSAGE_PREVIEW_CHARS)
        status = run.status if run.status != "ok" else ("ok" if run.exit_code in (0, 2) else "non_zero_exit")
        try:
            self._audit.log_hook(
                session_id=self.session_id,
                profile=self.profile,
                hook_id=hook_id,
                event=event,
                tool_name=tool_name,
                decision=decision,
                status=status,
                exit_code=run.exit_code,
                duration_ms=round(float(run.duration_ms), 3),
                args_digest=args_digest,
                result_digest=result_digest,
                error_type=run.error_type,
                message_preview=preview,
            )
        except Exception as exc:  # noqa: BLE001 - 审计坏了不得改变裁决
            print(
                f"[hooks] ⚠️ hook audit write failed ({hook_id}): {exc}",
                flush=True,
            )


async def _read_bounded(stream: Any, limit: int) -> bytes:
    """读到 EOF，但只保留前 ``limit`` 字节 · Read to EOF, keep at most ``limit``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        if total < limit:
            keep = chunk[: limit - total]
            chunks.append(keep)
            total += len(keep)
    return b"".join(chunks)


def _resolve_hook_cwd(profile: str, config: Mapping[str, Any] | None) -> str | None:
    """Hook 的工作目录 = Profile 工作区（不存在就不传 cwd）· Hook cwd."""
    candidate = ""
    workspace = (config or {}).get("workspace")
    if isinstance(workspace, Mapping):
        value = workspace.get("path")
        if isinstance(value, str) and value:
            candidate = os.path.expanduser(value)
    if not candidate and profile:
        candidate = get_workspace_path(profile)
    if candidate and os.path.isdir(candidate):
        return candidate
    return None
