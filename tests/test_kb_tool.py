"""#26 收尾验收 · 项目知识库**只读入口**（``knowledge`` 工具）.

设计依据 · Design: ``docs/design/project-kb-search.md`` §十
上游 · Upstream: ``knowledge/search.py``（入口 / 事实表 / 检索）、
``flow/project_store.py``（``project_kb.repo_path`` 是唯一的库位置来源）

本文件断言的六条验收：

  1. ⭐ **已建库可读**：``view`` 返回 ``PROJECT.md`` 与 ``facts.yaml``；
     ``search`` 每条命中带 ``path`` + ``line`` + ``snippet``；
  2. ⭐ **入口超 2000 token ⇒ 拒绝加载 + 告警**（``project_md`` 为 null，
     不返回半截入口；事实表照常可读 ⇒ ``status=partial``）；
  3. ⭐ **只读**：跑完 ``view`` / ``search`` 后知识库目录树逐文件不变
     （路径集合 + mtime），``project_kb`` 绑定不变 —— 无一处写盘；
  4. ⭐ **不猜项目**：没给项目 ⇒ 明确报错（不带 root，绝不回落当前目录或团队库）；
     项目没建库 / 目录不存在 ⇒ 本地化报错；
  5. ⭐ **形状稳定**：成功体与错误体都是 JSON，``status`` ∈ ok/partial/error，
     错误带机器码 ``error`` + 可读 ``message``；
  6. ⭐ **接线**：工具已进注册表，动作级声明两个都是 ``read_only``，
     且有状态图标 + 中英 ``tool.label.*``（``test_status_reporter`` 的覆盖守卫会咬）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shepherd import paths as P_paths
from shepherd.flow import db as flow_db
from shepherd.flow import project_store
from shepherd.knowledge import tool as KT
from shepherd.locales import LocaleManager

PROJECT_MD = """# 项目知识库 · 示例项目

> 入口 MOC，硬上限 2000 token。

## 索引

- [发布笔记](decisions/deploy.md)
"""

FACTS_YAML = """project:
  id: "prj-a"
  name: "示例项目"
repos:
  - path: "src/example"
    branch: "main"
services:
  - name: "gateway"
    port: 8080
ports:
  - port: 8080
    owner: "gateway"
databases: []
"""

DEPLOY_MD = """# 部署

部署流程：先构建产物，再发布到生产。
端口 8080，健康检查 /ready。
"""

ENCODING_MD = """# 编码坑

