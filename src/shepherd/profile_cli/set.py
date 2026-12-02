"""``shepherd profile set`` —— 配置键的**写入面**（最小 diff / 权限三档 / 写前校验）.

设计依据：``docs/design/configuration.md`` §2.2（生效语义）/ §2.4（权限边界）。

七条硬规则（本卡验收）：

1. **只写 L3 原始 ``profile.yaml``**，且是文本级最小 diff（:mod:`yaml_edit`）——
   注释、键序、缩进逐字不变。**不同步 registry**：登记是派生索引，不是第二份真源。
2. **拒绝而不是猜**：anchor / alias / 多文档 / 多行标量 / 重复键 / 覆盖对象 ⇒ 报错
   退出，不写。
3. **权限照 schema 的 ``writable_by`` 查表**，本模块不写 if-else 黑名单：
   ``agent``（普通调参）/ ``human``（能力与成本边界）/ ``none``（凭据、单元路径、
   平台端点）。操作者档位：交互式终端（无 ``SHEPHERD_PROFILE``）= human；
   否则 = agent。
4. **默认只能改自己**：``--profile`` 缺省取 ``$SHEPHERD_PROFILE``；跨 profile 需
   ``--allow-other --reason "…"``、人类在终端（TTY）、并写 ``audit.db``。
   两者都定不出目标 ⇒ 拒绝。
5. **密钥只许写 ``*_env`` 引用**：明文凭据（键名或值形态命中）报错并给出改法
   （值放 ``profile.env``，600）。
6. **写盘前校验**：``_deep_merge`` 到合并视图跑 ``validate_config``，**error ⇒ 不写**
   （文件与备份一个字节都不动）；warning 打印但放行。
7. **原子与并发安全**：``flock`` 打在 ``profile.yaml.lock``（读→校验→写全程持锁），
   同目录 tmp + ``fsync`` + ``os.replace``；备份 ``profile.yaml.bak.<ts>`` 保留最近 10 份。

退出码：``0`` 成功（含 ``--dry-run``）/ ``2`` 拒绝（权限、未知键、校验失败、写冲突）/
``3`` profile 不存在。

Design: docs/design/configuration.md
"""

from __future__ import annotations

import difflib
import fcntl
import json
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..config_loader import EnvOverrideError, _deep_merge, load_profile_config_with_origin
from ..config_schema import CONFIG_SCHEMA, KeySpec, is_exempt, matches_type
from ..config_validator import format_errors, validate_config
from ..deploy.service_unit import resolve_unit_name
from . import filesystem as fs
from . import yaml_edit

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_NO_PROFILE = 3

#: 备份保留份数 · How many ``profile.yaml.bak.<ts>`` files to keep.
BACKUP_KEEP = 10

#: profile id 合法形态（与 ``profile create`` 同一口径）· Profile id pattern.
_PROFILE_ID = re.compile(r"^[a-z][a-z0-9-]*$")

#: 点分键路径 · Dotted key path.
_KEY_PATH = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")

#: 凭据类键名片段 · Credential-ish key fragments.
_CREDENTIAL_WORDS = (
    "token",
    "secret",
    "api_key",
    "apikey",
    "password",
    "passwd",
    "private_key",
    "credential",
)

#: 明文凭据的典型前缀 · Typical plaintext-credential prefixes.
_SECRET_PREFIXES = (
    "sk-",
    "sk_",
    "ghp_",
    "gho_",
    "github_pat_",
    "xoxb-",
    "xoxp-",
    "akia",
    "bearer ",
)


# ── 数据结构 · Data shapes ───────────────────────────────────────────────


@dataclass(frozen=True)
class Assignment:
    """一条已通过权限/取值检查的写入 · One vetted ``key=value`` assignment."""

    path: str
    raw: str
    value: Any
    spec: KeySpec


# ── 入口 · Entry point ──────────────────────────────────────────────────


