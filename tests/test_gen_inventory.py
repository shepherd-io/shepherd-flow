"""Inventory 生成器测试 · Framework inventory generator tests.

设计文档 · Design: docs/design/coding-flow.md（护栏一）

覆盖 · Coverage:
  - 真实源码生成：模块 20 / 工具 ≥20 / 技能含 coding-flow + coding-philosophy
  - 迁移数量**从磁盘现算**（新增 NNN_*.sql 不该让本文件变红）
  - 头部新鲜度标记：生成时间 + 计数齐全（v2.2 起不再含 git hash）
  - 确定性小树：模块职责 docstring、公开 API 跳过私有、工具 name+description、
    SKILL.md frontmatter、migrations 版本号
  - run_cli 入口：--refresh 生成 + 打印路径
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.tools.gen_inventory import (
    build_compact_summary,
    collect_migrations,
    collect_modules,
    collect_skills,
    collect_tools,
    generate_inventory,
    run_cli,
)
from shepherd.paths import get_framework_root

SRC_DIR = Path(get_framework_root()) / "src" / "shepherd"
MIGRATIONS_DIR = SRC_DIR / "migrations"
RUNTIME_MIGRATIONS_DIR = SRC_DIR / "migrations-runtime"


def migration_files() -> list[str]:
    """真实迁移文件清单 —— 从磁盘现算。

    迁移数量是**派生物**（代码是唯一事实源）：每加一条 `NNN_*.sql` 都改一次
    测试里的数字，等于让合法的迁移变成下一位作者的回归。这里只表达不变量
    「生成器数到的条数 == 磁盘上的 .sql 条数」。
    """
    return sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))


def runtime_migration_files() -> list[str]:
    """运行时库（``runtime.db``）专属迁移清单 —— 同样从磁盘现算。"""
    return sorted(p.name for p in RUNTIME_MIGRATIONS_DIR.glob("*.sql"))


def section(text: str, heading_prefix: str) -> str:
    """截出某个 ``## `` 小节正文（到下一个 ``## `` 为止）；缺节 ⇒ 空串。"""
    start = text.find(heading_prefix)
    if start < 0:
        return ""
    rest = text[start + len(heading_prefix):]
    nxt = rest.find("\n## ")
    return rest if nxt < 0 else rest[:nxt]


# ── 真实源码生成 · Real source tree ──────────────────────────────────

