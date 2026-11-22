#!/usr/bin/env python3
"""校验网页端工具行词表是否与内核（图标 / 短名）一致。

内核侧两个真源：
  * ``src/shepherd/gateway/status.py`` 的 ``TOOL_ICONS`` —— 图标
  * ``locales/zh.yaml`` 的 ``tool.label.*`` —— 短名

网页侧：``ui/app.js`` 里的 ``TOOL_META``（扩展壳与嵌入窗共用）。

用法::

    python3 scripts/check_tool_labels.py --ui ../extensions/web/ui/app.js

任一项不一致即返回 1，并把差异逐条打出来。只比内核登记过的工具：
网页端可以多出 Hermes 独有的工具（vision_analyze 等），不算错。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def kernel_icons() -> dict[str, str]:
    src = (ROOT / "src/shepherd/gateway/status.py").read_text(encoding="utf-8")
    block = re.search(r"TOOL_ICONS: dict\[str, str\] = \{(.*?)\n\}", src, re.S)
    if not block:
        raise SystemExit("内核里找不到 TOOL_ICONS")
    return dict(re.findall(r'"([a-z0-9_]+)":\s*"([^"]+)"', block.group(1)))


def kernel_labels() -> dict[str, str]:
    lines = (ROOT / "locales/zh.yaml").read_text(encoding="utf-8").splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("  label:"))
    out: dict[str, str] = {}
    for line in lines[start + 1:]:
        if line.strip().startswith("#"):
            continue
        if line.startswith("    ") and ":" in line:
            key, _, value = line.partition(":")
            out[key.strip()] = value.strip().strip('"')
        elif line.strip():
            break
    return out


def web_meta(path: Path) -> dict[str, tuple[str, str]]:
    src = path.read_text(encoding="utf-8")
    start = src.index("const TOOL_META = {")
    end = src.index("\n};", start)
    pairs = re.findall(
        r"([a-z0-9_]+):\s*\{\s*icon:\s*'([^']+)',\s*label:\s*'([^']+)'\s*\}", src[start:end]
    )
    return {tool: (icon, label) for tool, icon, label in pairs}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui", required=True, help="网页端 ui/app.js 的路径")
    args = parser.parse_args()

    web = web_meta(Path(args.ui))
    icons = kernel_icons()
    labels = kernel_labels()

    problems = 0
    for tool, icon in sorted(icons.items()):
        if tool not in web:
            print(f"缺登记  {tool:<18} 图标={icon} 短名={labels.get(tool, '?')}")
            problems += 1
            continue
        got_icon, got_label = web[tool]
        if got_icon != icon:
            print(f"图标不符 {tool:<18} 内核={icon} 网页={got_icon}")
            problems += 1
        want_label = labels.get(tool)
        if want_label and got_label != want_label:
            print(f"短名不符 {tool:<18} 内核={want_label} 网页={got_label}")
            problems += 1

    print(f"内核登记 {len(icons)} 个工具 · 网页登记 {len(web)} 条 · 差异 {problems}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