def run(args) -> int:
    """执行 ``profile set`` · Run the write path. 返回 exit code。"""
    base_dir = args.base_dir
    profile_id = _resolve_target(args)
    if profile_id is None:
        return _refuse(
            "无法确定目标 profile：给 ``--profile <id>``，或设置 ``SHEPHERD_PROFILE``"
        )
    if not _PROFILE_ID.match(profile_id):
        return _refuse(f"profile id 不合法: {profile_id!r}（小写字母开头，仅小写/数字/连字符）")
    if not fs.profile_exists(profile_id, base_dir):
        print(
            f"✗ Profile '{profile_id}' 不存在（{fs.config_path(profile_id, base_dir)} 缺失）"
            " —— 身份判据是 profile.yaml，不是 registry",
            file=sys.stderr,
        )
        return EXIT_NO_PROFILE

    operator = (os.environ.get("SHEPHERD_PROFILE") or "").strip()
    tty = _is_tty()

    # ① 操作者身份闸：非终端 + 无身份 = 匿名调用，拒绝
    if not operator and not tty:
        return _refuse(
            "无法确定操作者身份：非终端调用必须设置 ``SHEPHERD_PROFILE``"
            "（配置写入不接受匿名调用）"
        )

    # ② 跨 profile 闸：--allow-other + --reason + TTY + 审计
    cross = bool(operator) and profile_id != operator
    if cross:
        if not getattr(args, "allow_other", False):
            return _refuse(
                f"跨 profile 写入需要 ``--allow-other --reason \"…\"``"
                f"（当前身份 {operator}，目标 {profile_id}）"
            )
        if not (getattr(args, "reason", "") or "").strip():
            return _refuse("跨 profile 写入必须给出 ``--reason``（一句话说明为什么改别人的配置）")
        if not tty:
            return _refuse("跨 profile 写入需要人类在终端（TTY）：无人值守调用不得改他人配置")

    # ③ 操作者档位（护栏，不是鉴权 —— docs/design/configuration.md §2.4）
    tier = "human" if (not operator and tty) else "agent"

    # ④ 逐条检查：权限三档 + 取值
    assignments: list[Assignment] = []
    problems: list[str] = []
    for item in args.assignments:
        problem_or_assignment = _prepare(item, tier)
        if isinstance(problem_or_assignment, str):
            problems.append(problem_or_assignment)
        else:
            assignments.append(problem_or_assignment)
    if problems:
        for problem in problems:
            print(f"✗ 拒绝写入 · {problem}", file=sys.stderr)
        return EXIT_REFUSED

    cfg_path = Path(str(fs.config_path(profile_id, base_dir)))
    try:
        level = fcntl.LOCK_EX
        with open(str(cfg_path) + ".lock", "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), level)
            try:
                return _apply_locked(
                    cfg_path=cfg_path,
                    profile_id=profile_id,
                    base_dir=base_dir,
                    assignments=assignments,
                    operator=operator,
                    cross=cross,
                    reason=(getattr(args, "reason", "") or "").strip(),
                    dry_run=bool(getattr(args, "dry_run", False)),
                    quiet=bool(getattr(args, "quiet", False)),
                )
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        return _refuse(f"拿不到写锁 / 读不了配置文件：{exc}")


def _resolve_target(args) -> str | None:
    """``--profile`` 优先，缺省取 ``$SHEPHERD_PROFILE``；都没有 ⇒ ``None``."""
    explicit = (getattr(args, "profile", None) or "").strip()
    if explicit:
        return explicit
    env = (os.environ.get("SHEPHERD_PROFILE") or "").strip()
    return env or None


def _is_tty() -> bool:
    """当前进程是否连着终端（「人类在终端」的判据）· Is stdin a TTY?"""
    try:
        return bool(sys.stdin.isatty())
    except Exception:  # noqa: BLE001 - 取不到就当不是终端（fail-closed）
        return False


def _refuse(message: str) -> int:
    print(f"✗ 拒绝写入 · {message}", file=sys.stderr)
    return EXIT_REFUSED


# ── 逐条检查：权限三档 + 取值 · Per-key gating ─────────────────────────


def _prepare(item: str, tier: str) -> Assignment | str:
    """``k=v`` → :class:`Assignment`；不合法 ⇒ 返回**错误文案**（不抛）."""
    if "=" not in item:
        return f"缺少 '='（应为 key=value）: {item!r}"
    path, raw = item.split("=", 1)
    path = path.strip()
    if not path or not _KEY_PATH.match(path):
        return f"键路径不合法: {path!r}（点分键，段内仅字母/数字/_/-）"

    spec = CONFIG_SCHEMA.get(path)
    if spec is None:
        return _unknown_key_message(path, raw.strip())

    # 权限三档 —— 只查 schema，不在本模块写黑名单
    if spec.writable_by == "none":
        return (
            f"「{path}」是 none 档（凭据 / 单元路径 / 平台端点）⇒ 不允许 set。\n"
            f"        {_none_tier_hint(path)}"
        )
    if spec.writable_by == "human" and tier == "agent":
        return (
            f"「{path}」属 human 档（能力与成本边界：模型 / 窗口 / 输出预算 / 工具面 / "
            f"安全档 / 部署）—— agent 身份不得改写；\n"
            f"        请人类在终端执行（交互式调用，不带 SHEPHERD_PROFILE）"
        )

    try:
        value = _coerce(path, raw.strip(), spec)
    except ValueError as exc:
        return f"「{path}」取值不合法：{exc}"
    problem = _check_against_spec(path, value, spec)
    if problem:
        return problem
    return Assignment(path=path, raw=raw.strip(), value=value, spec=spec)


def _none_tier_hint(path: str) -> str:
    """``none`` 档的改法提示 · How to change a ``none``-tier key instead."""
    if _looks_like_credential_key(path):
        ref = path if path.endswith("_env") else f"{path}_env"
        return (
            "凭据只允许以 ``*_env`` **引用**形式出现：值放进 "
            f"``profiles/<id>/profile.env``（600），配置里写 ``{ref}=<变量名>``；"
            "写进 profile.yaml 等于明文入库"
        )
    return "这类键由部署形态决定，请直接编辑 profile.yaml（人工落地，可评审）"


def _unknown_key_message(path: str, raw: str) -> str:
    """未知键分三类给人看（报错文案不能一律「未知键」）.

    顺序（设计复核要求）：**凭据模式先于豁免命名空间** —— ``deployment.flute.flute_token``
    必须被说成「凭据只许写 ``*_env``」，而不是「该命名空间不支持 set」。
    """
    if _looks_like_credential_key(path):
        if path.endswith("_env"):
            return (
                f"「{path}」是凭据引用，但该键不在 schema 声明内 ⇒ 不支持 set；"
                "请直接编辑 profile.yaml"
            )
        ref = f"{path}_env"
        return (
            f"「{path}」是凭据类键 ⇒ 凭据只允许写 ``*_env`` 引用（明文值不入库）。\n"
            f"        改法：写 ``{ref}=<变量名>``，值放进 ``profiles/<id>/profile.env``（600）"
        )
    if _looks_like_secret_value(raw):
        return (
            "值形态像明文凭据（长串、无空白、含字母与数字，或带 sk-/ghp_ 之类前缀）⇒ "
            "拒绝写进 profile.yaml。\n"
            "        改法：把值放进 ``profiles/<id>/profile.env``（600），配置里只写 ``*_env`` 引用"
        )
    if is_exempt(path):
        return (
            f"「{path}」属豁免命名空间（``profile.*`` / ``providers.*`` / "
            "``deployment.<platform>.*`` / ``custom.*`` / ``x-*``）——\n"
            "        该命名空间为动态 / 平台所有，不支持 set；请直接编辑 profile.yaml"
        )
    suggestions = difflib.get_close_matches(path, sorted(CONFIG_SCHEMA), n=3, cutoff=0.6)
    message = f"未知键：{path}（schema 未声明 ⇒ 永远 error，不猜）"
    if suggestions:
        message += "\n        最近似: " + ", ".join(suggestions)
    return message


def _looks_like_credential_key(path: str) -> bool:
    lowered = path.lower()
    return any(word in lowered for word in _CREDENTIAL_WORDS)


def _looks_like_secret_value(raw: str) -> bool:
    """值形态判据（只用于**未知键**的报错分流，故刻意保守）."""
    text = (raw or "").strip()
    if not text:
        return False
    if text.lower().startswith(_SECRET_PREFIXES):
        return True
    if len(text) < 32 or any(ch.isspace() for ch in text):
        return False
    return any(ch.isdigit() for ch in text) and any(ch.isalpha() for ch in text)


def _coerce(path: str, raw: str, spec: KeySpec) -> Any:
    """把命令行字符串按 schema 类型转成配置值 · Coerce the CLI string."""
    types = spec.types
    if "bool" in types:
        lowered = raw.lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        raise ValueError(f"需要布尔值（true/false），当前 {raw!r}")
    if "null" in types and raw.lower() in {"", "null", "none", "~"}:
        return None
    if "int" in types and "float" not in types:
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"需要整数，当前 {raw!r}") from None
    if "float" in types:
        try:
            return float(raw)
        except ValueError:
            raise ValueError(f"需要数字，当前 {raw!r}") from None
    if "list" in types:
        stripped = raw.strip()
        if stripped.startswith("["):
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSON 数组解析失败：{exc}") from None
        else:
            value = [part.strip() for part in stripped.split(",") if part.strip()]
        if not isinstance(value, list):
            raise ValueError("需要列表")
        return value
    if "dict" in types:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON 对象解析失败：{exc}") from None
        if not isinstance(value, dict):
            raise ValueError("需要对象（JSON）")
        return value
    return raw


