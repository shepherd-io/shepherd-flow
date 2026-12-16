"""项目创建入口的验收 · Acceptance for the project creation entry.

设计依据 · Design: ``设计文档「项目路径与搜索工具重构」v1.0`` §十三 裁定 2（2026-09-17）
  > **智能体可以创建项目 —— 但必须由人类授权**（走审批链路）
  + §13.5（缺口的记录）⇒ 本卡补两个入口：CLI（人用）+ 工具（智能体用，🔴 需授权）

四组断言（对应卡片的四条验收标准）:

  ① CLI 建 / 列 / 看 —— 人用入口，``created_by`` = ``cli:<OS user>``
  ② **无审批通道 ⇒ 即时拒绝** —— 不落任何项目行、不发卡、**不挂 TTL**
  ③ **有授权 ⇒ 建成** —— 且 ``created_by`` = **授权人**（``human:<open_id>``）
  ④ 端到端 —— CLI 建的项目 **立刻** 能被 ``story(action="create", project=...)`` 用上

⚠️ 无项目行 = 「不留半成品」的机器判据：所有拒绝路径都必须让 ``projects`` 行数不变。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import projects as P
import shepherd.cli as cli
import shepherd.tools.project_tool as pt

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── 夹具 · Fixtures ──────────────────────────────────────────────────

class FakeAdapter:
    """记录发送的审批卡；**不**自动决策（由测试 resolve）."""

    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


class FakeChannel(FakeAdapter):
    """审批通道 + 引擎把手 —— ``env.sent`` 看发出去的卡，``env.engine`` 做决策.

    ⚠️ 发出去的 ``req`` 是**发卡那一刻的快照**（status 还是 pending）：
    决策后的状态必须回库里读（``engine.get(id)``），不能拿快照当结论。
    """

    def __init__(self, engine):
        super().__init__()
        self.engine = engine


@pytest.fixture
def engine(tmp_path):
    from shepherd.approval.engine import ApprovalEngine

    return ApprovalEngine(db_path=str(tmp_path / "approval.db"))


@pytest.fixture
def env(engine, monkeypatch):
    """注入隔离的引擎 + 适配器 + 会话上下文（与 Gateway 的真实注入同形）."""
    channel = FakeChannel(engine)
    monkeypatch.setattr(pt, "_engine", engine)
    monkeypatch.setattr(pt, "_adapter", channel)
    monkeypatch.setattr(pt, "_chat_id", "oc_1")
    monkeypatch.setattr(pt, "_agent_profile", "muyangren")
    # 身份取自框架（security.roles）⇒ 测试里固定，别读真实 SHEPHERD_PROFILE
    monkeypatch.setattr(pt, "_caller", lambda: "muyangren")
    return channel


@pytest.fixture(autouse=True)
def cli_identity_ledger(tmp_path, monkeypatch):
    """CLI 建项目现在要求 owner 在身份账本里；测试给一个固定 human.

    #149：调用方 profile（``_caller() == "muyangren"``）同样要能解析成 canonical
    UID —— 用 ``shepherd:muyangren`` 存量别名在**这个临时账本**里扎根，并摘掉
    宿主 ``agent.json`` / profile 配置两个来源：否则测试结果取决于开发机的
    ``$SHEPHERD_HOME``（CI 无该文件 ⇒ 解析失败，本机有 ⇒ 假绿）。
    """
    from shepherd import identity
    from shepherd.identity_store import IdentityStore

    path = str(tmp_path / "cli-identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    # 宿主 profile 文件（agent.json / profile.yaml）不是权威账本 ⇒ 一律不读
    monkeypatch.setattr(identity, "_load_agent_file", lambda *a, **k: {})
    monkeypatch.setattr(identity, "configured_agent_id", lambda *a, **k: "")
    monkeypatch.delenv("SHEPHERD_AGENT_UID", raising=False)
    with IdentityStore(path) as store:
        store.create_identity("human", uid="0000000000000001", handle="cli-test")
        # #149：工具 _create_now 的授权人 human:<open_id> 写边界归一到 canonical UID
        store.bind("feishu", "open_id", "ou_user", "0000000000000001")
        store.set_legacy_alias("shepherd", "muyangren", "0000000000000001")


def _project_rows() -> list:
    """`projects` 表的全部行 —— 「不留半成品」的判据（行数 + 名字）.

    表**还不存在**（本次运行一次都没写过）⇔ 零行 —— 同样是「不留半成品」，
    不该报 ``no such table``（那是把「没写」误报成「读失败」）。
    """
    conn = sqlite3.connect(flow_db.DB_PATH)
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
        ).fetchone()
        if table is None:
            return []
        return conn.execute("SELECT id, name, created_by FROM projects").fetchall()
    finally:
        conn.close()


def _path_roles(project_name: str) -> list:
    return [(p.path, p.role) for p in P.list_paths(project_name)]


async def _wait_card(env):
    """等工具发出授权卡 · Wait until the approval card is sent."""
    for _ in range(200):
        if env.sent:
            return env.sent[-1][1]
        await asyncio.sleep(0.01)
    await _unblock_pending(env)
    raise AssertionError("approval card was not sent")


async def _unblock_pending(env) -> None:
    """把还挂在 pending 的申请一律拒掉 · Resolve leftover pendings as rejected.

    为什么必须有：审批等待是 ``asyncio.to_thread(event.wait, 600)``；若测试在
    决策之前就断言失败，事件循环关闭时 executor 会 join 那个等待线程 ⇒
    整套件被拖满 TTL（不是断言失败，是**挂死**）。所以任何提前退出路径都要先解锁。
    """
    try:
        pending = env.engine.list_pending("project.create")
    except Exception:  # noqa: BLE001 - 清理路径尽力而为，不掩盖真正的断言错误
        return
    for item in pending:
        await env.engine.resolve(item.id, "reject", decided_by="test-teardown")


def _stored(env, approval_id: str):
    """决策后的审批行（**快照不作数**）· The stored approval row after the decision."""
    return env.engine.get(approval_id)


async def _approve_flow(env, coro, decision="approve"):
    """跑一个会挂起的 handler + 外部决策 · Run handler, decide from outside."""
    task = asyncio.create_task(coro)
    try:
        req = await _wait_card(env)
        ok = await env.engine.resolve(req.id, decision, decided_by="ou_user")
        return json.loads(await asyncio.wait_for(task, 10)), req, ok
    finally:
        if not task.done():
            # 断言在决策前就炸了 ⇒ 先解锁等待线程，再收拾任务（防 teardown 挂死）
            await _unblock_pending(env)
            task.cancel()


# ══ ① 无审批通道 ⇒ 即时拒绝 ═══════════════════════════════════════════

class TestNoApprovalChannel:
    """「等待必须有等待对象」（先例 · docs/design/tool-system.md）—— 无通道必须**即时**拒绝.

    三种「没有等待对象」的形态都在**工具内**判掉（不等、也不放过）：
    审批引擎没注入 / 适配器没注入 / 当前没有会话（授权卡无处可发）。
    ⚠️ 引擎层保持「调用方可以从别的线程 resolve」的既有契约（tests/test_approval_engine.py
    锁着它），所以「无通道」这一判断落在工具入口，而不是去改引擎语义。
    """

    @pytest.mark.asyncio
    async def test_engine_missing_is_immediate_deny(self, env, monkeypatch):
        monkeypatch.setattr(pt, "_engine", None)
        started = time.monotonic()
        result = json.loads(await pt.create_handler("n1", "", ["/tmp/n1"], project_key="N1"))
        elapsed = time.monotonic() - started

        assert result["status"] == "denied"
        assert result["error"] == "no_approval_channel"
        assert result["card_sent"] is False
        assert result["waited"] is False
        assert elapsed < 1.0, "无通道不得挂 TTL（600s）"
        assert env.sent == []          # 一张卡都没发
        assert _project_rows() == []   # 不留半成品

    @pytest.mark.asyncio
    async def test_adapter_missing_is_immediate_deny(self, env, monkeypatch):
        monkeypatch.setattr(pt, "_adapter", None)
        started = time.monotonic()
        result = json.loads(await pt.create_handler("n2", "", ["/tmp/n2"], project_key="N2"))
        elapsed = time.monotonic() - started

        assert result["status"] == "denied"
        assert result["error"] == "no_approval_channel"
        assert result["waited"] is False
        assert elapsed < 1.0
        assert _project_rows() == []

    @pytest.mark.asyncio
    async def test_no_session_is_immediate_deny(self, env, monkeypatch):
        """没有会话 ⇒ 授权卡无处可发 ⇒ 同样是「没有等待对象」."""
        monkeypatch.setattr(pt, "_chat_id", "")
        started = time.monotonic()
        result = json.loads(await pt.create_handler("n3", "", ["/tmp/n3"], project_key="N3"))
        elapsed = time.monotonic() - started

        assert result["status"] == "denied"
        assert result["error"] == "no_approval_channel"
        assert result["card_sent"] is False
        assert elapsed < 1.0
        assert env.sent == []
        assert _project_rows() == []


# ══ ② 有授权 ⇒ 建成 ═════════════════════════════════════════════════

class TestAuthorizedCreation:
    @pytest.mark.asyncio
    async def test_approved_creates_project_with_authorizer(self, env, tmp_path):
        primary, secondary = tmp_path / "ws", tmp_path / "notes"
        result, req, ok = await _approve_flow(
            env,
            pt.create_handler(
                "shepherd", "牧羊人框架", [str(primary), str(secondary)],
                project_key="SHPR",
            ),
        )
        assert ok is True
        assert result["status"] == "created"
        assert result["name"] == "shepherd"
        assert result["project_key"] == "SHPR"
        assert result["created_by"] == "0000000000000001"      # ← 授权人
        assert result["approved_by"] == "0000000000000001"
        assert result["primary"] == str(primary)   # 第一条 = primary
        assert [p["role"] for p in result["paths"]] == ["primary", "secondary"]

        # 审批记录可审计：谁批的 + 什么时候（action / P0 / decided_by / resolved_at）
        # ⚠️ req 是**发卡那一刻的快照**（status=pending）；决策后的状态回库里读。
        stored = _stored(env, req.id)
        assert stored is not None
        assert stored.action == "project.create"
        assert stored.risk_level == "P0"
        assert stored.status == "approved"
        assert stored.decided_by == "ou_user"
        assert stored.resolved_at
        assert stored.chat_id == "oc_1"
        assert stored.requester == "muyangren"
        assert stored.context_dict()["paths"] == [str(primary), str(secondary)]
        assert stored.context_dict()["project_key"] == "SHPR"

        # 落库侧：projects.created_by 就是授权人（审计「谁授权的」）
        assert _project_rows() == [(result["id"], "shepherd", "0000000000000001")]
        assert _path_roles("shepherd") == [
            (str(primary), "primary"),
            (str(secondary), "secondary"),
        ]

    @pytest.mark.asyncio
    async def test_user_rejection_creates_nothing(self, env):
        result, req, ok = await _approve_flow(
            env, pt.create_handler("rejected-prj", "", ["/tmp/rp"], project_key="REJ"), decision="reject",
        )
        assert ok is False
        assert result["status"] == "rejected"
        assert result["error"] == "user_rejected"
        assert _project_rows() == []
        assert _stored(env, req.id).status == "rejected"

    @pytest.mark.asyncio
    async def test_timeout_creates_nothing(self, env, monkeypatch):
        monkeypatch.setattr(pt, "APPROVAL_TTL_SECONDS", 0.2)
        result = json.loads(await pt.create_handler("late-prj", "", ["/tmp/lp"], project_key="LATE"))
        assert result["status"] == "timeout"
        assert result["error"] == "approval_timeout"
        assert _project_rows() == []
        assert env.sent, "卡发出去了，只是没人决策 ⇒ 也不建"

    @pytest.mark.asyncio
    async def test_duplicate_pending_does_not_stack_cards(self, env):
        task = asyncio.create_task(pt.create_handler("dup-prj", "", ["/tmp/dp"], project_key="DUP"))
        req = await _wait_card(env)
        second = json.loads(await pt.create_handler("dup-prj", "", ["/tmp/dp"], project_key="DUP"))
        try:
            assert second["status"] == "rejected"
            assert second["error"] == "duplicate_pending"
            assert len(env.sent) == 1, "同名项目不得叠卡"
        finally:
            await env.engine.resolve(req.id, "approve", decided_by="ou_user")
            first = json.loads(await task)
        assert first["status"] == "created"


# ══ ③ 参数校验：不合法**连卡都不发**（不拿人的时间换必然失败） ═════

class TestValidationBeforeApproval:
    @pytest.mark.asyncio
    async def test_project_key_required_makes_no_card(self, env):
        """KEY 必须显式给：缺 KEY 在发卡前拒绝，绝不自动生成 PRJ."""
        result = json.loads(await pt.create_handler("no-key", "", ["/tmp/nk"]))
        assert result["status"] == "rejected"
        assert result["error"] == "project_key_invalid"
        assert "必填" in result["message"]
        assert env.sent == []
        assert _project_rows() == []

    @pytest.mark.asyncio
    async def test_paths_required_makes_no_empty_project(self, env):
        """正向对照：不建空项目 —— 但**给了 paths 就能建**（见下一条）."""
        result = json.loads(await pt.create_handler("no-paths", "", [], project_key="NOP"))
        assert result["status"] == "rejected"
        assert result["error"] == "paths_required"
        assert env.sent == []          # 卡都没发
        assert _project_rows() == []   # 空项目更不许出现

    @pytest.mark.asyncio
    async def test_paths_given_is_accepted_same_shape(self, env):
        """正向对照：同一入口、同一名字，只差 paths ⇒ 走审批并建成."""
        result, _req, _ok = await _approve_flow(
            env, pt.create_handler("no-paths", "", ["/tmp/ok"], project_key="NOP"),
        )
        assert result["status"] == "created"
        assert _project_rows() and _project_rows()[0][1] == "no-paths"

    @pytest.mark.asyncio
    async def test_relative_path_rejected(self, env):
        result = json.loads(await pt.create_handler("rel", "", ["./relative"], project_key="REL"))
        assert result["status"] == "rejected"
        assert result["error"] == "invalid_path"
        assert "绝对" in result["message"]
        assert env.sent == []
        assert _project_rows() == []

    @pytest.mark.asyncio
    async def test_duplicate_path_in_one_request_rejected(self, env):
        result = json.loads(await pt.create_handler("dup-path", "", ["/tmp/a", "/tmp/a"], project_key="DUPP"))
        assert result["status"] == "rejected"
        assert result["error"] == "invalid_path"
        assert env.sent == []
        assert _project_rows() == []

    @pytest.mark.asyncio
    async def test_empty_name_rejected(self, env):
        result = json.loads(await pt.create_handler("  ", "", ["/tmp/x"]))
        assert result["status"] == "rejected"
        assert result["error"] == "name_required"
        assert env.sent == []

    @pytest.mark.asyncio
    async def test_existing_name_rejected_with_no_duplicate_row(self, env):
        first, _req, _ok = await _approve_flow(
            env, pt.create_handler("taken", "", ["/tmp/t1"], project_key="TAKEN"),
        )
        assert first["status"] == "created"
        before = _project_rows()

        result = json.loads(await pt.create_handler("taken", "", ["/tmp/t1"], project_key="TAKEN2"))
        assert result["status"] == "rejected"
        assert result["error"] == "project_exists"
        assert env.sent and len(env.sent) == 1, "重名在申请前就拒（不叠第二张卡）"
        assert _project_rows() == before


# ══ ④ 只读清单 · read-only list（无需授权） ══════════════════════════

class TestReadOnlyList:
    @pytest.mark.asyncio
    async def test_list_works_without_any_channel(self, monkeypatch):
        """没引擎、没适配器、没会话 —— 只读清单**照样能用**（智能体日常够用）."""
        monkeypatch.setattr(pt, "_engine", None)
        monkeypatch.setattr(pt, "_adapter", None)
        monkeypatch.setattr(pt, "_chat_id", "")
        result = json.loads(await pt.list_handler())
        assert result["status"] == "ok"
        assert result["count"] == 0
        assert result["projects"] == []

    @pytest.mark.asyncio
    async def test_list_shows_created_project(self, env):
        await _approve_flow(env, pt.create_handler("listed", "d", ["/tmp/l1", "/tmp/l2"], project_key="LIST"))
        result = json.loads(await pt.list_handler())
        assert result["count"] == 1
        assert result["names"] == ["listed"]
        project = result["projects"][0]
        assert project["primary"] == "/tmp/l1"
        assert [p["role"] for p in project["paths"]] == ["primary", "secondary"]
        assert project["created_by"] == "0000000000000001"


# ══ 接线 · Wiring ════════════════════════════════════════════════════

class TestWiring:
    def test_project_create_is_an_approval_tool(self):
        from shepherd.gateway.status import APPROVAL_TOOLS, TOOL_ICONS

        assert "project_create" in APPROVAL_TOOLS     # 🔴 人类授权才执行
        assert "project_list" not in APPROVAL_TOOLS   # ✅ 只读无门禁
        assert TOOL_ICONS["project_create"] and TOOL_ICONS["project_list"]

    def test_both_tools_are_registered_for_the_agent(self):
        from shepherd.core.loop import _build_registry

        registry = _build_registry()
        names = {t["name"] for t in registry.get_schemas()}
        assert {"project_create", "project_list"} <= names

    def test_create_schema_requires_name_and_key_only(self):
        """`paths` 不再是 schema 级必填：管理型项目（workspace_mode=none）没有路径.

        必填的判据在 handler 里按 mode 分流（integrated 必须给 paths / none 必须不给），
        见 tests/test_project_workspace_mode.py。
        """
        schema = pt.PROJECT_CREATE_TOOL_DEF["input_schema"]
        assert set(schema["required"]) == {"name", "project_key"}
        assert schema["properties"]["workspace_mode"]["enum"] == ["integrated", "none"]
        assert schema["properties"]["workspace_mode"]["default"] == "integrated"
        assert pt.PROJECT_CREATE_TOOL_DEF["handler"] is pt.create_handler
        assert pt.PROJECT_LIST_TOOL_DEF["handler"] is pt.list_handler

    def test_gateway_injects_channel_and_context(self):
        """Gateway 必须给这两件事：审批依赖（引擎+适配器）+ 每轮会话上下文."""
        src = (REPO_ROOT / "src/shepherd/gateway/run_feishu.py").read_text(encoding="utf-8")
        assert "project_set_approval_deps(approval_engine, feishu_approval_adapter)" in src
        assert "set_project_context(chat_id, PROFILE)" in src


# ══ ⑤ CLI（人用）· CLI entry for humans ═════════════════════════════

def _ns(**kwargs) -> argparse.Namespace:
    base = dict(
        command="project", project_action="create", name="", paths=[],
        description="", primary=None, created_by=None, project_key="",
        owner="0000000000000001", agent=None,
    )
    base.update(kwargs)
    return argparse.Namespace(**base)


class TestCli:
    def test_create_list_show_roundtrip(self, capsys):
        assert cli._handle_project(_ns(
            name="cli-prj", paths=["/tmp/c1", "/tmp/c2"],
            description="CLI 建的", primary="1", project_key="CLI",
        )) == 0
        out = capsys.readouterr().out
        assert "created project cli-prj" in out
        assert "* primary   /tmp/c2" in out          # --primary 1 = 第二条
        assert "secondary /tmp/c1" in out
        assert _path_roles("cli-prj") == [("/tmp/c2", "primary"), ("/tmp/c1", "secondary")]

        assert cli._handle_project(_ns(project_action="list")) == 0
        out = capsys.readouterr().out
        assert "cli-prj" in out and "primary=/tmp/c2" in out

        assert cli._handle_project(_ns(project_action="show", name="cli-prj")) == 0
        out = capsys.readouterr().out
        assert "cli:ubuntu" in out or "cli:" in out   # created_by = 人类操作者标识
        assert "/tmp/c2" in out

    def test_created_by_is_human_operator_identity(self):
        assert cli._operator_identity().startswith("cli:")
        assert cli._operator_identity() != "cli:"      # 兜底也不留空

        assert cli._handle_project(_ns(
            name="who", paths=["/tmp/w"], created_by="cli:haoyang", project_key="WHO",
        )) == 0
        assert P.get_project("who").created_by == "cli:haoyang"

    def test_missing_owner_exits_2(self, capsys):
        """CLI 不再把 cli:<OS user> 当 owner；缺 --owner 必须拒绝。"""
        assert cli._handle_project(_ns(
            name="no-owner", paths=["/tmp/no-owner"], owner=None, project_key="NOOWN",
        )) == 2
        assert "--owner" in capsys.readouterr().err
        assert _project_rows() == []

    def test_unknown_owner_exits_1(self, capsys):
        assert cli._handle_project(_ns(
            name="bad-owner", paths=["/tmp/bad-owner"],
            owner="0000000000000002", project_key="BADOW",
        )) == 1
        assert "project_owner_unknown" in capsys.readouterr().err
        assert _project_rows() == []

    def test_no_path_creates_nothing_unless_workspace_mode_none(self, capsys):
        """integrated（默认）：**不建空项目**；none：不建**空壳**项目而是合法管理型项目."""
        assert cli._handle_project(_ns(name="empty-cli", project_key="EMPTY")) == 2
        err = capsys.readouterr().err
        assert "不建空项目" in err
        assert "--workspace-mode none" in err      # 提示出路，而不是让人自己猜
        assert _project_rows() == []

        assert cli._handle_project(_ns(name="empty-cli", paths=["/tmp/ec"], project_key="EMPTY")) == 0
        assert [r[1] for r in _project_rows()] == ["empty-cli"]

        # 管理型项目：没有工作区是**设计**（workspace_mode=none，路径必须为空）
        assert cli._handle_project(_ns(
            name="mgmt-cli", project_key="MGMT", workspace_mode="none",
        )) == 0
        out = capsys.readouterr().out
        assert "workspace=none" in out
        assert _path_roles("mgmt-cli") == []
        assert P.get_project("mgmt-cli").workspace_mode == "none"

        # 反向：none 给了 --path ⇒ 参数非法，**未落库**（不静默忽略、不自动转模式）
        assert cli._handle_project(_ns(
            name="mgmt-conflict", project_key="MGCF",
            workspace_mode="none", paths=["/tmp/mg"],
        )) == 2
        err = capsys.readouterr().err
        assert "不接受 --path" in err
        assert [r[1] for r in _project_rows()] == ["empty-cli", "mgmt-cli"]

    def test_duplicate_name_exits_1_without_second_row(self, capsys):
        assert cli._handle_project(_ns(name="twice", paths=["/tmp/t"], project_key="TWICE")) == 0
        capsys.readouterr()
        assert cli._handle_project(_ns(name="twice", paths=["/tmp/t2"], project_key="TWICE")) == 1
        assert "已存在" in capsys.readouterr().err
        assert len(_project_rows()) == 1

    def test_add_path_defaults_to_secondary(self, capsys):
        cli._handle_project(_ns(name="ap", paths=["/tmp/p1"], project_key="AP"))
        capsys.readouterr()
        assert cli._handle_project(_ns(
            project_action="add-path", name="ap", path="/tmp/p2", primary=False, alias="two",
        )) == 0
        assert _path_roles("ap") == [("/tmp/p1", "primary"), ("/tmp/p2", "secondary")]
        assert "added path to ap" in capsys.readouterr().out

        assert cli._handle_project(_ns(
            project_action="add-path", name="ghost", path="/tmp/p3", primary=False, alias="",
        )) == 1   # 项目不存在 ⇒ 未找到

    def test_show_missing_project_exits_1(self, capsys):
        assert cli._handle_project(_ns(project_action="show", name="nope")) == 1
        assert "not found" in capsys.readouterr().err

    def test_missing_action_exits_2(self, capsys):
        assert cli._handle_project(_ns(project_action=None)) == 2
        assert "missing project action" in capsys.readouterr().err


# ══ ⑥ 端到端：CLI 建的项目 ⇒ Story 立刻能用上 ═══════════════════════

@pytest.mark.asyncio
async def test_cli_project_is_immediately_usable_by_story_create_action(tmp_path, monkeypatch):
    """真·端到端：**子进程**跑 ``python -m shepherd.cli project create`` ⇒
    同一个 flow.db 上 ``story(action="create", project=...)`` 立刻绑得上（贴的是真输出）."""
    from shepherd.tools.story import handler as story_handler

    db_path = str(tmp_path / "e2e-flow.db")
    project_dir = tmp_path / "workspace"
    extra_dir = tmp_path / "notes"
    project_dir.mkdir()
    extra_dir.mkdir()

    env = {**os.environ, "SHEPHERD_FLOW_DB_PATH": db_path, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "shepherd.cli", "project", "create", "cli-e2e",
         "--key", "CLI", "--owner", "0000000000000001",
         "--path", str(project_dir), "--path", str(extra_dir),
         "--description", "端到端", "--primary", "0"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "created project cli-e2e" in proc.stdout
    assert "cli:" in proc.stdout                      # 人类操作者标识

    # 同一个库上：Story 立刻绑得上（CLI 建的项目对它**可见**）
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    created = json.loads(
        await story_handler(action="create", entity="story", title="用 CLI 建的项目", project="cli-e2e")
    )

    assert "error" not in created, created
    scope = created["project_scope"]
    assert scope["bound"] is True
    assert scope["project"] == "cli-e2e"
    assert scope["primary"] == str(project_dir)
    assert {p["path"] for p in scope["paths"]} == {str(project_dir), str(extra_dir)}


@pytest.mark.asyncio
async def test_cli_list_shows_the_project_in_subprocess(tmp_path):
    """CLI list 的原始输出（子进程）—— 人看的那一面确实有数据."""
    db_path = str(tmp_path / "e2e-list.db")
    env = {**os.environ, "SHEPHERD_FLOW_DB_PATH": db_path, "PYTHONPATH": str(REPO_ROOT / "src")}

    def _run(*args):
        return subprocess.run(
            [sys.executable, "-m", "shepherd.cli", "project", *args],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120,
        )

    assert "no projects" in _run("list").stdout
    assert _run("create", "sub-prj", "--key", "SUB", "--owner", "0000000000000001",
                "--path", "/tmp/sub-ws").returncode == 0
    listed = _run("list")
    assert "sub-prj" in listed.stdout and "primary=/tmp/sub-ws" in listed.stdout
    shown = _run("show", "sub-prj")
    assert "created_by   cli:" in shown.stdout


# ══ ⑥ 未建库提示（#26 收尾）· missing-KB notice on creation ═══════════
#
# 口径（docs/design/project-kb-scaffold.md §六）：**只提示，不创建**。
# ``missing_kb_notice()`` 之前零调用点 —— 建完项目没人知道该建库；现在它落在
# ``project_create`` 的返回体里（``knowledge_notice``），**绝不自作主张建库**。

class TestKnowledgeNotice:
    @staticmethod
    def _projects_dir() -> Path:
        from shepherd import paths

        return Path(paths.get_projects_dir())

    @pytest.mark.asyncio
    async def test_created_project_carries_the_missing_kb_notice(self, env, tmp_path):
        from shepherd.flow import project_store
        from shepherd.locales import LocaleManager

        result, _req, ok = await _approve_flow(
            env,
            pt.create_handler("no-kb-prj", "", [str(tmp_path / "ws")], project_key="NOKB"),
        )
        assert ok is True and result["status"] == "created"

        assert "knowledge_notice" in result, "字段必须恒在（字符串或 null）"
        assert result["knowledge_notice"] == LocaleManager().t("knowledge.missing_notice")

        # 提示不是一次性事件：再问一次照样给（库里仍没有库 ⇒ 仍该问）
        assert pt._knowledge_notice(result["id"]) == result["knowledge_notice"]

        # 只提示：目录与绑定都没动
        assert project_store.get_kb(result["id"]) is None
        assert not (self._projects_dir() / result["id"] / "knowledge").exists()

    @pytest.mark.asyncio
    async def test_management_project_gets_the_notice_without_a_project_home(
        self, env, tmp_path
    ):
        """``workspace_mode=none``（管理型，无路径）同样只提示 —— 不因提示强行建库."""
        from shepherd.flow import project_store

        result, _req, ok = await _approve_flow(
            env,
            pt.create_handler("mgmt-prj", "", [], project_key="MGMT", workspace_mode="none"),
        )
        assert ok is True and result["status"] == "created"
        assert result["paths"] == []
        assert result["knowledge_notice"], "管理型项目也可能要知识库，提示照样给"
        assert not (self._projects_dir() / result["id"] / "knowledge").exists()
        assert project_store.get_kb(result["id"]) is None

    def test_notice_is_null_once_the_kb_is_really_there(self, tmp_path):
        """已建库（绑定 + 真 git 仓库）⇒ ``None``；半成品（路径没了）仍提示."""
        from shepherd.flow import project_store

        project = P.create_project(
            name="kb-ready",
            description="",
            created_by="0000000000000001",
            project_key="KBR",
            workspace_mode="none",
        )
        kb_dir = tmp_path / "kb"
        (kb_dir / ".git").mkdir(parents=True)

        project_store.set_kb(project.id, repo_path=str(kb_dir), vault_name=project.id)
        assert pt._knowledge_notice(project.id) is None

        # 半成品：绑定还在，但目录/仓库没了 ⇒ 仍算「未建好」，值得再问一次
        (kb_dir / ".git").rmdir()
        assert pt._knowledge_notice(project.id)

    def test_notice_failure_never_breaks_a_successful_creation(self, monkeypatch):
        """提示查不出来 ⇒ ``None``（**不**把「已建成功」改写成失败）."""

        def _boom(project_id):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "shepherd.knowledge.scaffold.missing_kb_notice", _boom, raising=True
        )
        assert pt._knowledge_notice("whatever") is None
