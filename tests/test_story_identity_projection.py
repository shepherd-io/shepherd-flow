"""#318 · 每轮 bound-Story 上下文 / story list / story view 的项目与 issue_key 投影.

背景 · Background：多项目实例下，注入的 bound-Story 块、``story(action='list')`` 与
``story(action='view')`` 都不带项目身份与人类可读编号（``issue_key``）⇒ agent 每回合
必须额外 ``story view`` 才知道「我在哪个项目」。本文件锁住三处只读投影：

1. 注入的 bound-Story 块（resolved / done / archived / in-progress 全分支）带
   ``project_key`` + 项目名（有主路径附上）；未绑定 ⇒ 明确「无绑定项目」。
2. ``story(action='list')`` 每项补 ``project_id`` / ``project_key`` / ``issue_key``
   （历史无项目/无编号行字段**稳定存在**，空串）；limit / 总数 / 排序口径不回归。
3. ``story(action='view')`` 在 ``project_scope`` 旁补 ``issue_key``（不改变 scope 形状）。
"""

from __future__ import annotations

import ast
import importlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_context as pctx
from shepherd.flow import projects as P
from shepherd.tools import story_archive as sa

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO_ROOT / "src/shepherd/gateway/run_feishu.py"

#: ``from shepherd.tools import issue`` 可能拿到工具定义 dict ⇒ 按模块路径 import
IT = importlib.import_module("shepherd.tools.issue")

ALPHA_PATH = "/srv/alpha"
BETA_PATH = "/srv/beta"


# ══ 夹具 · Fixtures ══════════════════════════════════════════════════

