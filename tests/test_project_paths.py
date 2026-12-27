"""P-Core · 「项目路径（Project Paths）」数据层 · 验收单测 · Acceptance tests.

设计依据 · Design: 设计文档「项目路径与搜索工具重构」v1.0
  —— §4.2 P0-P5（概念 / 数据模型 / 工具侧行为 / 生命周期 / 边界）
     §九 1（一个 Story 绑一个项目）/ §十（唯一默认 primary + 多路径在搜索侧聚合 + 别名）

本文件断言的是**本卡 4 条验收 + 迁移一条**:

  1. ⭐ 一个 Story 绑**第二个** Project ⇒ **被拒绝**（归属是单值列 + 已编号不可换的触发器）
     —— 判据必须是**库约束**，故额外用「绕过 API 直接 UPDATE」自证
  2. ⭐ 已编号的 Issue（绑定即编号）**不能解绑、不能换项目**
  3. ⭐ 多路径项目正确返回 **primary + 全部路径**
  4. ⭐ 正向对照：**无 Project 的 Story ⇒ 查询返回空、不报错**
  5. 迁移：在**既有 flow.db 的副本**上跑 ``ensure_schema`` ⇒ 既有数据完好 + 新表就位

⚠️ 边界：本文件**不碰工具层**（P-Tools 另卡）、**不碰搜索工具**（S 系列另卡）。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import projects as P


#: 生产库（**只用于复制**出副本 —— 绝不写它）。
#:
#: 解析走**框架路径出口**，不用 ``Path.home()``：跑这段代码的可能是本机实例，
#: 也可能是外部工具（Claude Code / Codex 等）或另一个 profile —— 那些上下文的 HOME
#: 与生产实例不一定相同，``Path.home()`` 会指到一个**假库**（甚至空壳），
#: 用例就会以假前提跑下去。需要指定时用显式环境变量 ``SHEPHERD_PROD_FLOW_DB``。
def _resolve_prod_flow_db() -> str:
    explicit = os.environ.get("SHEPHERD_PROD_FLOW_DB", "").strip()
    if explicit:
        return explicit
    from shepherd.paths import get_flow_db_path

    return str(get_flow_db_path())


def _is_real_flow_db(path: str) -> bool:
    """**真库**判据：存在 **且** 含预期表。

    为什么不只判「文件存在」：WAL 模式下一次连接就会留下一个 4096 字节、**零张表**
    的空壳文件 —— 只判存在的话，空壳会骗过跳过条件，用例把它当生产库复制，
    然后在 ``no such table`` 上失败（或以假前提"通过"）。
    """
    if not path or not os.path.exists(path):
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='issues'"
        ).fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


PROD_FLOW_DB = _resolve_prod_flow_db()


def _is_legacy_flow_db(path: str) -> bool:
    """**迁移前**的老库判据：是真库 **且** 还没有 P-Core 的三张表。

    为什么不用「有 flow.db」当判据：有库 ≠ 有**迁移前**的库。生产库一旦迁过，
    P-Core 表就在里面了，用例的前提（"既有库还没有 P-Core 的表"）**不再成立** ——
    这时它应当**跳过**，而不是拿一个前提已变的库跑下去然后失败。
    """
    if not _is_real_flow_db(path):
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return not (P_CORE_TABLES & {r[0] for r in rows})


P_CORE_TABLES = {"projects", "project_paths"}

#: 迁移前的老库才满足下面这条用例的**前提**（"既有库还没有 P-Core 的表"）
HAS_LEGACY_FLOW_DB = _is_legacy_flow_db(PROD_FLOW_DB)

#: 测试用项目路径（**中性绝对路径** —— 本仓是开源仓库，不写任何主机真实路径）
FLOW_PATH = "/srv/shepherd-flow"
FLUTE_PATH = "/srv/shepherd-flute"
OUTSIDE_PATH = "/srv/outside/x.md"


# ── helpers ──────────────────────────────────────────────────────────

def _raw(db_path: str, sql: str, params: tuple = ()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _index_rows(db_path: str, table: str) -> dict:
    return {r["name"]: dict(r) for r in _raw(db_path, f"PRAGMA index_list('{table}')")}


def _snapshot(db_path: str) -> SimpleNamespace:
    """既有库的**全表快照**（表集合 + 逐表行数 + 完整性 + Story 行内容）.

    行数逐表对比是「不破坏既有数据」最直接的证据；Story 行内容再证一次
    「不是只改了行数、没改内容」。
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tables = sorted(
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not r["name"].startswith("sqlite_")
        )
        counts = {
            t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables
        }
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        stories = [
            tuple(r)
            for r in conn.execute(
                "SELECT id, title, status FROM issues ORDER BY id"
            )
        ]
    finally:
        conn.close()
    return SimpleNamespace(
        tables=tables, counts=counts, integrity=integrity, stories=stories
    )


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db（conftest 已隔离审计库；这里显式把 flow.db 也钉到 tmp）."""
    flow_path = str(tmp_path / "flow-pcore.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()

    # #149：成员写路径走 canonical 解析 ⇒ 测试占位 created_by="human" 需可解析
    _c = sqlite3.connect(flow_path)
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
    return SimpleNamespace(db=flow_path, tmp=tmp_path)


@pytest.fixture
def story(env):
    """一条没有项目归属的 Story（起点：无 Project ⇒ 通用行为）."""
    created = flow_db.create_story("一个还没定范围的需求", assignee="agent-a")
    return created


# ══ 验收 1 · 一个 Story 最多一条有效绑定（唯一索引在数据层保证）════════

def test_story_cannot_bind_second_project(env, story):
    """Issue 已归属项目 ⇒ 再绑别的项目被拒（编号前缀含项目 KEY，不做移动）."""
    shepherd = P.create_project("shepherd", created_by="human", project_key="SHPR")
    other = P.create_project("flute-project", created_by="human", project_key="FLUTE")

    first = P.bind_story(
        story.id, "shepherd", bound_by="human", reason="本任务在 shepherd", source="manual"
    )
    assert first.project_id == shepherd.id
    assert first.is_active

    with pytest.raises(P.BindingConflict) as ei:
        P.bind_story(story.id, other.id, source="manual")
    assert "已属于项目" in str(ei.value)
    assert P.active_binding(story.id).project_id == shepherd.id

    # 绕过 API 直接改 project_id 同样被拒（触发器兜底）
    conn = sqlite3.connect(env.db)
    try:
        with pytest.raises(sqlite3.IntegrityError) as raw_ei:
            conn.execute(
                "UPDATE issues SET project_id = ? WHERE id = ?",
                (other.id, story.id),
            )
    finally:
        conn.close()
    assert "issue_project_immutable" in str(raw_ei.value)

    # 同项目重复绑 = 幂等（返回同一归属，不产生第二行/第二个号）
    again = P.bind_story(story.id, "shepherd", source="manual")
    assert again.project_id == shepherd.id
    assert P.active_binding(story.id).project_id == shepherd.id


# ══ 验收 2 · 解绑 != 删历史 ═════════════════════════════════════════

def test_numbered_issue_cannot_unbind_or_move(env, story):
    """已编号的 Issue 不能解绑、不能换项目；归属以行上的 project_id 为准."""
    P.create_project("shepherd", project_key="SHPR")
    P.create_project("flute-project", project_key="FLUTE")

    binding = P.bind_story(story.id, "shepherd", bound_by="human", source="manual")
    assert binding.project_id
    key = P._connect().execute(
        "SELECT issue_key FROM issues WHERE id = ?", (story.id,)
    ).fetchone()[0]
    assert key  # 绑定即分配编号

    with pytest.raises(P.ProjectConflict) as ei:
        P.unbind_story(story.id, unbound_by="human")
    assert "不能解绑项目" in str(ei.value)

    with pytest.raises(P.BindingConflict):
        P.bind_story(story.id, "flute-project", source="manual")

    assert P.active_binding(story.id).project_id == binding.project_id
    assert P.resolve_story_project(story.id).project_name == "shepherd"


# ══ 验收 3 · 多路径项目：primary + 全部路径 ═════════════════════════

def test_multi_path_project_returns_primary_and_all_paths(env, story):
    """⭐ 多路径项目能正确返回 **primary + 全部路径**（§十「唯一默认 + 搜索侧聚合」）."""
    P.create_project("shepherd", description="牧羊人框架本体", created_by="human", project_key="SHPR")
    P.add_path("shepherd", FLOW_PATH, name="flow", role="primary")
    P.add_path("shepherd", FLUTE_PATH, name="flute", role="secondary")
    P.bind_story(story.id, "shepherd", source="manual")

    ctx = P.resolve_story_project(story.id)
    assert ctx is not None
    assert ctx.project_name == "shepherd"
    assert ctx.project_id == P.get_project("shepherd").id

    # ① 唯一默认：单文件类工具 / terminal workdir 用 primary
    assert ctx.primary == FLOW_PATH
    # ② 搜索类工具用**全部**路径，且 primary 在前（顺序稳定）
    assert ctx.all_paths == [FLOW_PATH, FLUTE_PATH]
    # ③ 别名寻址（§十 强化建议）
    assert ctx.path_for("flow") == FLOW_PATH
    assert ctx.path_for("flute") == FLUTE_PATH
    assert ctx.path_for("nope") is None and ctx.path_for("") is None

    # ④ 数据层的两条口径都是同一个来源（list_paths / primary_path）
    assert [p.path for p in P.list_paths("shepherd")] == ctx.all_paths
    assert [(p.name, p.role) for p in P.list_paths("shepherd")] == [
        ("flow", "primary"),
        ("flute", "secondary"),
    ]
    assert P.primary_path("shepherd") == ctx.primary

    # ⑤ 越界**可见**（判定供 P-Tools 标注 + 审计；本层**不硬拦**）
    assert ctx.contains(FLOW_PATH + "/src/shepherd/flow/projects.py")
    assert ctx.contains(FLOW_PATH + "/src/../src/flow/projects.py")   # 词法规范化
    assert not ctx.contains(OUTSIDE_PATH)
    assert not ctx.contains("relative/path")        # 非绝对 ⇒ 不在范围内，不报错
    assert ctx.binding.is_active


# ══ 验收 4 · 正向对照：无 Project ⇒ 返回空、不报错 ══════════════════

def test_story_without_project_returns_empty_without_error(env, story):
    """⭐ 正向对照：**无 Project 的 Story ⇒ 查询返回空、不报错**（§P0「0 个」分支）."""
    assert P.resolve_story_project(story.id) is None
    assert P.active_binding(story.id) is None
    assert P.list_bindings(story.id) == []

    # 连"这个 Story 根本不存在"也只回答「没有」，不抛异常
    assert P.resolve_story_project("story-从未存在") is None
    assert P.active_binding("story-从未存在") is None
    assert P.list_bindings("story-从未存在") == []
    assert P.resolve_story_project("") is None
    assert P.active_binding("") is None
    assert P.list_bindings("") == []

    # 无项目时**通用行为不受影响**：项目表为空，Story 本身仍在
    assert P.list_projects() == []
    assert P.get_project_opt("shepherd") is None
    assert flow_db.get_story(story.id).title == "一个还没定范围的需求"


# ══ 迁移 · 既有 flow.db 的副本上跑通，且不破坏既有数据 ═══════════════

@pytest.mark.skipif(
    not HAS_LEGACY_FLOW_DB,
    reason="本机无**迁移前**的既有 flow.db（判据：真库 且 尚无 P-Core 表）",
)
def test_migration_on_existing_db_copy_preserves_data(tmp_path, monkeypatch):
    """验收：migration 能在**既有 flow.db 的副本**上跑通，且**不破坏既有数据**.

    做法（沿用 C3 老库实测先例）: **sqlite3 backup API** 复制完整库
    （不是 ``cp`` —— WAL 模式下 cp 可能丢掉尚未 checkpoint 的提交）
    → 跑 ``ensure_schema()``（= P-Core 的「迁移」）→ 逐表行数 + 完整性 + Story 内容对比。
    """
    copy_path = str(tmp_path / "flow-existing.db")
    src = sqlite3.connect(PROD_FLOW_DB)
    dst = sqlite3.connect(copy_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    before = _snapshot(copy_path)
    assert before.integrity == "ok"
    assert not (P_CORE_TABLES & set(before.tables))   # 前提：既有库还没有 P-Core 的表

    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", copy_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", copy_path)

    flow_db.ensure_schema()                            # ← 「迁移」

    after = _snapshot(copy_path)
    assert after.integrity == "ok"                     # ① 库仍完好
    assert P_CORE_TABLES <= set(after.tables)          # ② 新表就位
    assert set(before.tables) <= set(after.tables)     # ③ 既有表一张不少
    assert {t: after.counts[t] for t in before.tables} == before.counts  # ④ 逐表行数零损失
    assert after.stories == before.stories             # ⑤ Story 行内容一字未改

    # ⑥ 新表在**老库**上确实可用（约束也建起来了，不是空壳）
    assert "idx_pp_primary" in _index_rows(copy_path, "project_paths")
    assert "idx_prj_name" in _index_rows(copy_path, "projects")
    # ⑦ 退役的旧绑定表不再建于新库（唯一真相 = issues.project_id）
    conn = sqlite3.connect(copy_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_story_project_bindings'"
        ).fetchone()
    finally:
        conn.close()
    assert exists is None


# ══ 结构不变式（另外三条：命名 / 路径 / primary 唯一）═════════════════

def test_project_crud_rename_and_name_uniqueness(env):
    """建 / 查（id 与 name 双向）/ 改 / 列表 + 重名拒绝."""
    a = P.create_project("shepherd", description="框架本体", created_by="human", project_key="SHPR")
    assert a.id.startswith("project-") and a.created_at and a.created_by == "human"
    assert P.get_project(a.id).name == "shepherd"
    assert P.get_project("shepherd").id == a.id                 # 调用方按名引用（§P3）
    assert [p.name for p in P.list_projects()] == ["shepherd"]

    renamed = P.update_project("shepherd", name="shepherd-flow", description="改名后")
    assert (renamed.name, renamed.description) == ("shepherd-flow", "改名后")
    assert P.get_project_opt("shepherd") is None                 # 旧名不再可达
    assert P.update_project("shepherd-flow").description == "改名后"   # 不给字段 = 不动

    P.create_project("flute", project_key="FLUTE")
    with pytest.raises(P.ProjectConflict):
        P.create_project("flute", project_key="FLUTE")           # 重名
    with pytest.raises(P.ProjectConflict):
        P.update_project("flute", name="shepherd-flow")           # 改到已存在的名
    with pytest.raises(P.ProjectNotFound):
        P.get_project("nope")
    with pytest.raises(P.ProjectError):
        P.create_project("   ", project_key="EMPTY")              # 空名
    assert {p.name for p in P.list_projects()} == {"shepherd-flow", "flute"}


def test_path_structure_invariants(env):
    """路径：**唯一默认 primary** / 路径与别名不重复（空别名可多条）/ 必须绝对路径."""
    P.create_project("p", project_key="P1")
    pri = P.add_path("p", "/srv/a", name="a")                     # 默认 role=primary
    assert pri.role == "primary" and pri.is_primary

    # ① 一个项目至多一条 primary（§十「唯一默认」）—— 不静默降级别人，让调用方显式表达
    with pytest.raises(P.ProjectConflict) as ei:
        P.add_path("p", "/srv/b", name="b")
    assert "primary" in str(ei.value)

    # ② 同项目内路径不重复
    with pytest.raises(P.ProjectConflict):
        P.add_path("p", "/srv/a", name="a2", role="secondary")
    # ③ 同项目内别名不重复
    with pytest.raises(P.ProjectConflict):
        P.add_path("p", "/srv/c", name="a", role="secondary")

    # ④ 空别名允许多条（不是每条路径都必须起名）；带别名的用别名寻址
    P.add_path("p", "/srv/c", name="c", role="secondary")
    P.add_path("p", "/srv/d", role="secondary")                   # 空别名
    P.add_path("p", "/srv/d2", role="secondary")                  # 空别名（第二条也不冲突）
    # ⑤ 规范化：尾斜杠 / ``..`` 归一到同一路径；相对路径直接拒
    assert P.add_path("p", "/srv/e/", role="secondary").path == "/srv/e"
    with pytest.raises(P.ProjectError):
        P.add_path("p", "relative/x")
    with pytest.raises(P.ProjectError):
        P.add_path("p", "", role="secondary")
    # ⑥ role 取值受限（Python 侧友好报错；库上另有 CHECK 兜底）
    with pytest.raises(P.ProjectError):
        P.add_path("p", "/srv/f", role="tertiary")

    assert P.primary_path("p") == "/srv/a"
    assert [x.path for x in P.list_paths("p")] == [
        "/srv/a", "/srv/c", "/srv/d", "/srv/d2", "/srv/e"
    ]                                                             # primary 在前

    # ⑦ 删除：按别名 / 按路径 / 查无
    assert P.remove_path("p", name="c") is True
    assert P.remove_path("p", path="/srv/d") is True
    assert P.remove_path("p", name="nope") is False               # 查无不报错
    assert P.remove_path("p", path="/srv/never") is False
    with pytest.raises(P.ProjectError):
        P.remove_path("p")                                        # 两个都不给 ⇒ 无法判定
    assert [x.path for x in P.list_paths("p")] == ["/srv/a", "/srv/d2", "/srv/e"]

    # ⑧ 删掉 primary ⇒ 项目可只剩 secondary；primary_path 返回 None（调用方退化，不报错）
    assert P.remove_path("p", path="/srv/a") is True
    assert P.primary_path("p") is None
    assert len(P.list_paths("p")) == 2


def test_bind_requires_existing_story_and_project(env, story):
    """绑定前置条件由**库的 FK**保证（应用层只做可读翻译）."""
    P.create_project("p", project_key="P1")
    with pytest.raises(P.ProjectNotFound):
        P.bind_story(story.id, "不存在的项目")
    with pytest.raises(P.StoryNotFound):
        P.bind_story("story-从未存在", "p")
    with pytest.raises(P.ProjectError):
        P.bind_story("", "p")
    with pytest.raises(P.ProjectError):
        P.unbind_story("")
    assert P.list_bindings(story.id) == []            # 失败的绑定一条都没落库


# ══ 项目引用解析 · 全仓唯一解析点（#255）══════════════════════════════════

def test_resolve_project_ref_accepts_id_key_and_name(env):
    """`resolve_project_ref` 同时接受 id / project_key / name，并如实报告命中形态."""
    project = P.create_project("示例项目", project_key="XL")

    for ref in (project.id, "XL", "xl", "示例项目"):
        resolved = P.resolve_project_ref(ref)
        assert resolved.project is not None and resolved.project.id == project.id

    assert P.resolve_project_ref(project.id).outcome == P.PROJECT_REF_ID
    assert P.resolve_project_ref("XL").outcome == P.PROJECT_REF_PROJECT_KEY
    assert P.resolve_project_ref("示例项目").outcome == P.PROJECT_REF_NAME

    # 未知 / 空引用 ⇒ not_found（不带候选、不抛）
    for ref in ("no-such-project", "", "   "):
        resolved = P.resolve_project_ref(ref)
        assert resolved.project is None
        assert resolved.outcome == P.PROJECT_REF_NOT_FOUND
        assert resolved.candidates == ()

    # get_project_opt 走同一解析点（KEY 现在也能查到）
    assert P.get_project_opt("XL").id == project.id
    assert P.get_project_opt("示例项目").id == project.id
    assert P.get_project_opt("no-such-project") is None


def test_resolve_project_ref_reports_ambiguity(env):
    """跨形态撞名（A 的 project_key == B 的 name）⇒ ambiguous + 全部候选，**不挑一个**."""
    first = P.create_project("项目甲", project_key="XL")
    second = P.create_project("XL", project_key="B2")

    resolved = P.resolve_project_ref("XL")

    assert resolved.project is None
    assert resolved.outcome == P.PROJECT_REF_AMBIGUOUS
    assert {candidate.id for candidate in resolved.candidates} == {first.id, second.id}
    # 歧义的 fail-closed：get_project_opt 不猜，返回 None
    assert P.get_project_opt("XL") is None


def test_resolve_project_ref_is_the_one_shared_resolver(env):
    """gate / API 短路径与数据层共用同一解析结果（同一 ref 得到同一 id）."""
    from shepherd.flow import gate as G

    project = P.create_project("示例项目", project_key="XL")
    for ref in (project.id, "XL", "示例项目"):
        assert G.resolve_project_id(ref) == project.id
    assert G.resolve_project_id("no-such-project") is None
