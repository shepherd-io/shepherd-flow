"""P-Story · 项目绑定进 Story 生命周期 · 验收单测 · Acceptance tests.

设计依据 · Design: 设计文档「项目路径与搜索工具重构」v1.0
  —— §4.2 P3（与 Story 生命周期结合：``story(action="create")`` 带 project / ``story(action="view")`` 展示范围 /
     未绑定 + 大范围搜索 ⇒ 温和提示）
     §P0（Story <-> Project **可选**绑定：0 个 ⇒ 未知范围 = 通用行为 + 温和提示）

本文件断言的 3 件事（= 本卡的三项交付）：

  1. ⭐ ``story(action="create", project=...)`` ⇒ **创建时即绑定**；**未给** ⇒ **不绑**（输出里
     **不含** ``project_scope`` ⇒ 与改动前逐字一致）；**给了但不存在** ⇒
     **明确报错 + 可用清单**，且 **Story 不创建**（不留「以为绑上了、其实没绑」的半成品，
     否则重试一次就是一张重复单）
  2. ⭐ ``story(action="view")`` 展示「本次范围」：已绑定 ⇒ ``project`` / ``paths[{name, path, role}]`` /
     ``primary``；未绑定 ⇒ **明确写出**「未绑定项目（搜索范围 = 未限定）」
  3. ⭐ 未绑定 + **大范围**搜索 ⇒ **温和提示**（含「怎么建」）+ **不阻断**（搜索结果照常返回）；
     已绑定 / 小范围 ⇒ **没有**这条提示（噪音边界），且同一 root 只提示**一次**

⚠️ 边界：本文件不碰 ``flow/db.py`` 表结构、不改 ``project_context.py`` 的解析逻辑
（只**调用**它）；``story(action="view")`` 只展示**被查看的那张** Story 的范围（不是会话焦点）。
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_context as pctx
from shepherd.flow import projects as P

#: ``from shepherd.tools import story`` 可能拿到工具定义 dict（同名导出遮蔽）⇒ 按模块路径 import
SC = importlib.import_module("shepherd.tools.story")
SV = importlib.import_module("shepherd.tools.story")
ST = importlib.import_module("shepherd.tools.search_tool")

#: 测试用项目路径（**中性绝对路径** —— 本仓是开源仓库，不写任何主机真实路径）
FLOW_PATH = "/srv/shepherd-flow"
FLUTE_PATH = "/srv/shepherd-flute"

#: 大范围判定阈值（与工具同一口径：距 ``/`` 深度 ≤ 2）
BROAD_MAX_DEPTH = 2


# ── helpers ──────────────────────────────────────────────────────────

def _story_count() -> int:
    conn = sqlite3.connect(flow_db.DB_PATH)
    try:
        return conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
    finally:
        conn.close()


def _noisy_broad_root() -> Path:
    """深度 = 2 的临时目录（``/tmp/<name>``）—— 未绑定 + 大范围的触发条件."""
    return Path("/tmp") / f"pstory-broad-{os.getpid()}"


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """干净世界：**没有** Project、**没有**当前 Story（= 改动前的世界）."""
    monkeypatch.delenv("SHEPHERD_STORY_ID", raising=False)
    pctx.set_story_id_provider(None)
    yield SimpleNamespace(tmp=tmp_path)
    pctx.set_story_id_provider(None)


@pytest.fixture
def project(env):
    """一个**双路径**项目：primary + secondary（含别名）."""
    # 先把新库建到完整 schema：若先手建 accounts 表，库会变成「非 fresh 且缺基线标记」
    # = unknown，基线闸门会拒绝后续自愈 DDL（生产路径不会先手建 accounts）。
    flow_db.ensure_schema()
    # #149：成员写路径走 canonical 解析 ⇒ 测试占位 created_by="human" 需可解析
    _c = sqlite3.connect(flow_db.DB_PATH)
    try:
        _c.execute(
            "CREATE TABLE IF NOT EXISTS accounts (uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'human',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " owner_uid TEXT NOT NULL DEFAULT '',"
            " authz_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        _c.execute("INSERT OR REPLACE INTO accounts (uid, kind) VALUES ('human', 'human')")
        _c.commit()
    finally:
        _c.close()
    P.create_project("shepherd", description="框架本体", created_by="human", project_key="SHPR")
    P.add_path("shepherd", FLOW_PATH, name="flow", role="primary")
    P.add_path("shepherd", FLUTE_PATH, name="flute", role="secondary")
    return P.get_project("shepherd")


@pytest.fixture
def broad_root():
    """一个**大范围**搜索 root（深度 ≤ 2）+ 里面一个可搜到的文件."""
    root = _noisy_broad_root()
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    (root / "note.txt").write_text("needle-in-broad\n", encoding="utf-8")
    yield root
    shutil.rmtree(root, ignore_errors=True)


# ══ 验收 ① · story(action="create") 带项目 ══════════════════════════

async def test_create_with_project_binds_at_creation(env, project):
    """⭐ 给了 project（**名字**）⇒ 创建时即绑定 + 返回值带本次范围."""
    out = json.loads(await SC.handler(action="create", entity="story", title="带项目创建", project="shepherd"))

    assert out["created"] == "story"
    binding = P.active_binding(out["id"])
    assert binding is not None, "创建时应当已绑定项目"
    assert binding.project_id == project.id
    # 项目归属落在 Issue 行上：不再写 legacy_story_project_bindings
    assert P.list_bindings(out["id"]) == []

    scope = out["project_scope"]
    assert scope["bound"] is True
    assert scope["project"] == "shepherd"
    assert scope["project_id"] == project.id
    assert scope["primary"] == FLOW_PATH
    assert scope["paths"] == [
        {"name": "flow", "path": FLOW_PATH, "role": "primary"},
        {"name": "flute", "path": FLUTE_PATH, "role": "secondary"},
    ]


async def test_create_with_project_id_also_works(env):
    """⭐ project 参数接受 **id**（与数据层 ``get_project_opt`` 同口径）."""
    proj = P.create_project("flute-project", project_key="FLUTE")
    P.add_path("flute-project", FLUTE_PATH, role="primary")

    out = json.loads(await SC.handler(action="create", entity="story", title="按 id 创建", project=proj.id))
    binding = P.active_binding(out["id"])
    assert binding is not None and binding.project_id == proj.id
    assert out["project_scope"]["primary"] == FLUTE_PATH


async def test_create_without_project_keeps_todays_behaviour(env, project):
    """⭐ **正向对照**：未给 project ⇒ **不绑**，输出**不含** project_scope（零回归）.

    即使「项目已存在」也**不自动绑** —— 绑定只由显式参数（或人类动作）决定。
    """
    out = json.loads(await SC.handler(action="create", entity="story", title="不带项目"))

    assert out["created"] == "story"
    assert "project_scope" not in out
    assert "project_scope_error" not in out
    assert P.active_binding(out["id"]) is None

    # phase / task 照旧可用（project 只对 entity='story' 生效，不干扰层级创建）
    phase = json.loads(await SC.handler(action="create", entity="phase", title="阶段一", story_id=out["id"]))
    assert phase["created"] == "phase"
    task = json.loads(await SC.handler(action="create", 
        entity="task", title="任务一", story_id=out["id"], phase_id=phase["id"]
    ))
    assert task["created"] == "task"


async def test_unknown_project_reports_available_and_creates_nothing(env, project):
    """⭐ 给了但项目不存在 ⇒ **明确报错 + 可用清单**，且 **Story 不创建**（不静默、不半成品）."""
    before = _story_count()
    out = json.loads(await SC.handler(action="create", entity="story", title="项目不存在", project="nope"))

    assert "error" in out and "nope" in out["error"]
    assert "未创建" in out["message"]                 # 明确说出「Story 没建」
    assert out["available_project_names"] == ["shepherd"]   # 可用清单交给模型自纠
    assert out["available_projects"][0]["id"] == project.id
    assert "hint" in out
    assert _story_count() == before, "项目不存在时不应创建 Story"


async def test_unbound_creation_is_unchanged_across_the_board(env):
    """⭐ 零回归（极端面）：没有项目、没有 Story 上下文 ⇒ 创建照旧成功且**不绑**."""
    out = json.loads(await SC.handler(action="create", entity="story", title="裸创建"))
    assert out["created"] == "story" and out["status"]
    assert P.list_bindings(out["id"]) == []
    # 空字符串 / 纯空格 = 没给（不报错、不绑）
    for blank in ("", "   "):
        out = json.loads(await SC.handler(action="create", entity="story", title="空白 project", project=blank))
        assert out["created"] == "story"
        assert "project_scope" not in out
        assert P.active_binding(out["id"]) is None


# ══ 验收 ② · story(action="view") 展示「本次范围」 ═════════════════════════════

async def test_view_shows_scope_when_bound(env, project):
    """⭐ 已绑定 ⇒ ``project`` / ``paths[{name, path, role}]`` / ``primary`` 都在."""
    story = flow_db.create_story("范围展示用例")
    P.bind_story(story.id, "shepherd", bound_by="human", source="manual")

    out = json.loads(await SV.handler(action="view", story_id=story.id))
    scope = out["project_scope"]

    assert scope["bound"] is True
    assert scope["project"] == "shepherd"
    assert scope["project_id"] == project.id
    assert scope["primary"] == FLOW_PATH
    assert scope["paths"] == [
        {"name": "flow", "path": FLOW_PATH, "role": "primary"},
        {"name": "flute", "path": FLUTE_PATH, "role": "secondary"},
    ]
    assert "note" not in scope                      # 有范围 ⇒ 不需要「未绑定」那句话


async def test_view_makes_unbound_explicit(env, project):
    """⭐ 未绑定 ⇒ **明确写出来**（可见性：agent 与人都不该靠猜有没有范围约束）."""
    story = flow_db.create_story("未绑定用例")

    out = json.loads(await SV.handler(action="view", story_id=story.id))
    scope = out["project_scope"]

    assert scope["bound"] is False
    assert scope["project"] is None and scope["primary"] is None
    assert scope["paths"] == []
    assert scope["note"] == SV._VIEW_UNBOUND_NOTE
    assert "未绑定项目" in scope["note"] and "未限定" in scope["note"]

    # 看的是**被查看的那张** Story 的范围，不是会话焦点
    bound_story = flow_db.create_story("焦点已绑定")
    P.bind_story(bound_story.id, "shepherd", source="manual")
    pctx.set_story_id_provider(lambda: bound_story.id)

    out = json.loads(await SV.handler(action="view", story_id=story.id))
    assert out["project_scope"]["bound"] is False
    out = json.loads(await SV.handler(action="view", story_id=bound_story.id))
    assert out["project_scope"]["bound"] is True and out["project_scope"]["primary"] == FLOW_PATH


async def test_view_shape_is_the_single_source_of_truth(env, project):
    """形状**不另造**：``story(action="view")`` 的 project_scope 与 ``context_dict`` 逐字段一致."""
    story = flow_db.create_story("形状一致性")
    P.bind_story(story.id, "shepherd", source="manual")

    out = json.loads(await SV.handler(action="view", story_id=story.id))
    expected = pctx.context_dict(pctx.resolve_context(story.id))
    assert expected is not None
    scope = dict(out["project_scope"])
    bound = scope.pop("bound")
    assert bound is True
    assert scope == expected


# ══ 验收 ③ · 未绑定 + 大范围搜索 ⇒ 温和提示（不阻断）═════════════════

async def test_unbound_broad_search_hints_and_still_searches(env, broad_root):
    """⭐ 大范围搜索**照常执行**（结果在），尾部多一条**温和提示**（含怎么建）."""
    ST.reset_unbound_scope_hints()
    assert len(broad_root.parts) - 1 <= BROAD_MAX_DEPTH      # 前置：这确实是大范围

    out = await ST.search_files("needle-in-broad", str(broad_root))

    assert "needle-in-broad" in out, "提示不得阻断搜索（结果必须照常返回）"
    assert "要不要" in out and "Project" in out
    assert "create_project" in out                     # 「怎么建」的具体一行
    assert "story" in out                       # 建好之后怎么带上范围
    assert str(broad_root) in out                      # 提示里点名本次范围


async def test_hint_is_once_per_root(env, broad_root):
    """⭐ 「首次大范围搜索」（设计 §P3）：同一个 root 只提示一次（不刷屏）."""
    ST.reset_unbound_scope_hints()

    first = await ST.search_files("needle-in-broad", str(broad_root))
    assert "要不要" in first

    second = await ST.search_files("needle-in-broad", str(broad_root))
    assert "要不要" not in second
    assert "needle-in-broad" in second                 # 提示走了，搜索照旧


async def test_no_hint_when_scope_is_narrow_or_bound(env, broad_root):
    """噪音边界：**小范围**（项目级路径）与**已绑定** ⇒ 都没有这条提示."""
    ST.reset_unbound_scope_hints()

    narrow = env.tmp / "work"
    narrow.mkdir()
    (narrow / "a.txt").write_text("needle-narrow\n", encoding="utf-8")
    out = await ST.search_files("needle-narrow", str(narrow))
    assert "needle-narrow" in out
    assert "要不要" not in out, "小范围不该提示（提示要有边界，否则等于噪音）"

    # 已绑定 ⇒ 范围已由项目给出，无需提示
    P.create_project("shepherd", project_key="SHPR")
    P.add_path("shepherd", str(broad_root), name="broad", role="primary")
    story = flow_db.create_story("已绑定项目")
    P.bind_story(story.id, "shepherd", source="manual")
    pctx.set_story_id_provider(lambda: story.id)
    ST.reset_unbound_scope_hints()

    out = await ST.search_files("needle-in-broad")      # path 省略 ⇒ 项目全部路径
    assert "needle-in-broad" in out
    assert "要不要" not in out, "已绑定项目时不该提示"