def _check_against_spec(path: str, value: Any, spec: KeySpec) -> str | None:
    """类型 / 取值闭集 / 数值区间（schema 的 ``type`` / ``enum`` / ``min`` / ``max``）."""
    if not matches_type(value, spec):
        return f"「{path}」类型应为 {'/'.join(spec.types)}，当前 {value!r}"
    if spec.enum is not None and value not in spec.enum:
        allowed = " / ".join(str(item) for item in spec.enum)
        return f"「{path}」只能取 {allowed}，当前 {value!r}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if spec.min is not None and value < spec.min:
            return f"「{path}」不得小于 {spec.min}，当前 {value!r}"
        if spec.max is not None and value > spec.max:
            return f"「{path}」不得大于 {spec.max}，当前 {value!r}"
    return None


# ── 持锁写入 · Locked read → validate → write ───────────────────────────


def _apply_locked(
    *,
    cfg_path: Path,
    profile_id: str,
    base_dir: str,
    assignments: list[Assignment],
    operator: str,
    cross: bool,
    reason: str,
    dry_run: bool,
    quiet: bool,
) -> int:
    """持锁完成「读 → 合并校验 → 文本编辑 → 备份 → 原子替换」。"""
    try:
        original = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _refuse(f"配置文件读不了：{exc}")

    # ① 合并视图 + 来源（L0–L4）—— 校验与「被 L4 覆盖」提示都基于它
    try:
        merged, origins = load_profile_config_with_origin(profile_id, base_dir)
    except EnvOverrideError as exc:
        return _refuse(f"L4 环境变量覆盖无法应用 ⇒ 先修配置本身：\n{exc}")
    except (yaml.YAMLError, ValueError) as exc:
        return _refuse(f"配置读不了（合并视图构建失败）：{exc}")

    patch: dict[str, Any] = {}
    try:
        for assignment in assignments:
            _set_nested(patch, assignment.path, assignment.value)
        candidate = _deep_merge(merged, patch)
        # ``_deep_merge`` 的 null 语义是「保留基值」⇒ 显式置 null 的值再补一次
        for assignment in assignments:
            _set_nested(candidate, assignment.path, assignment.value)
    except ValueError as exc:
        return _refuse(str(exc))

    # ② 写盘前校验：error ⇒ 一个字节都不写（含备份）
    findings = validate_config(candidate)
    errors = [item for item in findings if item.severity == "error"]
    if errors:
        print(format_errors(errors), file=sys.stderr)
        print("✗ 校验未通过 ⇒ 未写入（配置文件与备份均未改动）", file=sys.stderr)
        return EXIT_REFUSED
    warnings = [item for item in findings if item.severity != "error"]
    if warnings:
        print(format_errors(warnings), file=sys.stderr)

    # ③ 文本级最小 diff（所有键算完才落盘：批量 = 一次写、一次校验、一份 diff）
    new_text = original
    try:
        for assignment in assignments:
            new_text = yaml_edit.set_path(
                new_text, assignment.path.split("."), assignment.value
            )
    except yaml_edit.EditRefused as exc:
        return _refuse(str(exc))

    if not quiet:
        _print_diff(original, new_text, profile_id)

    for assignment in assignments:
        chain = origins.get(assignment.path) or []
        if chain and chain[-1][0] == "L4":
            print(
                f"⚠️ {assignment.path} 当前被 L4 {chain[-1][1]} 覆盖 ⇒ "
                "写进 profile.yaml 不会生效",
                file=sys.stderr,
            )

    if dry_run:
        print("（--dry-run：未写入；上面是将会产生的最小 diff）", file=sys.stderr)
        _print_effects(profile_id, base_dir, assignments)
        return EXIT_OK

    # ④ 越权留痕（跨 profile 才写；审计失败不阻断，只喊一声）
    if cross:
        _audit(operator, profile_id, assignments, reason)

    # ⑤ 备份 → 原子替换（同目录 tmp + fsync + os.replace）
    _backup(cfg_path, original)
    _atomic_write(cfg_path, new_text)

    print(f"✓ 已写入 {cfg_path}（{len(assignments)} 个键 · 最小 diff）")
    _print_effects(profile_id, base_dir, assignments)
    return EXIT_OK


