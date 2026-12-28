"""``shepherd profile validate`` —— 配置校验（文件为准）+ registry 卫生（派生索引）.

口径（``docs/design/configuration.md`` §2.1）：

1. **枚举源是文件系统**：``profiles/<id>/profile.yaml`` 存在 ⇒ 这是身份 ⇒ 逐个校验。
   registry **不是**枚举源 —— 它是派生索引，与文件长期不同步（真实实例里 7 个有配置
   的 Profile 全部没登记，唯一的登记是一条没有配置的 orphan ``chuyang``）。以 registry
   枚举时 ``--all`` 只会看到那条 orphan，真 profile 一个都校不到。
2. **两段输出、互不牵连**：上面是「每 profile 一行」的配置校验结论；下面是 registry
   卫生（``orphans`` 有登记无配置 / ``unmanaged`` 有配置无登记）。登记落后不是「这份
   配置错」，所以**不参与退出码** —— 否则真实实例上 ``--all`` 恒红，人就会开始忽略它。
3. **全量收集，不首错即停**：一份 profile 坏了，其余仍然校完再给结论 —— 修配置的人要
   一次看到全部问题，而不是修一个跑一次。
4. **``--strict`` 只收紧配置面**（warning ⇒ 失败，沿用 §2.1「``--strict`` 升为 error」
   的既有约定），**不**把 registry 卫生并入结论：给「登记落后」另发明一个失败档，会让
   同一个 ``--strict`` 在两段里有两种含义。

退出码：全部真 profile 通过 ⇒ ``0``；任一真 profile 有 error（或 ``--strict`` 下的
warning）⇒ ``2``；仅存在 orphans / unmanaged ⇒ ``0`` + warning + 指路 ``registry sync``。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

import yaml

from .. import profile_files as fs
from ..config_loader import EnvOverrideError, load_profile_config_with_origin
from ..config_validator import ValidationError, validate_config
from ..context.window import declared_config_paths
from .registry_sync import read_registry_records

EXIT_OK = 0
EXIT_BAD = 2

MARK_OK = "✓"
MARK_WARN = "⚠"
MARK_BAD = "✗"

#: registry 卫生的指路命令（只读计划；本命令从不写盘）
SYNC_HINT = "shepherd profile registry sync --dry-run"


# ── 单个 profile 的校验结论 ───────────────────────────────────────


@dataclass
class ProfileResult:
    """一个 profile 的校验结果 · Outcome of validating one profile."""

    id: str
    issues: list[ValidationError] = field(default_factory=list)
    #: 载入阶段就失败时的代码（``FILE_MISSING`` / ``YAML_PARSE_ERROR`` / …）；None = 载入成功
    load_error: str | None = None
    load_detail: str = ""

    @property
    def errors(self) -> list[ValidationError]:
        return [item for item in self.issues if item.severity == "error"]

    @property
    def warnings(self) -> list[ValidationError]:
        return [item for item in self.issues if item.severity == "warning"]

    def failed(self, strict: bool) -> bool:
        """是否算「这份配置不通过」· Does this profile fail (exit 2)?

        ``strict`` 只升级**配置面**的 warning；载入失败永远是失败。
        """
        if self.load_error is not None:
            return True
        if self.errors:
            return True
        return strict and bool(self.warnings)


def validate_profile(profile_id: str, base_dir: str | None = None) -> ProfileResult:
    """校验单个 profile（**不读 registry**）· Validate one profile from its file.

    载入期的四类失败各自留码，不抛给调用方：枚举一轮时一份坏配置不该中断其余。
    """
    result = ProfileResult(id=profile_id)
    try:
        config, origins = load_profile_config_with_origin(profile_id, base_dir)
    except FileNotFoundError as exc:
        result.load_error, result.load_detail = "FILE_MISSING", str(exc)
        return result
    except yaml.YAMLError as exc:
        result.load_error, result.load_detail = "YAML_PARSE_ERROR", str(exc)
        return result
    except EnvOverrideError as exc:
        result.load_error, result.load_detail = "ENV_OVERRIDE_REJECTED", str(exc)
        return result
    except (AttributeError, TypeError, ValueError) as exc:
        # 顶层不是对象 / 类型错到合并都跑不动 —— 仍归「配置读不了」，不炸整轮
        result.load_error = "CONFIG_UNREADABLE"
        result.load_detail = f"{type(exc).__name__}: {exc}"
        return result

    result.issues = validate_config(config, declared_keys=declared_config_paths(origins))
    return result


# ── registry 卫生（独立一段，不动配置结论） ────────────────────────


@dataclass(frozen=True)
class Hygiene:
    """registry 与文件的偏差 · Drift between the index and the files."""

    orphans: list[str]          # 有登记、无配置
    unmanaged: list[str]        # 有配置、无登记
    records: dict[str, dict]
    readable: bool


def registry_hygiene(base_dir: str | None = None) -> Hygiene:
    """比对「文件里的身份」与「registry 的登记」· Compute index drift."""
    identities = [item.id for item in fs.identity_dirs(base_dir)]
    records = read_registry_records(base_dir)
    if records is None:
        return Hygiene(orphans=[], unmanaged=[], records={}, readable=False)
    identity_set = set(identities)
    return Hygiene(
        orphans=sorted(rid for rid in records if rid not in identity_set),
        unmanaged=sorted(rid for rid in identities if rid not in records),
        records=records,
        readable=True,
    )


# ── 渲染 ─────────────────────────────────────────────────────────


def _first_line(text: str) -> str:
    return (text or "").splitlines()[0] if (text or "").splitlines() else ""


def result_lines(result: ProfileResult, strict: bool) -> list[str]:
    """把一个结论渲染成「一行头 + 每问题一行」· Render one profile's outcome."""
    if result.load_error is not None:
        head = f"  {MARK_BAD} {result.id}: {result.load_error}"
        detail = _first_line(result.load_detail)
        if detail:
            head += f" - {detail}"
        return [head]

    errors, warnings = result.errors, result.warnings
    if errors:
        head = (
            f"  {MARK_BAD} {result.id} 配置校验失败"
            f"（{len(errors)} error, {len(warnings)} warning）"
        )
    elif warnings and strict:
        head = (
            f"  {MARK_BAD} {result.id} 配置校验失败"
            f"（--strict：{len(warnings)} warning 按失败计）"
        )
    elif warnings:
        head = f"  {MARK_WARN} {result.id} 配置校验通过（{len(warnings)} warning）"
    else:
        head = f"  {MARK_OK} {result.id} 配置校验通过"

    lines = [head]
    order = {"error": 0, "warning": 1}
    ordered = sorted(result.issues, key=lambda item: order.get(item.severity, 2))
    for issue in ordered:
        tag = {"error": "ERROR", "warning": "WARNING"}.get(issue.severity, "INFO")
        line = f"      [{tag}] {issue.path}: {issue.code}"
        detail = _first_line(issue.message)
        if detail:
            line += f" — {detail}"
        lines.append(line)
    return lines


