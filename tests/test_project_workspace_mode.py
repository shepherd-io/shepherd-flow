"""项目工作区模式（041）· ``projects.workspace_mode`` 数据层 + 三处入口 + 读面。

真源 · Source of truth:

- ``docs/design/glossary.md``「项目与工作区（workspace_mode）」——
  ``integrated`` 项目挂了工程路径 / ``none`` **管理型项目**（没有工程）
- ``docs/contracts/api-v1.yaml`` —— ``Project.workspace_mode``
- ``src/shepherd/migrations/041_project_workspace_mode.sql`` —— 列 + 事实回填

本卡断言五件事（每件都是**可失败**的判据，不是「跑通就算」）:

1. **数据层** —— ``none`` 无路径可建；``integrated`` 默认；非法值报错且**不落库**；
   新库 CHECK 兜底。
2. **老库回填** —— 有 ``project_paths`` 行 ⇒ ``integrated``，一条都没有 ⇒ ``none``；
   迁移文件与运行时自愈**两条路**都验；重复执行幂等，且**不**在事后按「今天有没有
   路径」反复改写（把路径删光不会把 integrated 改成 none）。
3. **``add_path``** —— ``none`` 项目第一次挂路径**同一事务**转 ``integrated`` + primary；
   显式 ``secondary`` 被拒；失败回滚不留「mode=integrated 但无路径」半状态。
4. **三处入口行为一致** —— CLI / 工具：``integrated`` 无路径 ⇒ 报错（提示可用 none）、
   ``none`` 带路径 ⇒ 报错（不静默忽略、不自动转）；``none`` 成功创建并如实上屏。
5. **读面** —— ``GET /v1/projects`` 每项带 ``workspace_mode``；``paths=[]`` 不是异常。

⚠️ 跑法（只跑本批，不全量）:
``pytest tests/test_project_workspace_mode.py -q``
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import projects as P
import shepherd.cli as cli
import shepherd.tools.project_tool as pt

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (
    REPO_ROOT / "src" / "shepherd" / "migrations" / "041_project_workspace_mode.sql"
)


# ── helpers ──────────────────────────────────────────────────────────


def _pin_flow_db(monkeypatch, path: str) -> None:
    """把 flow.db 钉到 ``path``（两个模块别名都要改：``src.`` 前缀的那份也读它）。"""
    for name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover - src.* 别名可能不存在
            continue
        monkeypatch.setattr(module, "DB_PATH", path)
        monkeypatch.setattr(module, "FLOW_DB_PATH", path)


@pytest.fixture(autouse=True)
def cli_identity_ledger(tmp_path, monkeypatch):
    """CLI 建项目要求 owner 在身份账本里；测试给一个固定 human."""
    from shepherd.identity_store import IdentityStore

    path = str(tmp_path / "cli-identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    with IdentityStore(path) as store:
        store.create_identity("human", uid="0000000000000001", handle="cli-test")
        # #149：工具 _create_now 的调用方 agent 成员也走 canonical 解析（账本）
        store.create_identity("agent", uid="0000000000000009", handle="tool-caller")
        # #149：授权人 human:<open_id> 写边界归一到 canonical UID
        store.bind("feishu", "open_id", "ou_user", "0000000000000001")


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _mode_in_db(project_id: str) -> str:
    conn = _connect(flow_db.DB_PATH)
    try:
        rows = conn.execute(
            "SELECT workspace_mode FROM projects WHERE id = ?", (project_id,)
        ).fetchall()
    finally:
        conn.close()
    assert rows, f"没有项目 {project_id}"
    return str(rows[0]["workspace_mode"])


def _project_count() -> int:
    """``projects`` 行数 —— 表**还没建**（一次都没写过）就是 0，不报 no such table。"""
    conn = _connect(flow_db.DB_PATH)
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
        ).fetchone()
        if table is None:
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0])
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# ① 数据层 · create_project / 读侧兜底 / 新库 CHECK
# ══════════════════════════════════════════════════════════════════════


def test_create_none_without_any_path():
    """管理型项目：没有工程路径也能建 —— 而且库里的 mode 真的是 none。"""
    project = P.create_project("管理项目", project_key="MGMT", workspace_mode="none")
    assert project.workspace_mode == "none"
    assert _mode_in_db(project.id) == "none"
    # 读回来同口径（不是只在返回值上正确）
    assert P.get_project(project.id).workspace_mode == "none"
    assert P.list_paths(project.id) == []


def test_create_defaults_to_integrated():
    project = P.create_project("默认工作区", project_key="DFWS")
    assert project.workspace_mode == P.WORKSPACE_MODE_INTEGRATED == "integrated"
    assert _mode_in_db(project.id) == "integrated"


def test_create_rejects_invalid_mode_without_side_effect():
    with pytest.raises(P.ProjectError):
        P.create_project("坏 mode", project_key="BADM", workspace_mode="optional")
    assert _project_count() == 0


def test_new_database_check_constraint_rejects_illegal_value():
    """新库带 CHECK：绕过数据层直接写非法值也要被库拒绝（老库没有 CHECK，读侧兜底）。"""
    project = P.create_project("约束自证", project_key="CHKW")
    conn = _connect(flow_db.DB_PATH)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE projects SET workspace_mode = 'weird' WHERE id = ?", (project.id,)
            )
            conn.commit()
    finally:
        conn.close()


def test_legacy_column_missing_self_heals_and_backfills_by_fact(tmp_path, monkeypatch):
    """老库：缺列 ⇒ ``ensure_schema`` 补列 + **按事实**回填（有路径 integrated / 无路径 none）.

    同时验证「一次性」：把 integrated 项目的路径删光之后，再跑 ensure_schema
    **不会**把它改成 none（那是按今天的路径反推历史，本卡明确不做）。
    """
    legacy = str(tmp_path / "legacy-flow.db")
    conn = sqlite3.connect(legacy)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                project_key TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                created_by  TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                operating_mode TEXT NOT NULL DEFAULT 'solo'
            );
            CREATE TABLE project_paths (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'primary',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            INSERT INTO projects (id, name, project_key) VALUES
                ('project-withpath', '有工程', 'HASP'),
                ('project-nopath', '无工程', 'NOPA');
            INSERT INTO project_paths (project_id, path, role)
                VALUES ('project-withpath', '/srv/withpath', 'primary');
            """
        )
        conn.commit()
    finally:
        conn.close()

    _pin_flow_db(monkeypatch, legacy)
    # 补列前：doctor 看得见缺口（不是靠 ensure_schema 顺手补完才发现）
    assert "projects.workspace_mode" in flow_db.missing_runtime_schema(legacy)[
        "missing_columns"
    ]

    # 极简旧表 fixture：显式跳过基线闸门，专门测自愈补列/回填
    flow_db.ensure_schema(check_baseline=False)

    conn = _connect(legacy)
    try:
        modes = {
            str(row["id"]): str(row["workspace_mode"])
            for row in conn.execute("SELECT id, workspace_mode FROM projects")
        }
    finally:
        conn.close()
    assert modes == {"project-withpath": "integrated", "project-nopath": "none"}
    assert P.get_project("project-withpath").workspace_mode == "integrated"
    assert P.get_project("project-nopath").workspace_mode == "none"

    # 幂等：再跑两遍不炸、值不变
    for _ in range(2):
        flow_db.ensure_schema(check_baseline=False)
    assert _mode_in_db("project-withpath") == "integrated"
    assert _mode_in_db("project-nopath") == "none"

    # 一次性：删光路径 ≠ 改 mode（不许「按今天的路径」改写历史事实）
    conn = sqlite3.connect(legacy)
    try:
        conn.execute("DELETE FROM project_paths WHERE project_id = 'project-withpath'")
        conn.commit()
    finally:
        conn.close()
    flow_db.ensure_schema(check_baseline=False)
    assert _mode_in_db("project-withpath") == "integrated"


