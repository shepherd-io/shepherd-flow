#!/usr/bin/env python3
"""配置迁移 v2 · Migrate ``model.compress_threshold`` → ``context.compression.threshold``.

背景（``docs/design/configuration.md`` §2.3）
    压缩阈值的新真源是 ``context.compression.threshold``；旧键
    ``model.compress_threshold`` 降级为**只读别名**（读兼容 + ``validate`` 报
    ``DEPRECATED_KEY``）。本脚本把存量 profile 的旧键搬到新键上 —— **同值、零行为变化**。

纪律
    1. **只搬这一个键**：绝不自动改任何现有 ``model.context_length``（窗口是模型属性，
       改了就是替部署者做决定）。
    2. **文本级最小 diff**：走 ``profile_cli.yaml_edit``（区间替换 / 整行删除），
       注释与键序逐字不变；写完全文回读比对，结构不符**不落盘**。
    3. **冲突不猜**：新旧键都存在且取值不同 ⇒ 报冲突并跳过该 profile（等人拍），
       不做「以哪个为准」的推断。
    4. ``--dry-run`` 打印逐 profile 的 diff；``--apply`` 才写盘，写前留
       ``profile.yaml.bak.<ts>``（与 ``profile set`` 同款备份习惯）。

用法::

    python3 scripts/migrate-config-v2.py --dry-run
    python3 scripts/migrate-config-v2.py --dry-run --profile <profile-id>
    python3 scripts/migrate-config-v2.py --apply

退出码：``0`` 全部处理完（含「无需迁移」）/ ``2`` 有冲突或写失败（需要人看）。
"""

from __future__ import annotations

import argparse
import difflib
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from shepherd.profile_cli.yaml_edit import EditRefused, delete_path, set_path  # noqa: E402

#: 旧键 · The deprecated alias.
LEGACY_PATH: tuple[str, ...] = ("model", "compress_threshold")
#: 新键 · The new home of the same number.
NEW_PATH: tuple[str, ...] = ("context", "compression", "threshold")

NOOP = "无需迁移"
MIGRATED = "已迁移"
CONFLICT = "冲突（新旧键取値不同，需人工裁定）"
FAILED = "失败"


@dataclass
class ProfilePlan:
    """一个 profile 的迁移计划 · What would happen to one profile."""

    profile: str
    path: Path
    status: str
    old_text: str = ""
    new_text: str = ""
    detail: str = ""

    def diff(self) -> str:
        """逐行 diff（dry-run 上屏用）· Unified diff for humans."""
        if self.old_text == self.new_text:
            return ""
        return "".join(
            difflib.unified_diff(
                self.old_text.splitlines(keepends=True),
                self.new_text.splitlines(keepends=True),
                fromfile=str(self.path),
                tofile=str(self.path),
                n=2,
            )
        )


def _get(data: Any, path: tuple[str, ...]) -> tuple[bool, Any]:
    """按路径取值 · Resolve a path, returning ``(found, value)``."""
    current = data
    for segment in path:
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def plan_profile(profile_dir: Path) -> ProfilePlan:
    """算出单个 profile 的迁移计划（**不写盘**）· Plan one profile (no writes)."""
    path = profile_dir / "profile.yaml"
    plan = ProfilePlan(profile=profile_dir.name, path=path, status=NOOP)
    if not path.is_file():
        plan.status = NOOP
        plan.detail = "没有 profile.yaml（不是身份目录）"
        return plan

    old_text = path.read_text(encoding="utf-8")
    plan.old_text = plan.new_text = old_text
    try:
        data = yaml.safe_load(old_text) or {}
    except yaml.YAMLError as exc:
        plan.status = FAILED
        plan.detail = f"YAML 解析失败：{exc}".splitlines()[0]
        return plan
    if not isinstance(data, dict):
        plan.status = FAILED
        plan.detail = "顶层不是对象"
        return plan

    found_legacy, legacy_value = _get(data, LEGACY_PATH)
    if not found_legacy:
        return plan
    if isinstance(legacy_value, bool) or not isinstance(legacy_value, (int, float)):
        plan.status = FAILED
        plan.detail = f"旧键取值不是数字：{legacy_value!r}"
        return plan

    found_new, new_value = _get(data, NEW_PATH)
    if found_new and new_value is not None and float(new_value) != float(legacy_value):
        plan.status = CONFLICT
        plan.detail = f"旧键 {legacy_value} ≠ 新键 {new_value}"
        return plan

    try:
        text = old_text
        if not found_new or new_value is None:
            text = set_path(text, NEW_PATH, legacy_value)
        text = delete_path(text, LEGACY_PATH)
    except EditRefused as exc:
        plan.status = FAILED
        plan.detail = str(exc)
        return plan

    plan.status = MIGRATED
    plan.new_text = text
    plan.detail = f"model.compress_threshold {legacy_value} → context.compression.threshold"
    return plan


