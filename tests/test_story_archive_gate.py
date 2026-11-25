"""归档闸门（智能体发起）· Archive gate — 验收单测（看板卡：归档闸门）.

事故：``story-b483744f`` —— 机制层自动建 Story（07:48:53），**4 秒后**（07:48:57）
模型 turn 1 就调 ``story_archive`` 把它归档了（``status=open``、**零进展**）。

裁定（三条，本文件逐条锁）：

1. **未完成**（``open`` / ``in_progress``）的 Story 被归档 ⇒ **必须进入授权**
2. **同一会话创建**（新鲜度窗口内）的 Story ⇒ 不得自动归档（**必须确认**）
3. 人类显式 ``/archive`` ⇒ 天然显式 ⇒ **放行**，但未完成要**提示**

判据实现：``shepherd.tools.story_archive.archive_gate``（工具层闸门，只作用于
**智能体发起**的调用；人类命令走 ``run_feishu`` 的 ``/archive`` 分支直接落库）。
无审批通道 ⇒ **即时拒绝**（不挂 TTL、不静默执行）—— 与 story_delete 同一条链路。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.locales import LocaleManager
from shepherd.tools import story_archive as sa

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO_ROOT / "src/shepherd/gateway/run_feishu.py"


# ══ 夹具 · Fixtures ══════════════════════════════════════════════════

class FakeAdapter:
    """记录发出的授权卡；**不**自动决策（由测试 resolve）."""

    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


class FakeChannel(FakeAdapter):
    """审批通道 + 引擎把手 —— ``env.sent`` 看卡，``env.engine`` 做决策（清理要用）."""

    def __init__(self, engine):
        super().__init__()
        self.engine = engine


@pytest.fixture
def engine(tmp_path):
    from shepherd.approval.engine import ApprovalEngine

    return ApprovalEngine(db_path=str(tmp_path / "approval.db"))


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """隔离 flow 库 + 绑定回调 + 语言（闸门判据要读库里的 Story）."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    monkeypatch.setattr(sa, "_get_fn", lambda: None)   # 默认无焦点（显式传 story_id）
    monkeypatch.setattr(sa, "_unbind_fn", lambda: None)
    monkeypatch.setattr(sa, "_bind_fn", lambda sid: None)
    sa.set_locale("zh")
    return SimpleNamespace(db_path=db_path, conn=lambda: sqlite3.connect(db_path))


@pytest.fixture
def gate_env(flow_env, engine, monkeypatch):
    """有审批通道（引擎 + 适配器 + 会话）—— 与 Gateway 的真实注入同形."""
    channel = FakeChannel(engine)
    monkeypatch.setattr(sa, "_engine", engine)
    monkeypatch.setattr(sa, "_adapter", channel)
    monkeypatch.setattr(sa, "_chat_id", "oc_1")
    monkeypatch.setattr(sa, "_agent_profile", "agent-a")
    return channel


def _mk_story(story_id: str, status: str = "open", age_minutes: int = 120) -> None:
    """造 Story；``age_minutes`` 控制**新鲜度**（默认 120 = 非新鲜，隔离新鲜度闸门）."""
    conn = sqlite3.connect(flow_db.DB_PATH)
    conn.execute(
        "INSERT INTO flow_stories (id, title, status, created_at) "
        "VALUES (?, ?, ?, datetime('now', 'localtime', ?))",
        (story_id, f"Story {story_id}", status, f"-{int(age_minutes)} minutes"),
    )
    conn.commit()
    conn.close()


def _status(story_id: str) -> str:
    return flow_db.get_story(story_id).status


async def _wait_card(env, tries: int = 200):
    for _ in range(tries):
        if env.sent:
            return env.sent[-1][1]
        await asyncio.sleep(0.01)
    await _unblock_pending(env)
    raise AssertionError("授权卡没有发出来")


async def _unblock_pending(env) -> None:
    """任何提前退出路径都要先解锁 —— 否则审批等待线程会把整套件拖满 TTL."""
    try:
        pending = env.engine.list_pending(sa.ACTION_ARCHIVE)
    except Exception:  # noqa: BLE001 - 清理尽力而为，不掩盖真正的断言错误
        return
    for item in pending:
        await env.engine.resolve(item.id, "reject", decided_by="test-teardown")