def test_migration_file_backfills_and_is_idempotent(tmp_path):
    """迁移文件（repair 基线）：在只含两张表的老库上先补列再按事实回填，重跑不炸."""
    legacy = str(tmp_path / "legacy-flow.db")
    conn = sqlite3.connect(legacy)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                project_key TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE project_paths (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'primary'
            );
            INSERT INTO projects (id, name) VALUES ('prj-a', 'A'), ('prj-b', 'B');
            INSERT INTO project_paths (project_id, path) VALUES ('prj-a', '/srv/a');
            """
        )
        conn.commit()
    finally:
        conn.close()

    # 只把这一个迁移放进临时目录 ⇒ MigrationRunner 走真实执行路径
    # （语句级预检负责「补列已存在则跳过」，这就是「重复执行」的可达形态）
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    shutil.copy(MIGRATION, migrations_dir / MIGRATION.name)
    from shepherd.migration_runner import MigrationRunner

    runner = MigrationRunner(legacy, str(migrations_dir))
    runner.run_all()

    def _modes() -> dict[str, str]:
        c = _connect(legacy)
        try:
            return {
                str(r["id"]): str(r["workspace_mode"])
                for r in c.execute("SELECT id, workspace_mode FROM projects")
            }
        finally:
            c.close()

    assert _modes() == {"prj-a": "integrated", "prj-b": "none"}

    # 重复执行：抹掉账本让它**真的再跑一遍**（验证语句幂等，而不是只验证账本跳过）
    conn = sqlite3.connect(legacy)
    try:
        conn.execute("DELETE FROM schema_version")
        conn.commit()
    finally:
        conn.close()
    MigrationRunner(legacy, str(migrations_dir)).run_all()
    assert _modes() == {"prj-a": "integrated", "prj-b": "none"}


def test_read_side_falls_back_to_integrated_for_illegal_stored_value(tmp_path, monkeypatch):
    """老库无 CHECK ⇒ 脏值可能存在；读侧兜底成 integrated（不透出去、也不 500）。"""
    legacy = str(tmp_path / "dirty-flow.db")
    conn = sqlite3.connect(legacy)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                project_key TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                operating_mode TEXT NOT NULL DEFAULT 'solo',
                workspace_mode TEXT NOT NULL DEFAULT 'integrated'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    _pin_flow_db(monkeypatch, legacy)
    flow_db.ensure_schema(check_baseline=False)  # 先让自愈跑完（回填标记落账），再注入脏值
    conn = sqlite3.connect(legacy)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, workspace_mode)"
            " VALUES ('prj-dirty', '脏值项目', 'sometimes')"
        )
        conn.commit()
    finally:
        conn.close()
    assert P.get_project("prj-dirty").workspace_mode == "integrated"
    assert P.list_projects()[0].workspace_mode == "integrated"


# ══════════════════════════════════════════════════════════════════════
# ② add_path：none → integrated（同一事务）
# ══════════════════════════════════════════════════════════════════════


def test_add_path_promotes_none_project_as_primary():
    project = P.create_project("转工作区", project_key="PROM", workspace_mode="none")
    row = P.add_path(project.id, "/srv/prom")
    assert row.role == P.ROLE_PRIMARY
    assert row.is_primary
    assert _mode_in_db(project.id) == "integrated"
    assert P.get_project(project.id).workspace_mode == "integrated"


def test_add_path_secondary_on_none_project_is_rejected_without_side_effect():
    project = P.create_project("不许先 secondary", project_key="SECN", workspace_mode="none")
    with pytest.raises(P.ProjectError):
        P.add_path(project.id, "/srv/sec", role=P.ROLE_SECONDARY)
    assert P.list_paths(project.id) == []          # 没有半条路径
    assert _mode_in_db(project.id) == "none"       # mode 也没被提前翻


def test_add_path_failure_rolls_back_and_keeps_mode_none():
    """插入失败 ⇒ 整体回滚：不留「mode=integrated 但一条路径都没有」的半状态.

    构造方式：绕过数据层给 none 项目直插一条路径（模拟库里有脏数据），再用同一路径
    ``add_path`` ⇒ 唯一索引拒绝 ⇒ 必须回滚到「mode 仍是 none、路径仍是原来那 1 条」。
    """
    project = P.create_project("回滚自证", project_key="ROLL", workspace_mode="none")
    conn = sqlite3.connect(flow_db.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, '', ?, 'primary')",
            (project.id, "/srv/already"),
        )
        conn.commit()
    finally:
        conn.close()
    assert _mode_in_db(project.id) == "none"

    with pytest.raises(P.ProjectConflict):
        P.add_path(project.id, "/srv/already")

    assert _mode_in_db(project.id) == "none"
    assert [p.path for p in P.list_paths(project.id)] == ["/srv/already"]


# ══════════════════════════════════════════════════════════════════════
# ③ CLI（人用入口）
# ══════════════════════════════════════════════════════════════════════


def _ns(**kwargs) -> argparse.Namespace:
    base = dict(
        command="project", project_action="create", name="", paths=[],
        description="", primary=None, created_by=None, project_key="",
        workspace_mode="integrated", owner="0000000000000001", agent=None,
    )
    base.update(kwargs)
    return argparse.Namespace(**base)


def test_cli_no_path_rule_requires_path_and_hints_none(capsys):
    assert cli._handle_project(_ns(name="no-path", project_key="NOPT")) == 2
    err = capsys.readouterr().err
    assert "不建空项目" in err
    assert "--workspace-mode none" in err
    assert _project_count() == 0


def test_cli_none_with_path_is_rejected(capsys):
    assert cli._handle_project(
        _ns(name="conflict", project_key="CNFL", workspace_mode="none", paths=["/tmp/x"])
    ) == 2
    err = capsys.readouterr().err
    assert "不接受 --path" in err
    assert _project_count() == 0


def test_cli_none_creates_and_list_show_render_workspace_none(capsys):
    assert cli._handle_project(
        _ns(name="管理型", project_key="MGCL", workspace_mode="none")
    ) == 0
    out = capsys.readouterr().out
    assert "workspace=none" in out
    assert "无工作区 · workspace: none" in out

    assert cli._handle_project(_ns(project_action="list")) == 0
    listing = capsys.readouterr().out
    assert "管理型" in listing
    assert "无工作区 · workspace: none" in listing

    assert cli._handle_project(_ns(project_action="show", name="管理型")) == 0
    shown = capsys.readouterr().out
    assert "workspace" in shown and "none" in shown   # show 也如实上屏 mode
    assert "无工作区 · workspace: none" in shown


def test_cli_shows_mode_and_primary_for_integrated(capsys):
    assert cli._handle_project(_ns(name="有工程", project_key="INTG", paths=["/tmp/i1"])) == 0
    capsys.readouterr()
    assert cli._handle_project(_ns(project_action="list")) == 0
    listing = capsys.readouterr().out
    assert "workspace=integrated" in listing
    assert "primary=/tmp/i1" in listing


# ══════════════════════════════════════════════════════════════════════
# ④ 工具（智能体侧 · 需人类授权）
# ══════════════════════════════════════════════════════════════════════


class FakeAdapter:
    def __init__(self) -> None:
        self.sent: list = []

    async def send_approval_request(self, chat_id, req):  # noqa: ANN001 - 对齐适配器契约
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):  # noqa: ANN001
        pass


@pytest.fixture()
def approval_env(tmp_path, monkeypatch):
    """与 Gateway 注入同形：引擎 + 适配器 + 会话上下文（不发真飞书卡）。"""
    from shepherd.approval.engine import ApprovalEngine

    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    channel = FakeAdapter()
    monkeypatch.setattr(pt, "_engine", engine)
    monkeypatch.setattr(pt, "_adapter", channel)
    monkeypatch.setattr(pt, "_chat_id", "oc_ws")
    monkeypatch.setattr(pt, "_agent_profile", "agent-0001")
    monkeypatch.setattr(pt, "_caller", lambda: "0000000000000009")
    channel.engine = engine  # type: ignore[attr-defined]
    return channel


async def _approve(env, coro, decision: str = "approve"):
    task = asyncio.create_task(coro)
    try:
        for _ in range(200):
            if env.sent:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("approval card was not sent")
        req = env.sent[-1][1]
        await env.engine.resolve(req.id, decision, decided_by="ou_user")
        return json.loads(await asyncio.wait_for(task, 10)), req
    finally:
        if not task.done():
            for item in env.engine.list_pending("project.create"):
                await env.engine.resolve(item.id, "reject", decided_by="teardown")
            task.cancel()


@pytest.mark.asyncio
async def test_tool_none_with_paths_is_workspace_mode_conflict(approval_env):
    result = json.loads(
        await pt.create_handler(
            "冲突项目", "", ["/tmp/p"], project_key="CNFT", workspace_mode="none"
        )
    )
    assert result["status"] == "rejected"
    assert result["error"] == "workspace_mode_conflict"
    assert approval_env.sent == []     # 连卡都不发
    assert _project_count() == 0


@pytest.mark.asyncio
async def test_tool_integrated_without_paths_is_paths_required(approval_env):
    result = json.loads(
        await pt.create_handler("空项目", "", [], project_key="EMTY")
    )
    assert result["status"] == "rejected"
    assert result["error"] == "paths_required"
    assert "none" in result["hint"]    # 给出路：管理型项目用 workspace_mode=none
    assert approval_env.sent == []
    assert _project_count() == 0


@pytest.mark.asyncio
async def test_tool_invalid_mode_is_rejected(approval_env):
    result = json.loads(
        await pt.create_handler(
            "坏 mode", "", [], project_key="BADW", workspace_mode="optional"
        )
    )
    assert result["status"] == "rejected"
    assert result["error"] == "workspace_mode_invalid"
    assert approval_env.sent == []


@pytest.mark.asyncio
async def test_tool_approved_none_creates_project_without_paths(approval_env):
    result, req = await _approve(
        approval_env,
        pt.create_handler("授权创建", "无工程", None, project_key="APRV", workspace_mode="none"),
    )
    assert result["status"] == "created", result.get("message") or result
    assert result["workspace_mode"] == "none"
    assert result["paths"] == []
    assert "无工作区" in result["message"]
    # 审批卡里带 mode（人批的是「这个项目没有工作区」这件事）
    context = req.context_dict()
    assert context["workspace_mode"] == "none"
    assert context["paths"] == []

    stored = P.get_project(result["id"])
    assert stored.workspace_mode == "none"
    assert _mode_in_db(result["id"]) == "none"


@pytest.mark.asyncio
async def test_tool_approved_integrated_still_attaches_paths(approval_env):
    result, req = await _approve(
        approval_env,
        pt.create_handler("授权有工程", "", ["/tmp/ap1", "/tmp/ap2"], project_key="APRI"),
    )
    assert result["status"] == "created", result.get("message") or result
    assert result["workspace_mode"] == "integrated"
    assert [p["role"] for p in result["paths"]] == ["primary", "secondary"]
    assert req.context_dict()["workspace_mode"] == "integrated"


@pytest.mark.asyncio
async def test_project_list_exposes_workspace_mode_and_empty_paths_is_not_error():
    P.create_project("管理读面", project_key="RDMG", workspace_mode="none")
    payload = json.loads(await pt.list_handler())
    assert payload["status"] == "ok"
    item = next(p for p in payload["projects"] if p["name"] == "管理读面")
    assert item["workspace_mode"] == "none"
    assert item["paths"] == []          # 空路径不是错误，mode 说明了原因
    assert item["primary"] == ""


# ══════════════════════════════════════════════════════════════════════
# ⑤ 读 API · GET /v1/projects 带 workspace_mode
# ══════════════════════════════════════════════════════════════════════

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api_world import World  # noqa: E402  （测试目录内的共享夹具）

OWNER_UID = "uid-ws-owner"


def _call(world: World, method: str, target: str, *, token: str | None = None):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return world.app.handle(method, target, headers, b"")


def test_get_projects_returns_workspace_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    world = World(tmp_path)
    try:
        world.add_project("prj-ws-integrated", name="有工程", project_key="WSIN")
        world.add_project("prj-ws-none", name="无工程", project_key="WSNO")
        token = world.mint(OWNER_UID, label="owner")
        world.add_member(OWNER_UID, "owner", project_id="prj-ws-integrated")
        world.add_member(
            OWNER_UID, "owner", project_id="prj-ws-none", granted_at_ms=1_700_000_100_000
        )
        conn = sqlite3.connect(world.db_path)
        try:
            conn.execute(
                "UPDATE projects SET workspace_mode = 'none' WHERE id = 'prj-ws-none'"
            )
            conn.commit()
        finally:
            conn.close()

        response = _call(world, "GET", "/v1/projects", token=token)
        assert response.status == 200, response.payload
        items = {item["id"]: item for item in response.payload["items"]}
        assert items["prj-ws-integrated"]["workspace_mode"] == "integrated"
        assert items["prj-ws-none"]["workspace_mode"] == "none"
    finally:
        world.close()
