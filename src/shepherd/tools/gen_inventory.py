"""gen_inventory — 框架库存清单生成器 · Framework Inventory Generator.

库存清单（Inventory）是**代码的派生物**（derived artifact）：用 AST 扫描
``src/shepherd/`` 里已经存在的结构化元数据（包 docstring、公开函数/类、
工具定义的 name+description、SKILL.md frontmatter、迁移脚本名），聚合成
一份 Markdown 索引 ``framework-inventory.md``。代码是唯一事实源，代码变了
重跑生成器就得到新投影——不需要 LLM、不需要人工编写/维护，从根因上消除
「静态文档必然过时」的问题。

设计 · Design: docs/design/coding-flow.md（护栏一：Inventory）

用法 · Usage::

    shepherd inventory --refresh                # CLI 入口（默认输出仓库根 framework-inventory.md）
    python -m shepherd.tools.gen_inventory      # 直接运行
    python -m shepherd.tools.gen_inventory --output /tmp/framework-inventory.md

更新机制（三选一，按需组合）:
    1. git post-commit hook —— 脚本 scripts/install-inventory-hook.sh 一键安装，
       每次 commit 后自动重跑（推荐主机制，过时窗口趋近于零）
    2. 手动/定时 —— ``shepherd inventory --refresh``（Agent 或 cron 均可调用）
    3. 使用时校验 —— 读 inventory 时发现与代码不一致（模块找不到等），重跑即得新投影

注：coding-flow 触发（RUN_FLOW）时，框架会自动把**代码地图 compact 摘要**
（``build_compact_summary``，模块名 → 一行职责）拼进流程指令注入模型上下文
（见 ``gateway/flow_enforcer.py::build_flow_instruction``）——触发时对源码实时
计算，不存在过时问题；``shepherd inventory --compact`` 可手动查看同一摘要。
设计文档 §3.1.4（注入点）已于 v2.2 收尾补丁落地。
"""

from __future__ import annotations

import argparse
import ast
import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from ..paths import get_framework_root

# 需要跳过的目录/文件
_SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
_SKIP_FILES = {"__init__.py", "__pycache__"}


@dataclass
class InventoryResult:
    """一次生成的汇总结果 · Summary of one generation run."""

    output_path: str
    timestamp: str
    module_count: int = 0
    tool_count: int = 0
    skill_count: int = 0
    migration_count: int = 0
    runtime_migration_count: int = 0
    lines: int = 0
    modules: list[dict] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    skills: list[dict] = field(default_factory=list)
    migrations: list[str] = field(default_factory=list)
    runtime_migrations: list[str] = field(default_factory=list)


# ── AST 工具函数 · AST helpers ────────────────────────────────────────

