#!/usr/bin/env python3
"""生成配置事实表 · Generate ``docs/design/configuration-facts.md``.

用法::

    python3 scripts/gen-config-table.py            # 写文件
    python3 scripts/gen-config-table.py --check    # 只比对（CI；不一致 exit 1）
    python3 scripts/gen-config-table.py --stdout   # 打到标准输出

纪律（``docs/design/configuration.md`` §2.1）:

- **表是构建产物，不手改**。改完代码重跑本脚本；CI 跑 ``--check``
  （等价「重新生成后 ``git diff --exit-code`` 必须为空」）。
- 默认值列只有一个来源：``config_loader.DEFAULT_CONFIG``（schema 不存值）。
- 消费者列只有一个来源：``config_consumers.scan_consumers()`` 的 AST 扫描
  （人工登记行号必然漂移）。
- 生效时机 / writable_by / 备注来自 ``CONFIG_SCHEMA``。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from shepherd.config_consumers import scan_consumers
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.profile_cli.facts import (
    default_value,
    format_value,
    is_dead,
    schema_version,
)

OUTPUT = REPO / "docs" / "design" / "configuration-facts.md"

#: 消费者列每行最多列几个读取点（其余折叠成「另 N 处」）· Max refs per cell.
MAX_REFS = 4


def _cell(value: Any) -> str:
    """表格单元格：管道符与换行必须转义，否则整张表会错列."""
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _default_cell(key: str) -> str:
    found, value = default_value(key)
    if not found:
        return "—"
    return format_value(value)


def _refs_cell(key: str, scan, dead: bool) -> str:
    refs = scan.refs_for(key)
    if refs:
        shown = ", ".join(refs[:MAX_REFS])
        if len(refs) > MAX_REFS:
            shown += f"（另 {len(refs) - MAX_REFS} 处）"
        return shown
    if scan.is_dynamic(key):
        return "（块级变量键动态读取，无精确行号）"
    if dead:
        return "**—（无消费者）**"
    return "—"


def _reload_cell(spec) -> str:
    if spec.reload == "process" and spec.processes:
        return f"process（{', '.join(spec.processes)}）"
    return spec.reload


def render() -> str:
    scan = scan_consumers(REPO / "src" / "shepherd")
    keys = sorted(CONFIG_SCHEMA)
    dead = [key for key in keys if is_dead(key, tuple(scan.refs_for(key)), scan)]
    alive = [key for key in keys if key not in dead]

    lines: list[str] = []
    lines.append("# 配置事实表")
    lines.append("")
    lines.append(
        "> **生成物 · 请勿手改** —— `python3 scripts/gen-config-table.py`。"
        f"schema_version = `{schema_version()}`。"
    )
    lines.append(">")
    lines.append(
        "> 重新生成后 `git diff --exit-code` 必须为空（表与代码不同步就是红的）。"
        "缺省值列取自 `config_loader.DEFAULT_CONFIG`（唯一真源）；"
        "消费者列由 AST 扫描得出（`src/shepherd/config_consumers.py`）。"
    )
    lines.append("")
    lines.append("## 摘要")
    lines.append("")
    lines.append(f"- 扫描文件: {scan.files_scanned}（`src/shepherd/**/*.py`，不含 `profile_cli/`——展示层不是消费者）")
    lines.append(f"- 登记键: {len(keys)}（有消费者 {len(alive)} / 死键 {len(dead)}）")
    lines.append(
        "- 判据: 某键没有读取点、也不在「块级变量键」的读取范围内 ⇒ 死键；"
        "豁免命名空间（`providers.*` / `profile.*` / `deployment.<platform>.*` / `custom.*` / `x-*`）"
        "按动态键查找，扫描看不见消费者 ⇒ **不判死**"
    )
    lines.append("")
    lines.append("## 键事实")
    lines.append("")
    header = "| 键 | 类型 | 默认值 | 消费者（文件:行） | 生效时机 | writable_by | 备注 |"
    lines.append(header)
    lines.append("|---|---|---|---|---|---|---|")
    for key in keys:
        spec = CONFIG_SCHEMA[key]
        lines.append(
            "| `{}` | {} | {} | {} | {} | {} | {} |".format(
                _cell(key),
                _cell("|".join(spec.types)),
                _cell(_default_cell(key)),
                _cell(_refs_cell(key, scan, key in dead)),
                _cell(_reload_cell(spec)),
                _cell(spec.writable_by),
                _cell(spec.note),
            )
        )
    lines.append("")

    lines.append("## 死键（无消费者，改了不生效）")
    lines.append("")
    if dead:
        lines.append("| 键 | 默认值 | 生效时机（声明值，实际不生效） | 备注 |")
        lines.append("|---|---|---|---|")
        for key in dead:
            spec = CONFIG_SCHEMA[key]
            lines.append(
                "| `{}` | {} | {} | {} |".format(
                    _cell(key),
                    _cell(_default_cell(key)),
                    _cell(_reload_cell(spec)),
                    _cell(
                        (spec.note or "—")
                        + ("；块级变量键读取，不能判死" if scan.is_dynamic(key) else "")
                    ),
                )
            )
    else:
        lines.append("（无）")
    lines.append("")
    lines.append(
        "> 死键是本版本的事实，不是判决：接线（消费点落地）后重跑本脚本，它们会自己离开这一段。"
        "实例级的「未知键」不在本表（那取决于实例配置），用 `shepherd profile get <id> --all` 看。"
    )
    lines.append("")

    process_keys = [key for key in keys if CONFIG_SCHEMA[key].reload == "process"]
    lines.append("## 进程矩阵")
    lines.append("")
    if process_keys:
        lines.append("| 键 | 生效进程 |")
        lines.append("|---|---|")
        for key in process_keys:
            spec = CONFIG_SCHEMA[key]
            lines.append(
                f"| `{_cell(key)}` | {_cell(', '.join(spec.processes or ()))} |"
            )
    else:
        lines.append("（本版没有声明 `processes` 的键：`process` 态暂无成员）")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the config facts table")
    parser.add_argument("--check", action="store_true", help="只比对，不写（CI 用）")
    parser.add_argument("--stdout", action="store_true", help="打到标准输出，不写文件")
    args = parser.parse_args(argv)

    text = render()
    if args.stdout:
        sys.stdout.write(text)
        return 0

    current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.is_file() else ""
    if args.check:
        if current != text:
            print(
                f"✗ {OUTPUT.relative_to(REPO)} 与代码不同步 —— "
                "跑 `python3 scripts/gen-config-table.py` 重新生成（表是构建产物）",
                file=sys.stderr,
            )
            return 1
        print(f"✓ {OUTPUT.relative_to(REPO)} 与代码同步")
        return 0

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"✓ 写入 {OUTPUT.relative_to(REPO)}（{len(text.splitlines())} 行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