async def _decide(env, coro, decision: str = "approve"):
    """跑一个会挂起的 handler + 外部决策（贴真实返回值）."""
    task = asyncio.create_task(coro)
    try:
        req = await _wait_card(env)
        ok = await env.engine.resolve(req.id, decision, decided_by="ou_user")
        return json.loads(await asyncio.wait_for(task, 10)), req, ok
    finally:
        if not task.done():
            await _unblock_pending(env)
            task.cancel()


# ══ ① 状态闸门：未完成 ⇒ 必须授权（无通道 ⇒ 即时拒绝）═══════════════

class TestStatusGateUnfinished:
    @pytest.mark.asyncio
    async def test_unfinished_without_channel_is_denied_immediately(self, flow_env, monkeypatch, capsys):
        """断言① 无审批通道 ⇒ **即时拒绝**（不等 TTL、不静默归档）—— 事故场景的兜底."""
        monkeypatch.setattr(sa, "_engine", None)
        monkeypatch.setattr(sa, "_adapter", None)
        monkeypatch.setattr(sa, "_chat_id", "")
        _mk_story("story-open", "open", age_minutes=120)   # 非新鲜 ⇒ 只剩状态闸门

        started = time.monotonic()
        out = json.loads(await sa.handler(story_id="story-open", action="archive"))
        elapsed = time.monotonic() - started

        with capsys.disabled():
            print("\n[① 无通道] 未完成 Story + 智能体调 story_archive ⇒ 工具返回：")
            print(json.dumps(out, ensure_ascii=False, indent=2))

        assert out["status"] == "denied"
        assert out["error"] == "no_approval_channel"
        assert out["card_sent"] is False and out["waited"] is False
        assert out["gate"] == [sa.GATE_UNFINISHED]
        assert elapsed < 1.0, "无通道不得挂满 TTL"
        assert _status("story-open") == "open", "被拒绝的归档绝不能落库"

    @pytest.mark.asyncio
    async def test_unfinished_approved_by_human_is_archived(self, flow_env, gate_env, capsys):
        """断言① 有通道 ⇒ 进入授权；人类批准后才归档（带 approval_id 可审计）."""
        _mk_story("story-open2", "open", age_minutes=120)
        out, req, ok = await _decide(
            gate_env, sa.handler(story_id="story-open2", action="archive"), "approve"
        )
        with capsys.disabled():
            print("\n[① 批准] 授权卡 request + 批准后的工具返回：")
            print(f"  action   : {req.action}   risk: {req.risk_level}   target: {req.target}")
            print(f"  context  : {json.dumps(req.context_dict(), ensure_ascii=False)}")
            print(f"  resolved : approved={ok}")
            print(f"  returned : {json.dumps(out, ensure_ascii=False)}")

        assert ok is True
        assert req.action == "story.archive"
        assert req.risk_level == "P0"
        assert req.chat_id == "oc_1"
        assert req.context_dict()["gate"] == "unfinished"
        assert "未完成" in req.context_dict()["reason"]
        assert out["status"] == "archived"
        assert out["gate"] == [sa.GATE_UNFINISHED]
        assert out["approval_id"] == req.id
        assert out["approved_by"] == "ou_user"
        assert _status("story-open2") == "archived"

    @pytest.mark.asyncio
    async def test_unfinished_rejected_keeps_story(self, flow_env, gate_env):
        """人类拒绝 ⇒ fail-closed（Story 原状态不动）."""
        _mk_story("story-open3", "open", age_minutes=120)
        out, req, _ok = await _decide(
            gate_env, sa.handler(story_id="story-open3", action="archive"), "reject"
        )
        assert out["status"] == "rejected"
        assert out["error"] == "user_rejected"
        assert out["approval_id"] == req.id
        assert _status("story-open3") == "open"

    @pytest.mark.asyncio
    async def test_unfinished_timeout_keeps_story(self, flow_env, gate_env, monkeypatch):
        """超时 ⇒ 不归档（fail-closed）."""
        monkeypatch.setattr(sa, "APPROVAL_TTL_SECONDS", 0.2)
        _mk_story("story-open4", "in_progress", age_minutes=120)
        out = json.loads(await sa.handler(story_id="story-open4", action="archive"))
        assert out["status"] == "timeout"
        assert out["error"] == "approval_timeout"
        assert gate_env.sent, "卡发出去了，只是没人决策 ⇒ 也不归档"
        assert _status("story-open4") == "in_progress"


