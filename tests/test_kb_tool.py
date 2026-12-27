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
  7. ⭐ **灰度门禁**（``knowledge.enabled`` · docs/design/kb-rollout-canary.md §三）：
     关（默认）⇒ 入口直接返回结构化 ``knowledge_disabled`` 回执
     （``enabled=false`` / ``reason`` / ``error`` / 可读 ``hint``），
     **不读文件、不探测目录**；开 ⇒ 上面 1~6 条原行为不变。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shepherd import paths as P_paths
from shepherd.flow import db as flow_db
from shepherd.flow import project_store
from shepherd.knowledge import search as kb_search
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


def _write_flag(home: Path, *, enabled: bool) -> None:
    """把 ``knowledge.enabled`` 写进临时实例层（``shared.yaml``，live 读）."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "shared.yaml").write_text(
        f"knowledge:\n  enabled: {'true' if enabled else 'false'}\n", encoding="utf-8"
    )


def _use_flag_home(tmp_path: Path, monkeypatch, *, enabled: bool) -> Path:
    """写开关 + 钉住 ``SHEPHERD_HOME`` / ``SHEPHERD_PROFILE``（读开关的口径唯一）."""
    home = tmp_path / ("flag-home-on" if enabled else "flag-home-off")
    _write_flag(home, enabled=enabled)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", "test-agent")
    return home


@pytest.fixture()
def project(tmp_path, monkeypatch) -> str:
    """临时 ``flow.db`` + 一个项目（真实 ``ensure_schema()`` 建表）.

    同时把灰度开关 ``knowledge.enabled`` 写进**临时实例层**并钉住
    ``SHEPHERD_HOME`` / ``SHEPHERD_PROFILE``: 本文件断言的「开时行为」必须显式开着，
    且绝不落到宿主真实配置（口径随环境变）。**关**的那条路在 §7 有自己的用例。
    """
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
    _use_flag_home(tmp_path, monkeypatch, enabled=True)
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
    _use_flag_home(tmp_path, monkeypatch, enabled=True)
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
            "knowledge.tool_project_not_found",
            "knowledge.tool_project_ambiguous",
            "knowledge.tool_query_required",
            "knowledge.tool_unknown_action",
            "knowledge.tool_disabled",
            "knowledge.tool_disabled_hint",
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


# ── 7. 灰度门禁（knowledge.enabled）───────────────────────────────────


@pytest.fixture()
def off(tmp_path, monkeypatch) -> Path:
    """``knowledge.enabled`` 关（= DEFAULT_CONFIG 的默认值，不写 shared.yaml 也关）."""
    return _use_flag_home(tmp_path, monkeypatch, enabled=False)


def _no_kb_read(*args, **kwargs):  # pragma: no cover - 被调用即失败
    raise AssertionError("knowledge.enabled 关着时不该碰知识库（读 / 解析路径都不允许）")


def _assert_disabled(result: dict, *, action: str) -> None:
    assert result["status"] == "error"
    assert result["enabled"] is False
    assert result["reason"] == "knowledge_disabled"
    assert result["error"] == KT.ERROR_KB_DISABLED == "knowledge_disabled"
    assert result["action"] == action
    assert result["message"] and result["hint"]
    assert "knowledge.enabled" in result["hint"], "hint 必须说清怎么开启（开关键名）"
    # 拒绝体不带任何读出来的东西
    for leaked in ("root", "project_md", "facts", "hits", "warnings"):
        assert leaked not in result, f"关着时不该返回 {leaked}"


def test_disabled_view_refuses_without_reading_anything(off, kb, monkeypatch):
    """关 ⇒ ``view`` 返回结构化 disabled 回执，且**不读文件 / 不探测目录**."""
    monkeypatch.setattr(kb_search, "resolve_kb_root", _no_kb_read)
    monkeypatch.setattr(kb_search, "load_project_md", _no_kb_read)
    monkeypatch.setattr(kb_search, "load_facts", _no_kb_read)

    _assert_disabled(_call(action="view", project="prj-a"), action="view")


def test_disabled_search_refuses_without_reading_anything(off, monkeypatch):
    """关 ⇒ ``search`` 同样直接拒绝 —— 不调检索器，连路径都不解析."""
    monkeypatch.setattr(kb_search, "resolve_kb_root", _no_kb_read)
    monkeypatch.setattr(kb_search, "search_project", _no_kb_read)

    _assert_disabled(
        _call(action="search", project="prj-a", query="部署"), action="search"
    )


def test_gate_runs_before_project_and_query_validation(off, monkeypatch):
    """门禁在**入口第一件事**：关着时连 project/query 校验都不走到（不读任何状态）."""
    monkeypatch.setattr(kb_search, "resolve_kb_root", _no_kb_read)

    _assert_disabled(_call(action="search", project="", query=""), action="search")
    _assert_disabled(_call(action="", project=""), action="")


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_disabled_message_is_localized_in_both_languages(off, monkeypatch, lang):
    """两种语言都有文案（走 locales，不在代码里硬编码双写）."""
    monkeypatch.setenv("SHEPHERD_LANGUAGE", lang)
    result = _call(action="view", project="prj-a")

    lm = LocaleManager(lang)
    expected_message = lm.t(
        "knowledge.tool_disabled", flag="knowledge.enabled", off="false"
    )
    expected_hint = lm.t(
        "knowledge.tool_disabled_hint", flag="knowledge.enabled", on="true"
    )
    assert result["message"] == expected_message
    assert result["hint"] == expected_hint
    # 占位符必须都被填掉（留一个 {flag} 在回执里就是「提示了个寂寞」）
    assert "{" not in result["message"] and "{" not in result["hint"]
    assert "knowledge.enabled" in result["message"]
    assert "knowledge.enabled" in result["hint"]


def test_disabled_message_differs_between_languages(off):
    """zh 与 en 确实是两份文案（否则「双语」只是抄了同一串）."""
    zh = LocaleManager("zh").t("knowledge.tool_disabled")
    en = LocaleManager("en").t("knowledge.tool_disabled")
    assert zh != en


def test_flag_is_live_off_then_on_in_the_same_process(project, bound, kb, tmp_path):
    """开关 live：同一进程里写配置就翻面 —— 关 ⇒ 拒绝，开 ⇒ 原行为不变（不用重启）."""
    home = tmp_path / "flag-home-on"

    _write_flag(home, enabled=False)
    _assert_disabled(_call(action="view", project=bound), action="view")

    _write_flag(home, enabled=True)
    ok = _call(action="view", project=bound)
    assert ok["status"] == "ok"
    assert ok["root"] == str(kb.resolve())
    hits = _call(action="search", project=bound, query="部署")
    assert hits["count"] >= 1


def test_malformed_flag_value_fails_closed(project, bound, tmp_path):
    """开关值写坏了（不是布尔）⇒ fail-closed 按「关」处理（不抛、不静默当成开）."""
    home = tmp_path / "flag-home-on"
    (home / "shared.yaml").write_text("knowledge:\n  enabled: \"yes\"\n", encoding="utf-8")

    _assert_disabled(_call(action="view", project=bound), action="view")


def test_default_config_is_off_so_no_flag_file_means_disabled(tmp_path, monkeypatch):
    """不写 shared.yaml（空配置根）⇒ 默认关（默认值只有一个来源：DEFAULT_CONFIG）."""
    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", "test-agent")

    _assert_disabled(_call(action="view", project="prj-a"), action="view")


# ── 8. 项目引用解析：id / project_key / name（#255）──────────────────────


def _insert_project(pid: str, name: str, key: str) -> None:
    """往测试库再插一个项目（同一个临时 flow.db）."""
    conn = sqlite3.connect(flow_db.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES (?, ?, ?)",
            (pid, name, key),
        )
        conn.commit()
    finally:
        conn.close()


def test_view_and_search_accept_project_key_and_name(bound, kb, project):
    """⭐ `project` 接受内部 id / `project_key` / 项目名 —— 都走 KB 解析读到同一个库."""
    by_id = _call(action="view", project=project)
    assert by_id["status"] == "ok" and by_id["project"] == project

    by_key = _call(action="view", project="PA")
    assert by_key["status"] == "ok", "项目 KEY 必须能解析（不再落进 knowledge_unavailable）"
    assert by_key["project"] == project, "返回体里的 project 是规范 id"
    assert by_key["project_ref"] == "PA", "project_ref 回显调用方原文"
    assert by_key["root"] == str(kb.resolve())

    by_name = _call(action="view", project="项目A")
    assert by_name["status"] == "ok" and by_name["project"] == project
    assert by_name["project_ref"] == "项目A"

    # KEY 大小写不敏感（存的是大写；人手输小写也应命中）
    assert _call(action="view", project="pa")["project"] == project

    hits = _call(action="search", project="PA", query="部署")
    assert hits["status"] == "ok" and hits["count"] >= 1
    assert hits["project"] == project and hits["project_ref"] == "PA"


def test_unknown_project_reference_is_not_a_missing_kb(project, monkeypatch):
    """⭐ 引用不存在 ⇒ `project_not_found`（**不是**「项目没建知识库」，不邀请建库）."""
    monkeypatch.setenv("SHEPHERD_LANGUAGE", "zh")
    missing_kb = LocaleManager("zh").t("knowledge.search_missing_kb")

    for action, extra in (("view", {}), ("search", {"query": "部署"})):
        result = _call(action=action, project="no-such-project-xyz", **extra)
        assert result["status"] == "error"
        assert result["error"] == KT.ERROR_PROJECT_NOT_FOUND == "project_not_found"
        assert result["project"] == "no-such-project-xyz"
        assert "root" not in result
        assert result["message"] != missing_kb
        assert "知识库" not in result["message"] or "不是" in result["message"]
        assert "创建" not in result["message"], "未知引用不得邀请「创建知识库」"


def test_ambiguous_project_reference_lists_candidates(project, monkeypatch):
    """⭐ 引用同时命中多个项目（A 的 KEY 撞 B 的名字）⇒ `project_ambiguous` + 候选."""
    monkeypatch.setenv("SHEPHERD_LANGUAGE", "zh")
    _insert_project("prj-b", "PA", "PB")   # name == 项目 A 的 project_key

    result = _call(action="view", project="PA")

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_PROJECT_AMBIGUOUS == "project_ambiguous"
    assert result["project"] == "PA"
    assert "root" not in result
    candidates = result["candidates"]
    assert {c["id"] for c in candidates} == {"prj-a", "prj-b"}
    for candidate in candidates:
        assert set(candidate) == {"id", "name", "project_key"}
    assert "2" in result["message"]
    assert "创建" not in result["message"]


def test_existing_project_without_kb_still_reports_missing_kb_by_key(project, monkeypatch):
    """⭐ 项目存在但没建库（用 KEY 引用）⇒ 仍是 `knowledge_unavailable` + 本地化建库提示."""
    monkeypatch.setenv("SHEPHERD_LANGUAGE", "zh")
    expected = LocaleManager("zh").t("knowledge.search_missing_kb")

    result = _call(action="view", project="PA")

    assert result["status"] == "error"
    assert result["error"] == KT.ERROR_KB_UNAVAILABLE
    assert result["project"] == project
    assert result["project_ref"] == "PA"
    assert result["message"] == expected
    assert "root" not in result