class TestRealTree:
    def test_generates_repo_inventory(self, tmp_path):
        out = tmp_path / "framework-inventory.md"
        result = generate_inventory(src_dir=SRC_DIR, output_path=out)
        assert out.is_file()
        # 模块数是**派生物**（每加一个模块目录就 +1）：钉下界 + 钉「该数到的目录都数到了」，
        # 不写死数字（写死等于让合法的新模块变成下一位作者的回归）
        assert result.module_count >= 20
        counted = {m["name"] for m in collect_modules(SRC_DIR)}
        assert {"migrations", "migrations-runtime", "gateway", "approval"} <= counted
        assert result.tool_count >= 20            # 工具 defs
        assert result.skill_count >= 30           # SKILL.md
        # 迁移数从 src/shepherd/migrations/*.sql 现算（不含硬编码）
        expected_migrations = migration_files()
        assert expected_migrations                 # 目录不该突然变空 ⇒ 防止断言恒真
        assert result.migration_count == len(expected_migrations)
        # 运行时迁移单独计数（同样现算；两条迁移搬到 migrations-runtime 后这里必须非空）
        expected_runtime = runtime_migration_files()
        assert expected_runtime                    # 防止「目录被删空 ⇒ 断言恒真」
        assert result.runtime_migration_count == len(expected_runtime)
        assert "migrations-runtime" in {m["name"] for m in result.modules}
        assert result.lines > 100

    def test_header_has_freshness_marker(self, tmp_path):
        out = tmp_path / "framework-inventory.md"
        result = generate_inventory(src_dir=SRC_DIR, output_path=out)
        head = out.read_text(encoding="utf-8").splitlines()[2]
        # > 生成时间：... | 模块 N | 工具 N | 技能 N
        # v2.2 收尾：inventory 是生成时刻的快照（非实时），只以时间为新鲜度标识，
        # 不含 git hash —— hash 依赖内容必然滞后一版，反而误导（用户拍板只留时间戳）
        assert head.startswith("> 生成时间：")
        assert "git:" not in head
        assert f"模块 {result.module_count}" in head
        assert f"工具 {result.tool_count}" in head
        assert f"技能 {result.skill_count}" in head

    def test_content_has_modules_tools_skills(self, tmp_path):
        out = tmp_path / "framework-inventory.md"
        result = generate_inventory(src_dir=SRC_DIR, output_path=out)
        text = out.read_text(encoding="utf-8")
        # 模块（计数随磁盘现算，不写死数字）
        assert f"## 模块 · Modules（{result.module_count}）" in text
        assert "### gateway" in text
        assert "### migrations-runtime" in text   # 载体专属迁移目录也是一个模块目录
        # 工具
        assert "## 工具 · Tools" in text
        assert "### search_files" in text
        assert "### read_file" in text
        # 技能（含新增 coding-philosophy）
        assert "## 技能 · Skills" in text
        assert "### coding-flow · process" in text
        assert "### coding-philosophy · capability" in text
        # 迁移（数量与小节标题都随磁盘现算；下方逐条断言每个 .sql 都被列进清单）
        migrations = migration_files()
        assert f"## 迁移 · Migrations（{len(migrations)}）" in text
        assert "001_initial_schema.sql" in text
        assert "016_session_lineage.sql" in text
        assert "024_release_gate.sql" in text
        assert "026_soft_delete_and_override.sql" in text
        missing = [name for name in migrations if name not in text]
        assert missing == [], f"迁移清单漏列：{missing}"

    def test_migration_sections_are_split_by_carrier(self, tmp_path):
        """迁移小节按载体分开列：默认目录（memory/flow）与 runtime 专属各一节。

        不变量（不是快照）：
        - 两节的标题计数各自等于磁盘上对应目录的 .sql 条数；
        - 两节正文**互不串** —— 默认节里不出现 runtime 文件，runtime 节里不出现默认文件，
          且两节合起来覆盖两个目录的全部文件（防止「挪走 = 从清单消失」）。
        """
        out = tmp_path / "framework-inventory.md"
        generate_inventory(src_dir=SRC_DIR, output_path=out)
        text = out.read_text(encoding="utf-8")

        baseline_names = migration_files()
        runtime_names = runtime_migration_files()

        baseline_head = f"## 迁移 · Migrations（{len(baseline_names)}）"
        runtime_head = f"## 运行时迁移 · Runtime Migrations（{len(runtime_names)}）"
        baseline = section(text, baseline_head)
        runtime = section(text, runtime_head)
        assert baseline, f"缺基线迁移小节：{baseline_head}"
        assert runtime, f"缺运行时迁移小节：{runtime_head}"

        # 载体归属写在小节里（不是只靠目录名）
        assert "memory.db" in baseline and "flow.db" in baseline
        assert "runtime.db" in runtime

        assert [n for n in baseline_names if n not in baseline] == []
        assert [n for n in runtime_names if n not in runtime] == []
        # 互不串：runtime 文件不得出现在默认节，反之亦然
        assert [n for n in runtime_names if n in baseline] == []
        assert [n for n in baseline_names if n in runtime] == []

    def test_compact_summary_lists_module_duties(self, tmp_path):
        """compact 摘要：模块名 → 一行职责（供 coding-flow 注入，实时现算）。"""
        summary = build_compact_summary()
        assert summary.startswith("【代码地图")
        assert "Code Inventory" in summary
        assert "- gateway —" in summary          # 模块行
        assert "- approval —" in summary
        assert "- core —" in summary
        # 计数随磁盘现算：与同一次运行生成器数到的模块数一致（不写死数字）
        counted = generate_inventory(
            src_dir=SRC_DIR, output_path=tmp_path / "inventory.md"
        ).module_count
        assert f"模块 {counted}" in summary
        assert "framework-inventory.md" in summary  # 指针（完整清单）


# ── 确定性小树 · Deterministic mini tree ─────────────────────────────