def _set_nested(target: dict, dotted: str, value: Any) -> None:
    """在 dict 里按点分路径赋值（中间层不存在则建空对象）."""
    node: dict = target
    segments = dotted.split(".")
    for segment in segments[:-1]:
        child = node.get(segment)
        if child is None:
            child = node[segment] = {}
        if not isinstance(child, dict):
            # 配置形状错误（不是函数入参类型错误）⇒ 与其余取值错误同为 ValueError
            raise ValueError(  # noqa: TRY004
                f"「{segment}」当前不是对象 ⇒ 不能写入子键 {dotted}"
            )
        node = child
    node[segments[-1]] = value


# ── 输出：diff / 生效语义 / 审计 · Reporting ────────────────────────────


def _print_diff(original: str, new_text: str, profile_id: str) -> None:
    """默认把最小 diff 打到 **stderr**（stdout 留给脚本）."""
    diff = difflib.unified_diff(
        original.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"profiles/{profile_id}/profile.yaml (before)",
        tofile=f"profiles/{profile_id}/profile.yaml (after)",
    )
    for line in diff:
        sys.stderr.write(line)
        if not line.endswith("\n"):
            sys.stderr.write("\n")


def _print_effects(profile_id: str, base_dir: str, assignments: list[Assignment]) -> None:
    """生效语义提示 —— 由 schema 的 ``reload`` 算，**不写死**任何单元名."""
    unit, note = resolve_unit_name(profile_id, os.path.expanduser(base_dir))
    if note:
        print(note, file=sys.stderr)
    for assignment in assignments:
        spec = assignment.spec
        if spec.reload == "startup":
            print(
                f"生效: {assignment.path} ⇒ startup，需重启 {unit}"
                f"（shepherd profile restart {profile_id}）",
                file=sys.stderr,
            )
        elif spec.reload == "live":
            print(f"生效: {assignment.path} ⇒ live，写文件即生效（无需重启）", file=sys.stderr)
        elif spec.reload == "process":
            processes = " / ".join(spec.processes or ()) or "（未声明）"
            print(
                f"生效: {assignment.path} ⇒ process，仅对 {processes} 生效",
                file=sys.stderr,
            )
        else:
            print(
                f"生效: {assignment.path} ⇒ never（死键：无消费者，改了不生效）",
                file=sys.stderr,
            )
        if spec.deprecated:
            print(
                f"⚠️ {assignment.path} 已弃用，替代键：{spec.alias_of or '（未给出）'}",
                file=sys.stderr,
            )
    if any(item.path == "model.default" for item in assignments):
        print(
            "注：registry 不随 set 同步（登记是派生索引）—— "
            "registry.model 已过期，profile show 会标 PROFILE_METADATA_STALE",
            file=sys.stderr,
        )