@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """隔离 flow 库（项目 / Story 都落 tmp）."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    monkeypatch.setattr(pctx, "_story_id_provider", None)
    return SimpleNamespace(db_path=db_path)


@pytest.fixture
def two_projects(flow_env):
    """多项目 fixture：AAA/alpha 与 BBB/beta，各带主路径."""
    alpha = P.create_project("alpha", project_key="AAA")
    P.add_path("alpha", ALPHA_PATH, name="main", role="primary")
    beta = P.create_project("beta", project_key="BBB")
    P.add_path("beta", BETA_PATH, name="main", role="primary")
    return SimpleNamespace(alpha=alpha, beta=beta)


def _bound_story(project_name: str, *, status: str = "open") -> tuple[str, str]:
    """建一条 Story、绑到项目（自动发 issue_key）、按需改状态."""
    story = flow_db.create_issue(title=f"任务 {project_name}")
    P.bind_story(story.id, project_name, source="manual")
    if status != "open":
        conn = sqlite3.connect(flow_db.DB_PATH)
        conn.execute("UPDATE issues SET status = ? WHERE id = ?", (status, story.id))
        conn.commit()
        conn.close()
    fresh = flow_db.get_issue(story.id)
    return story.id, fresh.issue_key


def _story_context_fn():
    """AST 提取 ``_build_story_context``（网关模块不可 import：顶层起 WS 连接）.

    与既有用例同一提取纪律：剥掉函数体顶层的 from-import，注入真实依赖
    （全部指向本夹具的临时 flow 库）。
    """
    src = RUN_FEISHU.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_build_story_context"
    )
    fn.body = [n for n in fn.body if not isinstance(n, ast.ImportFrom)]
    ns = {
        "print": print,
        "get_issue": flow_db.get_issue,
        "get_story_phases": flow_db.get_story_phases,
        "ensure_schema": flow_db.ensure_schema,
        "recent_progress_logs": flow_db.recent_progress_logs,
        "resolve_context": pctx.resolve_context,
        "FRESHNESS_MINUTES": sa.FRESHNESS_MINUTES,
        "story_age_minutes": sa.story_age_minutes,
    }
    exec(  # noqa: S102 - 与既有 AST 提取用例同法（网关模块不可 import）
        compile(ast.Module(body=[fn], type_ignores=[]), "<rf:_build_story_context>", "exec"),
        ns,
    )
    return ns["_build_story_context"]


# ══ ① 注入的 bound-Story 块 ═══════════════════════════════════════════

class TestBoundStoryBlockProject:
    @pytest.mark.parametrize("status", ["open", "in_progress", "resolved", "done", "archived"])
    def test_all_status_branches_name_project(self, flow_env, two_projects, status):
        """resolved / done / archived / in-progress（含 open）各分支都带项目身份."""
        sid, key = _bound_story("beta", status=status)
        ctx = _story_context_fn()(sid)
        assert ctx is not None
        assert "· 项目：" in ctx
        assert "BBB" in ctx                      # project_key
        assert "beta" in ctx                     # 项目名
        assert two_projects.beta.id in ctx       # project_id
        assert BETA_PATH in ctx                  # 主路径
        assert "无绑定项目" not in ctx
        # 既有块内容不回归
        assert "来源与新鲜度" in ctx and status in ctx
        assert key and key.startswith("BBB-")

    def test_multi_project_blocks_do_not_mix_projects(self, flow_env, two_projects):
        """AAA 的块只说 AAA，BBB 的块只说 BBB（多项目下不串台）."""
        a_id, _ = _bound_story("alpha")
        b_id, _ = _bound_story("beta")
        fn = _story_context_fn()
        ctx_a, ctx_b = fn(a_id), fn(b_id)
        assert "AAA" in ctx_a and "alpha" in ctx_a and ALPHA_PATH in ctx_a
        assert "BBB" not in ctx_a and BETA_PATH not in ctx_a
        assert "BBB" in ctx_b and "beta" in ctx_b and BETA_PATH in ctx_b
        assert "AAA" not in ctx_b and ALPHA_PATH not in ctx_b

    def test_unbound_story_says_no_project(self, flow_env, two_projects):
        """未绑定项目的 Story：明确写出「无绑定项目」（不让模型靠猜）."""
        story = flow_db.create_issue(title="无项目需求")
        ctx = _story_context_fn()(story.id)
        assert ctx is not None
        assert "无绑定项目" in ctx
        assert "· 项目：" in ctx
        assert "AAA" not in ctx and "BBB" not in ctx
        assert "主路径" not in ctx

    def test_project_without_primary_path_still_names_project(self, flow_env):
        """管理型项目（无路径）仍带 key + 项目名，只是不附主路径."""
        P.create_project("gamma", project_key="GGG")
        sid, key = _bound_story("gamma")
        ctx = _story_context_fn()(sid)
        assert "GGG" in ctx and "gamma" in ctx
        assert "主路径" not in ctx
        assert key.startswith("GGG-")


# ══ ② story(action='list') 的项目 / issue_key 投影 ═══════════════════

class TestStoryListProjection:
    async def test_list_items_carry_project_and_issue_key(self, flow_env, two_projects):
        a_id, a_key = _bound_story("alpha")
        b_id, b_key = _bound_story("beta")
        plain = flow_db.create_issue(title="无项目历史行")

        out = json.loads(await IT.handler(action="list", limit=10))
        by_id = {item["id"]: item for item in out["stories"]}

        assert by_id[a_id]["project_id"] == two_projects.alpha.id
        assert by_id[a_id]["project_key"] == "AAA"
        assert by_id[a_id]["issue_key"] == a_key
        assert by_id[a_id]["issue_key"].startswith("AAA-")

        assert by_id[b_id]["project_id"] == two_projects.beta.id
        assert by_id[b_id]["project_key"] == "BBB"
        assert by_id[b_id]["issue_key"] == b_key
        assert by_id[b_id]["issue_key"].startswith("BBB-")

        # 历史行（无项目 / 无 key）：字段稳定存在 + 空串（既有约定，不伪造）
        row = by_id[plain.id]
        for field in ("project_id", "project_key", "issue_key"):
            assert field in row
            assert row[field] == ""

    async def test_list_limit_and_total_unchanged(self, flow_env, two_projects):
        """limit / 总数 / hint 口径不回归；截断项也带齐新字段."""
        _bound_story("alpha")
        _bound_story("beta")
        flow_db.create_issue(title="无项目历史行")

        out = json.loads(await IT.handler(action="list", limit=1))
        assert out["count"] == 3
        assert len(out["stories"]) == 1
        assert "仅显示前 1 条" in out["hint"]
        item = out["stories"][0]
        assert {"project_id", "project_key", "issue_key"} <= set(item)

    async def test_list_status_filter_keeps_projection(self, flow_env, two_projects):
        a_id, _ = _bound_story("alpha", status="resolved")
        _bound_story("beta", status="open")
        out = json.loads(await IT.handler(action="list", status="resolved"))
        ids = [i["id"] for i in out["stories"]]
        assert ids == [a_id]
        assert out["stories"][0]["project_key"] == "AAA"


# ══ ③ story(action='view') 的 issue_key 投影 ═════════════════════════

class TestStoryViewProjection:
    async def test_view_carries_issue_key_next_to_project_scope(self, flow_env, two_projects):
        sid, key = _bound_story("alpha")
        out = json.loads(await IT.handler(action="view", story_id=sid))
        assert out["issue_key"] == key
        assert out["issue_key"].startswith("AAA-")
        # project_scope 形状不变（#318 只在旁补 issue_key，不塞进 scope）
        scope = out["project_scope"]
        assert scope["bound"] is True
        assert scope["project"] == "alpha"
        assert scope["project_id"] == two_projects.alpha.id
        assert "issue_key" not in scope
        assert "project_key" not in scope

    async def test_view_unbound_has_empty_issue_key(self, flow_env, two_projects):
        story = flow_db.create_issue(title="无项目视图")
        out = json.loads(await IT.handler(action="view", story_id=story.id))
        assert "issue_key" in out
        assert out["issue_key"] == ""
        assert out["project_scope"]["bound"] is False

    async def test_view_issue_key_matches_db_row(self, flow_env, two_projects):
        """投影直接来自 Issue 行（不现算）—— 与库里的值逐字一致."""
        sid, _ = _bound_story("beta")
        stored = flow_db.get_issue(sid).issue_key
        out = json.loads(await IT.handler(action="view", story_id=sid))
        assert out["issue_key"] == stored