MINI = {
    "src/shepherd/alpha/__init__.py": (
        '"""Alpha module — 示例职责 · Example duty."""\n'
    ),
    "src/shepherd/alpha/helper.py": (
        '"""Helper internals."""\n'
        "def public_fn():\n    pass\n"
        "async def public_async():\n    pass\n"
        "def _private_fn():\n    pass\n"
        "class PublicClass:\n    pass\n"
    ),
    "src/shepherd/tools/demo_tool.py": (
        "from typing import Any\n"
        "async def _handler(x: str) -> str:\n    return x\n"
        "demo_tool: dict[str, Any] = {\n"
        '    "name": "demo_tool",\n'
        '    "description": "Demo tool description.",\n'
        '    "input_schema": {"type": "object", "properties": {}},\n'
        '    "handler": _handler,\n'
        "}\n"
    ),
    "src/shepherd/skills/sample-cap/SKILL.md": (
        "---\n"
        "name: sample-cap\n"
        "description: 示例能力技能。\n"
        "shepherd_category: capability\n"
        "capability_contract: {}\n"
        "---\n"
        "\n# Sample\n"
    ),
    "src/shepherd/migrations/001_seed.sql": "-- seed\n",
    "src/shepherd/migrations/002_more.sql": "-- more\n",
}


@pytest.fixture
def mini_tree(tmp_path):
    """在 tmp_path 下造一个迷你 src/shepherd 骨架。"""
    for rel, content in MINI.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return tmp_path / "src" / "shepherd"


class TestMiniTree:
    def test_module_duty_from_init_docstring(self, mini_tree):
        mods = collect_modules(mini_tree)
        alpha = next(m for m in mods if m["name"] == "alpha")
        assert "示例职责" in alpha["duty"]

    def test_public_api_skips_private(self, mini_tree):
        mods = collect_modules(mini_tree)
        alpha = next(m for m in mods if m["name"] == "alpha")
        helper = next(f for f in alpha["files"] if f["rel"].endswith("helper.py"))
        api = helper["api"]
        assert "public_fn" in api
        assert "public_async" in api
        assert "PublicClass" in api
        assert "_private_fn" not in api

    def test_tools_extract_name_and_description(self, mini_tree):
        tools = collect_tools(mini_tree / "tools")
        assert len(tools) == 1
        assert tools[0]["name"] == "demo_tool"
        assert "Demo tool description" in tools[0]["description"]

    def test_skills_read_frontmatter(self, mini_tree):
        skills = collect_skills(mini_tree / "skills")
        assert len(skills) == 1
        assert skills[0]["name"] == "sample-cap"
        assert skills[0]["category"] == "capability"

    def test_migrations_sorted(self, mini_tree):
        names = collect_migrations(mini_tree / "migrations")
        assert names == ["001_seed.sql", "002_more.sql"]

    def test_generate_output_counts(self, mini_tree, tmp_path):
        out = tmp_path / "out" / "framework-inventory.md"
        result = generate_inventory(src_dir=mini_tree, output_path=out)
        # alpha/tools/skills/migrations 四个目录都会计入模块
        assert result.module_count == 4
        assert result.tool_count == 1
        assert result.skill_count == 1
        assert result.migration_count == 2
        text = out.read_text(encoding="utf-8")
        assert "demo_tool" in text
        assert "sample-cap" in text
        assert "001_seed.sql" in text
        # 头行含时间与计数（v2.2 收尾后不再有 git 字段）
        assert "模块 4 | 工具 1 | 技能 1" in text

    def test_compact_summary_mini_deterministic(self, mini_tree):
        summary = build_compact_summary(src_dir=mini_tree)
        assert "- alpha —" in summary
        assert "模块 4" in summary


# ── CLI 入口 · CLI entry ──────────────────────────────────────────────

class TestCli:
    def test_run_cli_refresh(self, mini_tree, tmp_path, monkeypatch, capsys):
        out = tmp_path / "cli.md"
        rc = run_cli(refresh=True, output=str(out))
        captured = capsys.readouterr()
        assert rc == 0
        assert "inventory 已刷新" in captured.out
        assert out.is_file()

    def test_run_cli_without_refresh_prints_usage(self, capsys):
        rc = run_cli(refresh=False)
        captured = capsys.readouterr()
        assert rc == 0
        assert "--refresh" in captured.out

    def test_run_cli_compact_prints_summary_no_file_write(self, tmp_path, capsys):
        out = tmp_path / "must_not_exist.md"
        rc = run_cli(compact=True, output=str(out))
        captured = capsys.readouterr()
        assert rc == 0
        assert "代码地图" in captured.out
        assert "framework-inventory.md" in captured.out
        assert not out.exists()   # compact 只打印，不写文件