def _audit(
    operator: str, target_profile: str, assignments: list[Assignment], reason: str
) -> None:
    """跨 profile 写入留痕（``audit.db`` 的 ``self_guard_events``）."""
    try:
        from ..security.roles import get_profile_role
        from ..security.self_guard import GuardResult, audit_allow
    except Exception as exc:  # noqa: BLE001 - 导入失败不该阻断写盘
        print(f"⚠️ 审计模块不可用（已继续，但越权留痕缺失）：{exc}", file=sys.stderr)
        return
    keys = ",".join(item.path for item in assignments)
    result = GuardResult(
        category="profile_config",
        decision="allow",
        reason=f"跨 profile 写配置：{reason}｜键: {keys}",
        matched=keys,
        operator=operator,
        operator_role=get_profile_role(operator),
        target_class="profile_config",
    )
    try:
        audit_allow("profile.set", f"profiles/{target_profile}/profile.yaml", result)
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变写入结果
        print(f"⚠️ 审计写入失败（已继续，但越权留痕缺失）：{exc}", file=sys.stderr)


# ── 备份与原子写 · Backup + atomic write ────────────────────────────────


def _backup(cfg_path: Path, original: str) -> None:
    """``profile.yaml.bak.<ts>``（保留最近 ``BACKUP_KEEP`` 份）."""
    stamp = f"{time.strftime('%Y%m%d%H%M%S')}-{time.time_ns():020d}"
    backup = cfg_path.with_name(f"{cfg_path.name}.bak.{stamp}")
    backup.write_text(original, encoding="utf-8")
    _prune_backups(cfg_path)