部署脚本在 GBK 终端下乱码。
"""


# ── fixtures ────────────────────────────────────────────────────────

@pytest.fixture()
def kb(tmp_path) -> Path:
    """一棵最小知识库（入口 + 事实 + 两个分区笔记）."""
    root = tmp_path / "home" / "projects" / "prj-a" / "knowledge"
    for relative in ("decisions", "pitfalls"):
        (root / relative).mkdir(parents=True)
    (root / "PROJECT.md").write_text(PROJECT_MD, encoding="utf-8")
    (root / "facts.yaml").write_text(FACTS_YAML, encoding="utf-8")
    (root / "decisions" / "deploy.md").write_text(DEPLOY_MD, encoding="utf-8")
    (root / "pitfalls" / "encoding.md").write_text(ENCODING_MD, encoding="utf-8")
    return root


@pytest.fixture()
def project(tmp_path, monkeypatch) -> str:
    """临时 ``flow.db`` + 一个项目（真实 ``ensure_schema()`` 建表）."""
    path = str(tmp_path / "flow-kb-tool.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-a', '项目A', 'PA')"
        )
        conn.commit()
    finally:
        conn.close()
    return "prj-a"


@pytest.fixture()
def bound(kb, project, monkeypatch) -> str:
    """把知识库绑到项目上（读侧唯一的库位置来源），并固定中文文案."""
    project_store.set_kb(project, repo_path=str(kb), vault_name=project)
    monkeypatch.setenv("SHEPHERD_LANGUAGE", "zh")
    return project


def _call(**kwargs) -> dict:
    """调用工具 handler 并解析 JSON（工具对外只有 JSON 字符串）."""
    import asyncio

    raw = asyncio.run(KT._handler(**kwargs))
    return json.loads(raw)


def _tree_snapshot(root: Path) -> dict[str, float]:
    """目录树快照（相对路径 → mtime）—— 「只读」的判据."""
    snapshot: dict[str, float] = {}
    for path in sorted(root.rglob("*")):
        snapshot[path.relative_to(root).as_posix()] = path.stat().st_mtime
    return snapshot


# ── 1. 已建库可读 ───────────────────────────────────────────────────

def test_view_returns_entry_and_facts(bound, kb):
    result = _call(action="view", project=bound)

    assert result["status"] == "ok"
    assert result["project"] == bound
    assert result["root"] == str(kb.resolve())
    assert set(result) >= {"status", "action", "project", "root", "project_md", "facts", "warnings"}
    assert result["warnings"] == []
    assert result["project_md"]["path"] == "PROJECT.md"
    assert "# 项目知识库" in result["project_md"]["text"]
    assert result["project_md"]["tokens"] > 0
    # facts.yaml 解析成结构化事实（不是散文）
    assert result["facts"]["project"]["id"] == "prj-a"
    assert result["facts"]["services"] == [{"name": "gateway", "port": 8080}]
    assert result["facts"]["databases"] == []


def test_search_returns_path_line_snippet(bound):
    result = _call(action="search", project=bound, query="部署")

    assert result["status"] == "ok"
    assert result["query"] == "部署"
    assert result["count"] == len(result["hits"]) > 0
    for hit in result["hits"]:
        assert set(hit) == {"path", "line", "snippet", "updated_at"}
        assert hit["path"] and not Path(hit["path"]).is_absolute()
        assert ".." not in Path(hit["path"]).parts
        assert isinstance(hit["line"], int) and hit["line"] >= 1
        assert "部署" in hit["snippet"]
    assert {hit["path"] for hit in result["hits"]} == {
        "decisions/deploy.md",
        "pitfalls/encoding.md",
    }


def test_search_honours_glob_and_limit(bound):
    only_decisions = _call(
        action="search", project=bound, query="部署", glob="decisions/*.md"
    )
    assert {hit["path"] for hit in only_decisions["hits"]} == {"decisions/deploy.md"}
    assert only_decisions["glob"] == "decisions/*.md"

    capped = _call(action="search", project=bound, query="部署", limit=1)
    assert len(capped["hits"]) == 1


def test_search_requires_a_query(bound):
    result = _call(action="search", project=bound, query="  ")

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_QUERY_REQUIRED
    assert result["message"]


# ── 2. 入口硬上限 ───────────────────────────────────────────────────

def test_oversized_entry_is_refused_with_warning(bound, kb):
    """入口 > 2000 token ⇒ ``project_md`` 为 null + 告警；**不给半截**，检索不受影响."""
    (kb / "PROJECT.md").write_text("啊" * 2001, encoding="utf-8")

    result = _call(action="view", project=bound)

    assert result["project_md"] is None, "超限入口必须整份拒绝，不返回截断文本"
    assert result["status"] == "partial", "事实表仍可读 ⇒ 不是整份失败"
    assert result["facts"]["project"]["id"] == "prj-a"
    assert result["warnings"], "超限必须给出告警（该拆到 decisions/ / pitfalls/ / issues/）"
    assert "2000" in result["warnings"][0]

    # 入口坏了不阻断检索（检索才是需要证据的时候）
    assert _call(action="search", project=bound, query="部署")["hits"]


def test_missing_entry_reports_warning_not_half_text(bound, kb):
    (kb / "PROJECT.md").unlink()

    result = _call(action="view", project=bound)

    assert result["project_md"] is None
    assert result["status"] == "partial"
    assert any("PROJECT.md" in warning for warning in result["warnings"])


def test_unreadable_kb_reports_error_status(bound, kb):
    """入口与事实表都读不出来 ⇒ ``status=error`` + ``kb_unreadable``（不是「空库」）."""
    (kb / "PROJECT.md").unlink()
    (kb / "facts.yaml").unlink()

    result = _call(action="view", project=bound)

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_KB_UNREADABLE
    assert result["message"], "错误体必须带可读原因（不能只有机器码）"
    assert "PROJECT.md" in result["message"] and "facts.yaml" in result["message"]
    assert len(result["warnings"]) == 2


# ── 3. 只读 ────────────────────────────────────────────────────────

def test_view_and_search_do_not_touch_the_kb(bound, kb):
    before = _tree_snapshot(kb)
    binding_before = project_store.get_kb(bound)

    _call(action="view", project=bound)
    _call(action="search", project=bound, query="部署")

    assert _tree_snapshot(kb) == before, "只读入口不得写库（文件集合 / 内容 / mtime 全等）"
    assert project_store.get_kb(bound) == binding_before, "不得碰 project_kb 绑定"


def test_view_never_creates_a_knowledge_dir(project, tmp_path):
    """未建库的项目：报错即可 —— 绝不顺手 ``mkdir`` / ``git init``."""
    projects_dir = Path(P_paths.get_projects_dir())
    before = _tree_snapshot(projects_dir) if projects_dir.exists() else {}

    result = _call(action="view", project=project)

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_KB_UNAVAILABLE
    after = _tree_snapshot(projects_dir) if projects_dir.exists() else {}
    assert after == before, "读失败不得留下任何目录（知识库要人显式确认才建）"
    assert not (projects_dir / project / "knowledge").exists()


# ── 4. 不猜项目 ────────────────────────────────────────────────────

def test_missing_project_is_an_error_without_root(monkeypatch, tmp_path):
    """没给项目 ⇒ 直接报错；**不回落**当前目录（猜错等于把别人的知识当本项目答案）."""
    monkeypatch.chdir(tmp_path)

    result = _call(action="view", project="")

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_PROJECT_REQUIRED
    assert "root" not in result, "不许猜一个目录出来"
    assert result["message"]


def test_unbound_project_reports_missing_kb(project):
    expected = LocaleManager().t("knowledge.search_missing_kb")

    result = _call(action="view", project=project)

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_KB_UNAVAILABLE
    assert result["message"] == expected
    assert "root" not in result


def test_binding_to_a_missing_directory_reports_it(project, tmp_path):
    project_store.set_kb(project, repo_path=str(tmp_path / "gone"), vault_name=project)

    result = _call(action="search", project=project, query="部署")

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_KB_UNAVAILABLE
    assert "gone" in result["message"]


def test_unknown_action_lists_the_two_actions(bound):
    result = _call(action="browse", project=bound)

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_UNKNOWN_ACTION
    assert "browse" in result["message"]


# ── 6. 接线 ────────────────────────────────────────────────────────

def test_tool_is_registered_and_declared_read_only():
    from shepherd.core.loop import _build_registry
    from shepherd.tools import tool_policy

    registry = _build_registry()
    assert "knowledge" in {schema["name"] for schema in registry.get_schemas()}

    decl = tool_policy.declaration("knowledge")
    assert decl is not None, "工具必须带动作级声明（未声明 ⇒ fail-closed 拒调用）"
    assert set(decl["actions"]) == set(KT.KNOWLEDGE_ACTIONS)
    for action in KT.KNOWLEDGE_ACTIONS:
        attrs = decl["actions"][action]
        assert attrs["risk"] == tool_policy.RISK_READ_ONLY
        assert attrs["class"] == tool_policy.CLASS_READ
        assert attrs["summary_turn"] is True, "读知识库在汇总回合也该给"

    schema = next(s for s in registry.get_schemas() if s["name"] == "knowledge")
    assert schema["input_schema"]["properties"]["action"]["enum"] == list(
        KT.KNOWLEDGE_ACTIONS
    )
    assert set(schema["input_schema"]["required"]) == {"action", "project"}


def test_icon_and_labels_exist_in_both_languages():
    from shepherd.gateway.status import TOOL_ICONS

    assert TOOL_ICONS["knowledge"]
    for lang in ("zh", "en"):
        lm = LocaleManager(lang)
        assert lm.t("tool.label.knowledge") != "tool.label.knowledge"
        for key in (
            "knowledge.tool_project_required",
            "knowledge.tool_query_required",
            "knowledge.tool_unknown_action",
        ):
            assert lm.t(key) != key


def test_tool_module_only_calls_read_side_functions():
    """工具层只调 ``search`` 的三个读函数 —— 不自己拼路径、不自己读库、不写盘.

    判据走 AST（**只看代码，不看文档字符串**）：docstring 里写「不建库」不等于
    真的建库，而注释里提到 ``scaffold`` 也不该被判违规。
    """
    import ast

    tree = ast.parse(Path(KT.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    calls: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Call):
            func = node.func
            calls.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))

    assert "sqlite3" not in imported and "shutil" not in imported
    assert "project_store" not in imported and "scaffold" not in imported
    # 写盘原语一个都不许出现
    for forbidden in ("mkdir", "makedirs", "write_text", "write_bytes", "unlink", "rmdir"):
        assert forbidden not in calls, f"只读入口出现了写盘调用 {forbidden}()"

    source = Path(KT.__file__).read_text(encoding="utf-8")
    assert "kb_search.resolve_kb_root" in source
    assert "kb_search.search_project" in source