def hygiene_lines(hygiene: Hygiene) -> list[str]:
    """registry 卫生段（与上面的配置校验结论**分离**）· Render the index section."""
    lines = ["registry 卫生（登记是派生索引 —— 这一段的结论不计入上面的校验）"]
    if not hygiene.readable:
        lines.append("  registry 读不了 —— 跳过比对（不影响配置校验结论）")
        return lines

    lines.append(f"  orphans {len(hygiene.orphans)} 个（有登记、无配置）:")
    if not hygiene.orphans:
        lines.append("    （无）")
    for rid in hygiene.orphans:
        row = hygiene.records.get(rid) or {}
        name = row.get("name") or "-"
        status = row.get("status") or "-"
        lines.append(f"    - {rid} ({name}, {status}) —— 建议：删登记 或 补 profile.yaml")

    lines.append(f"  unmanaged {len(hygiene.unmanaged)} 个（有配置、无登记）:")
    if not hygiene.unmanaged:
        lines.append("    （无）")
    for rid in hygiene.unmanaged:
        lines.append(f"    - {rid}")

    if hygiene.orphans or hygiene.unmanaged:
        lines.append(
            f"  {MARK_WARN} 登记落后于文件（不是配置错，退出码不受影响）"
            f" —— 看计划：{SYNC_HINT}"
        )
    return lines


# ── 入口 ─────────────────────────────────────────────────────────


def _targets(args, base_dir: str) -> tuple[list[str], str | None]:
    """枚举待校验的 profile —— 给了 id 就只校它，否则以文件系统为准."""
    profile_id = getattr(args, "id", None)
    if profile_id:
        return [profile_id], None
    try:
        return [item.id for item in fs.identity_dirs(base_dir)], None
    except OSError as exc:
        return [], f"读不了 profiles 目录: {exc}"


def run(args) -> int:
    """``shepherd profile validate [id] [--all] [--strict]`` 的入口."""
    base_dir = str(fs.resolve_home(getattr(args, "base_dir", None)))
    strict = bool(getattr(args, "strict", False))
    targets, list_error = _targets(args, base_dir)
    if list_error is not None:
        print(f"Error: {list_error}", file=sys.stderr)
        return EXIT_BAD

    single = bool(getattr(args, "id", None))
    if not single:
        print(
            f"配置校验 · 以 profiles/<id>/profile.yaml 为准"
            f"（共 {len(targets)} 个 · base={base_dir}）"
        )
        print()

    results: list[ProfileResult] = []
    for profile_id in targets:
        result = validate_profile(profile_id, base_dir)
        results.append(result)
        for line in result_lines(result, strict):
            print(line)

    if not single:
        print()
        for line in hygiene_lines(registry_hygiene(base_dir)):
            print(line)
        print()

    failed = [result.id for result in results if result.failed(strict)]
    if failed:
        # 结论走 stdout（与 `list` / `show` 的报表同流）；stderr 只留给「命令本身跑不动」
        print(
            f"{MARK_BAD} {len(failed)}/{len(results)} 个 profile 不通过："
            f"{'、'.join(failed)}"
        )
        return EXIT_BAD

    summary = f"{MARK_OK} {len(results)}/{len(results)} 个 profile 配置校验通过"
    if strict:
        summary += "（--strict）"
    print(summary)
    return EXIT_OK