def _prune_backups(cfg_path: Path) -> None:
    prefix = f"{cfg_path.name}.bak."
    try:
        backups = sorted(
            (
                entry
                for entry in cfg_path.parent.iterdir()
                if entry.name.startswith(prefix)
            ),
            key=lambda entry: entry.name,
            reverse=True,
        )
    except OSError:  # pragma: no cover - 目录读不了只影响清理
        return
    for stale in backups[BACKUP_KEEP:]:
        try:
            stale.unlink()
        except OSError:  # pragma: no cover
            continue


def _atomic_write(cfg_path: Path, text: str) -> None:
    """同目录 tmp → fsync → ``os.replace``（保留原文件权限位）."""
    mode = stat.S_IMODE(cfg_path.stat().st_mode) if cfg_path.exists() else 0o644
    handle_fd, tmp_name = tempfile.mkstemp(
        dir=str(cfg_path.parent), prefix=f"{cfg_path.name}.tmp."
    )
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, cfg_path)
    finally:
        if os.path.exists(tmp_name):  # pragma: no cover - 失败路径清理
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    try:
        dir_fd = os.open(str(cfg_path.parent), os.O_RDONLY)
    except OSError:  # pragma: no cover
        return
    try:
        os.fsync(dir_fd)
    except OSError:  # pragma: no cover
        pass
    finally:
        os.close(dir_fd)


__all__ = ["EXIT_NO_PROFILE", "EXIT_OK", "EXIT_REFUSED", "Assignment", "run"]