# ══ ② 新鲜度闸门：本会话新建 ⇒ 必须确认 ═════════════════════════════

class TestFreshnessGate:
    @pytest.mark.asyncio
    async def test_fresh_done_story_still_needs_confirmation(self, flow_env, gate_env, capsys):
        """断言② 已完成但**本会话刚建**（此处 0 分钟）⇒ 仍必须确认（不得自动执行）."""
        _mk_story("story-fresh-done", "done", age_minutes=0)
        out, req, _ok = await _decide(
            gate_env, sa.handler(story_id="story-fresh-done", action="archive"), "approve"
        )
        with capsys.disabled():
            print("\n[② 新鲜] done + 本会话新建 ⇒ 闸门命中：")
            print(f"  gate     : {req.context_dict()['gate']}")
            print(f"  reason   : {req.context_dict()['reason']}")
            print(f"  returned : {json.dumps(out, ensure_ascii=False)}")

        assert out["status"] == "archived"
        assert out["gate"] == [sa.GATE_FRESH]

    @pytest.mark.asyncio
    async def test_fresh_open_story_hits_both_gates(self, flow_env, gate_env):
        """未完成 + 新鲜 ⇒ 两条闸门都命中（事故形态：建后 4 秒归档）."""
        _mk_story("story-fresh-open", "open", age_minutes=0)
        out, req, _ok = await _decide(
            gate_env, sa.handler(story_id="story-fresh-open", action="archive"), "approve"
        )
        assert out["gate"] == [sa.GATE_UNFINISHED, sa.GATE_FRESH]
        assert req.context_dict()["gate"] == "unfinished, fresh"

    @pytest.mark.asyncio
    async def test_old_done_story_archives_without_any_card(self, flow_env, gate_env, capsys):
        """断言③ 已完成的**历史** Story ⇒ 正常放行（归档 = 收尾，不发卡）."""
        _mk_story("story-old-done", "done", age_minutes=180)
        out = json.loads(await sa.handler(story_id="story-old-done", action="archive"))
        with capsys.disabled():
            print("\n[③ 放行] done + 非新鲜 ⇒ 直接归档（不发卡）：")
            print(f"  cards    : {len(gate_env.sent)}")
            print(f"  returned : {json.dumps(out, ensure_ascii=False)}")
        assert out["status"] == "archived"
        assert "gate" not in out and "approval_id" not in out
        assert gate_env.sent == [], "无需授权的归档不该打扰人类"
        assert _status("story-old-done") == "archived"

    def test_gate_matrix(self):
        """闸门判据矩阵（纯函数口径）· Pure gate matrix."""
        cases = [
            (SimpleNamespace(status="open", created_at=_ts(1)), [sa.GATE_UNFINISHED, sa.GATE_FRESH]),
            (SimpleNamespace(status="in_progress", created_at=_ts(5)), [sa.GATE_UNFINISHED, sa.GATE_FRESH]),
            (SimpleNamespace(status="done", created_at=_ts(1)), [sa.GATE_FRESH]),
            (SimpleNamespace(status="done", created_at=_ts(180)), []),
            (SimpleNamespace(status="open", created_at=_ts(180)), [sa.GATE_UNFINISHED]),
            # 创建时间未知 ⇒ 保守（按新鲜处理，不得自动执行）
            (SimpleNamespace(status="done", created_at=""), [sa.GATE_FRESH]),
        ]
        for story, expected in cases:
            assert sa.archive_gate(story) == expected, story


