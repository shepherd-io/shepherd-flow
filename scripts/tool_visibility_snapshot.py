#!/usr/bin/env python3
"""工具可见面快照 / 对拍 · Tool-visibility snapshot & pairing gate.

为什么是**脚本**而不是提交进仓库的测试数据：快照里是**实例 Profile 的名字**，
开源仓库不该出现内部实例名（``tests/test_tool_visibility.py`` 里那条 opt-in
用例也是同一个理由）。所以快照落在实例自己的数据目录，随实例走。

用法：

    python scripts/tool_visibility_snapshot.py --write      # 记录当前可见面
    python scripts/tool_visibility_snapshot.py --check      # 与快照逐条比对
    python scripts/tool_visibility_snapshot.py --check \
        --allow-loss muyangren:terminal                     # 显式认过的减少

判据（与测试同源）：

- **新增可见工具 = 硬失败**（凭空多出一个能力面，正是要防的那类事故）
- **减少**必须逐个显式认过（``--allow-loss``），否则也是失败
- 快照缺失 ⇒ 退出码 2（先 ``--write``，不要把「没有基线」当成「通过」）

默认快照路径：``$SHEPHERD_HOME/data/tool-visibility-snapshot.json``
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from shepherd.config_loader import load_profile_config
from shepherd.core.loop import _apply_tool_visibility, _build_registry


def _shepherd_home() -> Path:
    env = os.environ.get("SHEPHERD_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    try:
        from shepherd import paths

        getter = getattr(paths, "get_shepherd_home", None)
        if callable(getter):
            return Path(getter()).expanduser().resolve()
    except Exception:  # noqa: BLE001 — 退回 HOME 推导，与 CLI 同口径
        pass
    return (Path.home() / ".shepherd").resolve()


def collect(home: Path) -> dict[str, list[str]]:
    """逐 Profile 算出可见工具名（排序后）· Visible tool names per profile."""
    profiles_dir = home / "profiles"
    out: dict[str, list[str]] = {}
    for entry in sorted(profiles_dir.iterdir() if profiles_dir.is_dir() else []):
        if not (entry / "profile.yaml").is_file():
            continue
        cfg = load_profile_config(entry.name, base_dir=str(home))
        registry = _apply_tool_visibility(_build_registry(), cfg, profile=entry.name)
        out[entry.name] = sorted(str(t["name"]) for t in registry.tool_defs())
    return out


def _parse_allow_loss(items: list[str]) -> dict[str, set[str]]:
    allowed: dict[str, set[str]] = {}
    for raw in items:
        profile, _, tool = raw.partition(":")
        if not profile or not tool:
            raise SystemExit(f"--allow-loss 需要 profile:tool 形状，得到 {raw!r}")
        allowed.setdefault(profile, set()).add(tool)
    return allowed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--write", action="store_true", help="把当前可见面写成快照")
    g.add_argument("--check", action="store_true", help="与快照逐条比对")
    ap.add_argument("--snapshot", default="", help="快照路径（默认 $SHEPHERD_HOME/data/…）")
    ap.add_argument("--allow-loss", action="append", default=[], metavar="PROFILE:TOOL")
    args = ap.parse_args()

    home = _shepherd_home()
    path = Path(args.snapshot).expanduser() if args.snapshot else home / "data" / "tool-visibility-snapshot.json"

    if args.write:
        data = collect(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"✅ 已写入 {path}（{len(data)} 份 profile，共 {sum(len(v) for v in data.values())} 条可见项）")
        return 0

    if not path.is_file():
        print(f"✗ 快照不存在：{path}\n  先跑 --write 建立基线，不要把「没有基线」当成「通过」", file=sys.stderr)
        return 2

    snapshot = json.loads(path.read_text(encoding="utf-8"))
    actual = collect(home)
    allowed = _parse_allow_loss(args.allow_loss)
    failed = False

    for profile in sorted(set(snapshot) | set(actual)):
        expected = set(snapshot.get(profile, []))
        got = set(actual.get(profile, []))
        gained = sorted(got - expected)
        lost = sorted(expected - got)
        if gained:
            print(f"✗ {profile}: 凭空多出 {gained}", file=sys.stderr)
            failed = True
        permitted = allowed.get(profile, set())
        if not set(lost) <= permitted:
            print(f"✗ {profile}: 少了 {lost}（只认过 {sorted(permitted)}）", file=sys.stderr)
            failed = True
        elif lost:
            print(f"· {profile}: 已认过的减少 {lost}")

    if failed:
        return 1
    print(f"✅ 可见面与快照一致（{len(actual)} 份 profile）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