def _module_docstring_first_line(path: Path) -> str:
    """取一个 .py 文件的模块 docstring 首行（无则空串）。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError, OSError):
        return ""
    doc = ast.get_docstring(tree)
    if not doc:
        return ""
    first = doc.strip().splitlines()[0].strip()
    return first[:120]


def _dir_duty(dir_path: Path) -> str:
    """模块目录职责：__init__.py docstring 首行 → 目录同名 .py → 第一个有 docstring 的 .py。"""
    if dir_path.name == "migrations":
        return "数据库迁移 · SQL migration scripts（schema 演进史；载体 memory.db / flow.db）"
    if dir_path.name == "migrations-runtime":
        return "运行时库迁移 · runtime.db only（载体专属，不参与 memory/flow 基线）"
    init_py = dir_path / "__init__.py"
    if init_py.is_file():
        line = _module_docstring_first_line(init_py)
        if line:
            return line
    # 退路：目录下第一个带 docstring 的 .py
    for py in sorted(dir_path.glob("*.py")):
        if py.name == "__init__.py":
            continue
        line = _module_docstring_first_line(py)
        if line:
            return f"（{py.name}）{line}"
    return "（无模块文档）"


def _public_api(py_path: Path) -> list[str]:
    """一个 .py 的公开顶层 API：class/def/async def，跳过 ``_`` 私有。

    只收名字，不收签名——库存清单是轻量索引，签名细节读源码。
    """
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError, OSError):
        return []
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                names.append(node.name)
    return names


def _dict_name_description(module_text: str) -> list[tuple[str, str]]:
    """从模块源码里提取「name + description」工具定义的字典。

    覆盖两种常见形态（均为模块级 dict 字面量，含字符串键 name/description）::

        send_message: dict[str, Any] = { "name": ..., "description": ..., ... }   # AnnAssign
        STORY_CREATE_TOOL_DEF = { "name": ..., "description": ..., ... }           # Assign
    """
    try:
        tree = ast.parse(module_text)
    except (SyntaxError, UnicodeDecodeError):
        return []
    out: list[tuple[str, str]] = []
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Dict):
            continue
        pairs = {
            k.value: v
            for k, v in zip(value.keys, value.values)
            if isinstance(k, ast.Constant) and isinstance(k.value, str)
        }
        name_node = pairs.get("name")
        desc_node = pairs.get("description")
        if (
            isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)
            and isinstance(desc_node, ast.Constant) and isinstance(desc_node.value, str)
        ):
            out.append((name_node.value, desc_node.value))
    return out


def _skill_frontmatter(skill_md: Path) -> Optional[dict]:
    """读 SKILL.md frontmatter（yaml）。解析失败返回 None。"""
    try:
        content = skill_md.read_text(encoding="utf-8")
    except OSError:
        return None
    if not content.startswith("---"):
        return None
    parts = content.split("---", 2)
    if len(parts) < 3:
        return None
    try:
        fm = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(fm, dict):
        return None
    return fm


# ── 收集 · Collectors ─────────────────────────────────────────────────

def collect_modules(src_dir: Path) -> list[dict]:
    """模块目录：目录名 + docstring 首行职责 + 每文件公开 API。"""
    modules: list[dict] = []
    for child in sorted(src_dir.iterdir()):
        if not child.is_dir() or child.name in _SKIP_DIRS:
            continue
        files: list[dict] = []
        for py in sorted(child.rglob("*.py")):
            if py.name in _SKIP_FILES or any(part in _SKIP_DIRS for part in py.parts):
                continue
            api = _public_api(py)
            if api:
                files.append({
                    "rel": str(py.relative_to(src_dir)),
                    "api": api,
                })
        modules.append({
            "name": child.name,
            "duty": _dir_duty(child),
            "files": files,
        })
    return modules


def collect_tools(tools_dir: Path) -> list[dict]:
    """工具：扫描 tools/*.py 的 name+description 定义。"""
    tools: list[dict] = []
    for py in sorted(tools_dir.glob("*.py")):
        if py.name in _SKIP_FILES:
            continue
        for name, description in _dict_name_description(py.read_text(encoding="utf-8")):
            tools.append({
                "name": name,
                "file": py.name,
                "description": " ".join(description.split())[:200],
            })
    # 按注册名排序去重（同一文件可能定义多个工具，如 story_phase）
    tools.sort(key=lambda t: t["name"])
    seen: set[str] = set()
    uniq: list[dict] = []
    for t in tools:
        if t["name"] not in seen:
            seen.add(t["name"])
            uniq.append(t)
    return uniq


def collect_skills(skills_dir: Path) -> list[dict]:
    """技能：递归找 SKILL.md，读 frontmatter 的 name/description/category。"""
    skills: list[dict] = []
    for skill_md in sorted(skills_dir.rglob("SKILL.md")):
        fm = _skill_frontmatter(skill_md)
        if not fm:
            continue
        name = fm.get("name")
        if not name:
            continue
        desc = fm.get("description") or ""
        if isinstance(desc, str):
            desc = " ".join(desc.split())[:200]
        else:
            desc = ""
        resolved = skill_md.resolve()
        try:
            rel = str(resolved.relative_to(Path(get_framework_root())))
        except ValueError:
            rel = str(resolved)
        skills.append({
            "name": str(name),
            "category": fm.get("shepherd_category", ""),
            "description": desc,
            "path": rel,
        })
    skills.sort(key=lambda s: s["name"])
    return skills


def collect_migrations(migrations_dir: Path) -> list[str]:
    """迁移：按文件名前缀排序（001_initial_schema.sql → 001_initial_schema）。"""
    if not migrations_dir.is_dir():
        return []
    return sorted(
        p.name for p in migrations_dir.iterdir()
        if p.is_file() and not p.name.startswith(".")
    )


# ── 渲染 · Render ─────────────────────────────────────────────────────

def _render(result: InventoryResult) -> str:
    lines: list[str] = []
    lines.append("# 框架库存清单 · Framework Inventory")
    lines.append("")
    lines.append(
        "> 生成时间：{ts} | 模块 {m} | 工具 {t} | 技能 {s}".format(
            ts=result.timestamp,
            m=result.module_count, t=result.tool_count, s=result.skill_count,
        )
    )
    lines.append("")
    lines.append("> 本文件由 `shepherd inventory --refresh` 自动生成（代码的派生物），"
                 "是生成时刻的代码快照（非实时）。代码是唯一事实源，"
                 "代码变了重跑生成器即可刷新；请勿手改。")
    lines.append("")

    # ── 模块 ──
    lines.append(f"## 模块 · Modules（{result.module_count}）")
    lines.append("")
    for mod in result.modules:
        lines.append(f"### {mod['name']} — {mod['duty']}")
        if mod["files"]:
            for f in mod["files"]:
                api = "、".join(f"`{n}`" for n in f["api"])
                lines.append(f"- {f['rel']}: {api}")
        else:
            lines.append("- （无公开函数/类）")
        lines.append("")

    # ── 工具 ──
    lines.append(f"## 工具 · Tools（{result.tool_count}）")
    lines.append("")
    for tool in result.tools:
        lines.append(f"### {tool['name']}（{tool['file']}）")
        if tool["description"]:
            lines.append(f"- {tool['description']}")
        lines.append("")

    # ── 技能 ──
    lines.append(f"## 技能 · Skills（{result.skill_count}）")
    lines.append("")
    for skill in result.skills:
        cat = skill["category"] or "unknown"
        lines.append(f"### {skill['name']} · {cat}")
        if skill["description"]:
            lines.append(f"- {skill['description']}")
        lines.append("")

    # ── 迁移（分载体列，不混成一个数字）──
    lines.append(f"## 迁移 · Migrations（{result.migration_count}）")
    lines.append("")
    lines.append("> 载体 · Carrier: `memory.db` / `flow.db`（默认迁移目录 `src/shepherd/migrations/`）")
    lines.append("")
    for name in result.migrations:
        lines.append(f"- {name}")
    lines.append("")
    lines.append(f"## 运行时迁移 · Runtime Migrations（{result.runtime_migration_count}）")
    lines.append("")
    lines.append(
        "> 载体 · Carrier: `runtime.db` 专属（`src/shepherd/migrations-runtime/`，"
        "文件头 `-- carrier-db: runtime`；在其他已知载体库上整文件跳过）"
    )
    lines.append("")
    for name in result.runtime_migrations:
        lines.append(f"- {name}")
    lines.append("")
    return "\n".join(lines)


# ── 主流程 · Main ─────────────────────────────────────────────────────

def generate_inventory(
    src_dir: Optional[Path] = None,
    output_path: Optional[Path] = None,
) -> InventoryResult:
    """扫描源码并写出 framework-inventory.md。

    Args:
        src_dir: ``src/shepherd`` 目录（默认从框架根推导）。
        output_path: 输出文件路径（默认仓库根 ``framework-inventory.md``）。

    Returns:
        InventoryResult: 本次生成的结果汇总（路径/计数/时间戳）。
    """
    root = Path(get_framework_root())
    src_dir = src_dir or (root / "src" / "shepherd")
    output_path = output_path or (root / "framework-inventory.md")

    modules = collect_modules(src_dir)
    tools = collect_tools(src_dir / "tools")
    skills = collect_skills(src_dir / "skills")
    migrations = collect_migrations(src_dir / "migrations")
    runtime_migrations = collect_migrations(src_dir / "migrations-runtime")

    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    result = InventoryResult(
        output_path=str(output_path),
        timestamp=timestamp,
        module_count=len(modules),
        tool_count=len(tools),
        skill_count=len(skills),
        migration_count=len(migrations),
        modules=modules,
        tools=tools,
        skills=skills,
        migrations=migrations,
        runtime_migrations=runtime_migrations,
        runtime_migration_count=len(runtime_migrations),
    )
    content = _render(result)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    result.lines = len(content.splitlines())
    return result


def build_compact_summary(src_dir: Optional[Path] = None, max_duty: int = 80) -> str:
    """代码地图 compact 摘要 · Compact code map（模块名 → 一行职责）。

    供 coding-flow 触发时注入模型上下文（docs/design/coding-flow.md）：只含模块级地图 + 计数，不含逐文件 API，控制 token 成本。

    对源码**实时现算**（调用时刻即最新投影，不存在过时窗口）——与写盘文件
    的「快照」定位互补：文件给人看/离线用，本摘要给模型触发时用。

    Args:
        src_dir: ``src/shepherd`` 目录（默认从框架根推导）。
        max_duty: 职责行最大字符数（超长截断，默认 80）。

    Returns:
        str: Markdown 摘要块（无摘要内容时返回空串）。
    """
    root = Path(get_framework_root())
    src_dir = src_dir or (root / "src" / "shepherd")
    try:
        modules = collect_modules(src_dir)
        tools = collect_tools(src_dir / "tools")
        skills = collect_skills(src_dir / "skills")
        migrations = collect_migrations(src_dir / "migrations")
        runtime_migrations = collect_migrations(src_dir / "migrations-runtime")
    except Exception:
        return ""
    if not modules:
        return ""
    lines = [
        "【代码地图 · Code Inventory】（触发时对源码实时生成 · live from source）",
        "",
    ]
    for mod in modules:
        duty = mod["duty"]
        if len(duty) > max_duty:
            duty = duty[: max_duty - 1] + "…"
        lines.append(f"- {mod['name']} — {duty}")
    lines.append("")
    lines.append(
        f"（模块 {len(modules)} · 工具 {len(tools)} · 技能 {len(skills)} · "
        f"迁移 {len(migrations)} · 运行时迁移 {len(runtime_migrations)}；"
        f"完整逐文件清单见 {root}/framework-inventory.md，"
        "可 `shepherd inventory --refresh` 重生成）"
    )
    return "\n".join(lines)


def run_cli(refresh: bool = False, output: Optional[str] = None, compact: bool = False) -> int:
    """CLI 入口（shepherd inventory 子命令）。返回进程退出码。"""
    if compact:
        print(build_compact_summary())
        return 0
    if not refresh:
        print("用法: shepherd inventory --refresh   # 重新生成 framework-inventory.md")
        print("可选: --output <path>               # 自定义输出路径")
        print("可选: --compact                     # 打印代码地图 compact 摘要（不写文件）")
        return 0
    out = Path(output) if output else None
    result = generate_inventory(output_path=out)
    print(
        f"inventory 已刷新 · refreshed: {result.output_path}\n"
        f"  时间 timestamp: {result.timestamp}\n"
        f"  模块 modules: {result.module_count} | 工具 tools: {result.tool_count} "
        f"| 技能 skills: {result.skill_count} | 迁移 migrations: {result.migration_count} "
        f"| 运行时迁移 runtime migrations: {result.runtime_migration_count} "
        f"| 行 lines: {result.lines}"
    )
    return 0


def main() -> None:
    """直接运行入口：python -m shepherd.tools.gen_inventory [--refresh] [--compact]"""
    parser = argparse.ArgumentParser(description="Generate framework-inventory.md")
    parser.add_argument("--refresh", action="store_true", default=True,
                        help="重新生成 framework-inventory.md（默认开，--compact 时不写文件）")
    parser.add_argument("--output", default=None, help="Output path (default: <repo>/framework-inventory.md)")
    parser.add_argument("--compact", action="store_true", default=False,
                        help="打印代码地图 compact 摘要（不写文件）")
    args = parser.parse_args()
    run_cli(refresh=args.refresh, output=args.output, compact=args.compact)


if __name__ == "__main__":
    main()