def _ts(age_minutes: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.now() - timedelta(minutes=age_minutes)).strftime("%Y-%m-%d %H:%M:%S")


# ══ ③ 未开闸项目：人类显式 /archive ⇒ 直接放行（回归对照）════════════

class TestHumanCommandStaysAllowed:
    def test_human_archive_path_is_direct_when_policy_disabled(self, flow_env):
        """未开闸项目：人类命令直接 ``flow_db.archive_story``（不经工具闸门、不阻断）。

        ⚠️ 批次 4 起「人类命令不检查」不再成立 —— 已开闸项目会先回报 blockers、
        需要带原因显式覆盖（见 ``tests/test_flow_gate_blocking.py``）。这条用例守的是
        **未开闸项目的回归对照**：行为与改动前一致。
        """
        _mk_story("story-human", "open", age_minutes=0)   # 未完成 + 新鲜
        assert flow_db.archive_story("story-human") is True
        assert _status("story-human") == "archived"

    def test_archive_command_branch_has_note_and_no_gate(self):
        """源码级：``/archive`` 分支**不加**审批门禁，但要带「未完成」提示."""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        tree = ast.parse(src)
        proc = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
        )
        body = ast.get_source_segment(src, proc)
        assert body is not None, "_process_message source not found"
        start = body.index('if text.strip().startswith("/archive")')
        end = body.index('if text.strip().startswith("/tools")')
        block = body[start:end]
        assert "approval_guard" not in block, "人类显式命令不需要授权"
        assert "_unfinished_archive_note(target_id, story, t)" in block, "未完成必须提示"


# ══ ④ 文案：绑定注入文案不再把「归档」降格成撤销动作 ═════════════════

class TestBoundCopyNoArchiveUndo:
    def test_story_bound_copy_drops_archive_as_undo(self, capsys):
        """🔴 事故诱因：旧文案「回复『归档』即撤销」把归档说成轻量撤销动作."""
        zh = LocaleManager("zh").t(
            "commands.story_bound", title="搭建验收流水线", id="story-abc12345", status="open"
        )
        en = LocaleManager("en").t(
            "commands.story_bound", title="验收流水线", id="story-abc12345", status="open"
        )
        with capsys.disabled():
            print("\n[④ 文案] 绑定后的注入文案（原文）：")
            print(f"  zh: {zh}")
            print(f"  en: {en}")
        assert "回复「归档」即撤销" not in zh
        assert 'reply "archive"' not in en
        assert "取消绑定" in zh          # 新撤销入口：只撤销**绑定**，不触发归档
        assert "unbind" in en

    def test_injected_prefix_has_no_archive_undo(self, flow_env, capsys):
        """真注入 prefix（``_build_story_context``）里同样不出现该短语 + 带来源/新鲜度."""
        _mk_story("story-prefix", "open", age_minutes=0)
        fn = _extract_run_feishu_fn("_build_story_context", {
            "get_story": flow_db.get_story,
            "get_story_phases": flow_db.get_story_phases,
            "ensure_schema": flow_db.ensure_schema,
            "recent_progress_logs": flow_db.recent_progress_logs,
            "FRESHNESS_MINUTES": sa.FRESHNESS_MINUTES,
            "story_age_minutes": sa.story_age_minutes,
        })
        ctx = fn("story-prefix")
        with capsys.disabled():
            print("\n[④ 文案] 绑定 Story 的**真实注入 prefix**（原文）：")
            for line in ctx.splitlines():
                print(f"    {line}")
        assert ctx is not None
        assert "回复「归档」即撤销" not in ctx
        assert "来源与新鲜度" in ctx and "本会话新建" in ctx
        assert "尚无任何进展记录" in ctx


def _extract_run_feishu_fn(name: str, extra_ns: dict):
    """AST 提取 run_feishu 的函数进**同一命名空间**（网关模块不可 import：顶层起 WS 连接）."""
    src = RUN_FEISHU.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == name
    )
    fn.body = [n for n in fn.body if not isinstance(n, ast.ImportFrom)]
    ns = {"print": print, **extra_ns}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns[name]