def _expected_after(old_text: str, legacy_value: Any) -> dict:
    """「旧文档 − 旧键 + 新键」的预期结构 · Expected structure after migration."""
    data = yaml.safe_load(old_text) or {}
    model = data.get("model") or {}
    model.pop("compress_threshold", None)
    data["model"] = model
    context = data.setdefault("context", {})
    compression = context.setdefault("compression", {})
    compression["threshold"] = legacy_value
    return data


def apply_plan(plan: ProfilePlan) -> None:
    """落盘（备份 → tmp → fsync → replace）· Write the migrated file safely."""
    old_data = yaml.safe_load(plan.old_text) or {}
    _found, legacy_value = _get(old_data, LEGACY_PATH)
    expected = _expected_after(plan.old_text, legacy_value)

    actual = yaml.safe_load(plan.new_text) or {}
    if actual != expected:
        plan.status = FAILED
        plan.detail = "回读结构与预期不一致（内部错误，未落盘）"
        return

    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = plan.path.with_name(f"{plan.path.name}.bak.{stamp}")
    backup.write_bytes(plan.path.read_bytes())

    tmp = plan.path.with_name(f"{plan.path.name}.tmp.{os.getpid()}")
    tmp.write_text(plan.new_text, encoding="utf-8")
    with open(tmp, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(tmp, plan.path)
    plan.detail += f"（备份 {backup.name}）"


def discover(base: Path) -> list[Path]:
    """枚举身份目录（``profiles/*/profile.yaml`` 存在者）· Identity dirs."""
    profiles = base / "profiles"
    if not profiles.is_dir():
        return []
    return sorted(
        path for path in profiles.iterdir() if path.is_dir() and (path / "profile.yaml").is_file()
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="迁移 model.compress_threshold → context.compression.threshold（同值）"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只打印计划与 diff，不写盘")
    mode.add_argument("--apply", action="store_true", help="写盘（留 .bak.<ts> 备份）")
    parser.add_argument(
        "--base",
        default=os.environ.get("SHEPHERD_HOME") or os.path.expanduser("~/.shepherd"),
        help="实例目录（默认 $SHEPHERD_HOME 或 ~/.shepherd）",
    )
    parser.add_argument("--profile", default="", help="只处理一个 profile（默认全部）")
    args = parser.parse_args(argv)

    base = Path(os.path.expanduser(args.base))
    targets = discover(base)
    if args.profile:
        targets = [path for path in targets if path.name == args.profile]
    if not targets:
        print(f"没有找到 profile（base={base}）")
        return 0

    plans = [plan_profile(path) for path in targets]
    for plan in plans:
        if args.apply and plan.status == MIGRATED:
            apply_plan(plan)

    counts = {MIGRATED: 0, NOOP: 0, CONFLICT: 0, FAILED: 0}
    written = 0
    for plan in plans:
        counts[plan.status] = counts.get(plan.status, 0) + 1
        print(f"[{plan.status}] {plan.profile} —— {plan.detail}")
        if plan.status == MIGRATED:
            if "备份" in plan.detail:
                written += 1
            elif not args.apply:
                text = plan.diff()
                if text:
                    print(text, end="" if text.endswith("\n") else "\n")

    print()
    if args.apply:
        print(f"已写入 {written} 个 profile（计划迁移 {counts.get(MIGRATED, 0)} 个）")
    else:
        print(f"dry-run：计划迁移 {counts.get(MIGRATED, 0)} 个（加 --apply 落盘）")

    if counts.get(CONFLICT) or counts.get(FAILED):
        print("⚠ 有冲突或失败 —— 这几份需要人工裁定（脚本不猜）")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
